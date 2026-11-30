"""Real, bounded fault injection against explicitly allowlisted local Nimbus services.

No Docker socket, shell command, arbitrary URL, or arbitrary container identifier is
accepted from the browser. Each target exposes a separately authenticated in-process
fault controller. The controller itself enforces an expiry and a hard mode/duration cap.
"""
from __future__ import annotations

from datetime import datetime, timezone, timedelta
from typing import Literal
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
import json
import os
import time
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request as FastAPIRequest
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ..incident.service import audit
from ..fault_verification import verify_recovery
from .auth import Principal
from .routes import get_conn, perm

router = APIRouter()

# Stable topology IDs map to fixed container DNS names on the shared ii-platform network.
# The generated traffic uses only read-only GET routes; it never creates orders or mutates stock.
TARGETS = {
    "ii-product-service": {
        "name": "Nimbus Product Service", "container": "nimbus-store-product-service",
        "base_url": "http://nimbus-store-product-service:4001", "traffic_path": "/products",
        "description": "Product catalog API", "modes": ["latency", "http_5xx", "connection_error", "cpu_stress"],
    },
    "ii-order-service": {
        "name": "Nimbus Order Service", "container": "nimbus-store-order-service",
        "base_url": "http://nimbus-store-order-service:4002", "traffic_path": "/orders",
        "description": "Read-only orders API", "modes": ["latency", "http_5xx", "connection_error", "cpu_stress"],
    },
    "ii-api-gateway": {
        "name": "Nimbus API Gateway", "container": "nimbus-store-api-gateway",
        "base_url": "http://nimbus-store-api-gateway:8080", "traffic_path": "/api/products",
        "description": "Public API gateway (read-only product listing path)", "modes": ["latency", "http_5xx", "connection_error", "cpu_stress"],
    },
}
MIN_DURATION = 10
MAX_DURATION = 60


class FaultStart(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target_id: Literal["ii-product-service", "ii-order-service", "ii-api-gateway"]
    mode: Literal["latency", "http_5xx", "connection_error", "cpu_stress"]
    duration_seconds: int = Field(ge=MIN_DURATION, le=MAX_DURATION)
    delay_ms: int | None = Field(default=None, ge=100, le=2000)
    error_rate: float | None = Field(default=None, gt=0, le=0.5)
    reason: str = Field(min_length=12, max_length=300)
    acknowledge_real_impact: bool

    @field_validator("reason")
    @classmethod
    def reason_must_contain_text(cls, value: str) -> str:
        value = value.strip()
        if len(value) < 12:
            raise ValueError("reason must contain at least 12 non-whitespace characters")
        return value

    @model_validator(mode="after")
    def mode_parameters_must_match(self):
        if self.mode == "latency" and self.error_rate is not None:
            raise ValueError("error_rate is only valid for http_5xx or connection_error")
        if self.mode in {"http_5xx", "connection_error"} and self.delay_ms is not None:
            raise ValueError("delay_ms is only valid for latency")
        if self.mode == "cpu_stress" and (self.delay_ms is not None or self.error_rate is not None):
            raise ValueError("cpu_stress does not accept delay_ms or error_rate")
        return self


class FaultStop(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target_id: Literal["ii-product-service", "ii-order-service", "ii-api-gateway"]
    reason: str = Field(default="Operator requested stop", min_length=3, max_length=200)


def _enabled() -> bool:
    enabled = os.environ.get("II_FAULT_INJECTION_ENABLED", "false").strip().lower() in {"1", "true", "yes", "on"}
    environment = os.environ.get("II_FAULT_INJECTION_ENV", "production").strip().lower()
    return enabled and environment in {"development", "test", "staging"}


def _require_enabled() -> str:
    environment = os.environ.get("II_FAULT_INJECTION_ENV", "production").strip().lower()
    if environment == "production":
        raise HTTPException(403, detail="Real fault injection is blocked in production environments")
    if environment not in {"development", "test", "staging"} or not _enabled():
        raise HTTPException(409, detail="Real fault injection is disabled. Enable it explicitly for an isolated development/staging stack.")
    token = os.environ.get("II_HTTP_FAULT_TOKEN", "")
    if len(token) < 32:
        raise HTTPException(503, detail="Fault-controller shared secret is not configured (minimum 32 characters)")
    return token


def _target_request(target_id: str, action: str, *, token: str, payload: dict | None = None, timeout: float = 4.0) -> dict:
    target = TARGETS[target_id]
    body = json.dumps(payload, separators=(",", ":")).encode() if payload is not None else None
    method = "POST" if body is not None else "GET"
    req = Request(target["base_url"] + "/__faults/" + action, data=body,
                  headers={"Authorization": f"Bearer {token}", "Accept": "application/json", **({"Content-Type": "application/json"} if body is not None else {})},
                  method=method)
    try:
        with urlopen(req, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        detail = exc.read(2048).decode("utf-8", errors="replace")
        if exc.code == 404:
            raise HTTPException(503, detail=f"Fault controller is not enabled on {target['name']}; rebuild/restart the Nimbus service with fault injection enabled") from exc
        if exc.code == 409:
            raise HTTPException(409, detail=f"{target['name']} already has an active fault") from exc
        raise HTTPException(502, detail=f"Fault controller rejected the request on {target['name']} (HTTP {exc.code}): {detail[:300]}") from exc
    except (URLError, TimeoutError, OSError, ValueError) as exc:
        raise HTTPException(503, detail=f"Cannot reach {target['name']} fault controller: {type(exc).__name__}") from exc


def _verify_recovery(target_id: str, token: str, mode: str) -> dict:
    return verify_recovery(target_id, token, mode, targets=TARGETS, target_request=_target_request)


def _finish_run(app, run_id: str, target_id: str, mode: str, token: str) -> dict:
    # Claim verification atomically so a stop request, worker expiry and status poll
    # cannot launch duplicate recovery probes for the same experiment.
    with app.state.pool.connection() as conn:
        claimed = conn.execute(
            "UPDATE fault_injection_runs SET status='RECOVERY_VERIFYING',fault_ended_at=COALESCE(fault_ended_at,now()),updated_at=now() "
            "WHERE run_id=%s AND status IN ('ACTIVE','STOPPED','EXPIRED_OR_STOPPED') RETURNING run_id",
            (run_id,),
        ).fetchone()
    if not claimed:
        return {"verified": False, "reason": "recovery_verification_already_claimed_or_terminal"}
    try:
        verification = _verify_recovery(target_id, token, mode)
    except Exception as exc:
        verification = {"verified": False, "mode": mode, "reason": f"verification_error:{type(exc).__name__}"}
    status = "RECOVERY_VERIFIED" if verification["verified"] else "RECOVERY_UNVERIFIED"
    with app.state.pool.connection() as conn:
        conn.execute(
            "UPDATE fault_injection_runs SET status=%s,ended_at=COALESCE(ended_at,now()),"
            "recovery_verification=%s::jsonb,updated_at=now() WHERE run_id=%s AND status='RECOVERY_VERIFYING'",
            (status, json.dumps(verification), run_id),
        )
    return verification


def _traffic_worker(app, target_id: str, run_id: str, duration: int) -> None:
    """Run one durable traffic worker per experiment across all API replicas."""
    target = TARGETS[target_id]
    deadline = time.monotonic() + duration
    run = None
    with app.state.pool.connection() as conn:
        lease = conn.execute(
            "SELECT pg_try_advisory_lock(hashtextextended(%s,0)) AS acquired", (run_id,)
        ).fetchone()
        if not lease["acquired"]:
            return
        try:
            while time.monotonic() < deadline:
                run = conn.execute("SELECT status,mode FROM fault_injection_runs WHERE run_id=%s", (run_id,)).fetchone()
                if not run or run["status"] != "ACTIVE":
                    break
                started = time.monotonic()
                ok = False
                try:
                    req = Request(target["base_url"] + target["traffic_path"], headers={"Accept": "application/json"}, method="GET")
                    with urlopen(req, timeout=4.0) as response:
                        response.read(4096)
                        ok = 200 <= response.status < 400
                except (HTTPError, URLError, TimeoutError, OSError):
                    ok = False
                conn.execute(
                    "UPDATE fault_injection_runs SET traffic_sent=traffic_sent+1,"
                    "traffic_succeeded=traffic_succeeded+%s,traffic_failed=traffic_failed+%s,updated_at=now() "
                    "WHERE run_id=%s AND status='ACTIVE'",
                    (int(ok), int(not ok), run_id),
                )
                time.sleep(max(0.0, 0.5 - (time.monotonic() - started)))
            run = conn.execute("SELECT status,mode FROM fault_injection_runs WHERE run_id=%s", (run_id,)).fetchone()
            if run and run["status"] == "ACTIVE":
                conn.execute("UPDATE fault_injection_runs SET status='EXPIRED_OR_STOPPED',fault_ended_at=COALESCE(fault_ended_at,now()),ended_at=now(),updated_at=now() WHERE run_id=%s AND status='ACTIVE'", (run_id,))
        finally:
            conn.execute("SELECT pg_advisory_unlock(hashtextextended(%s,0))", (run_id,))
    if run:
        _finish_run(app, run_id, target_id, run["mode"], os.environ.get("II_HTTP_FAULT_TOKEN", ""))


def _status_for(target_id: str, token: str, app, conn) -> dict:
    target = TARGETS[target_id]
    try:
        remote = _target_request(target_id, "status", token=token)
        available = bool(remote.get("enabled"))
        remote_active = bool(remote.get("active"))
        state = "ACTIVE" if remote_active else "IDLE"
        detail = None
    except HTTPException as exc:
        available, remote_active, state, detail, remote = False, False, "UNAVAILABLE", str(exc.detail), {}
    local = conn.execute(
        "SELECT run_id,target_id,mode,status,requested_by,reason,duration_seconds,details,controller_result,"
        "traffic_sent,traffic_succeeded,traffic_failed,recovery_verification,started_at,expires_at,ended_at "
        "FROM fault_injection_runs WHERE target_id=%s ORDER BY started_at DESC LIMIT 1", (target_id,),
    ).fetchone()
    if local and not remote_active and local["status"] == "ACTIVE":
        conn.execute("UPDATE fault_injection_runs SET status='EXPIRED_OR_STOPPED',ended_at=COALESCE(ended_at,now()),updated_at=now() WHERE run_id=%s", (local["run_id"],))
        _finish_run(app, str(local["run_id"]), target_id, local["mode"], token)
        local = conn.execute("SELECT run_id,target_id,mode,status,requested_by,reason,duration_seconds,details,controller_result,traffic_sent,traffic_succeeded,traffic_failed,recovery_verification,started_at,expires_at,ended_at FROM fault_injection_runs WHERE run_id=%s", (local["run_id"],)).fetchone()
    if local:
        local = dict(local)
        for field in ("run_id",):
            local[field] = str(local[field])
        for field in ("started_at", "expires_at", "ended_at"):
            if local.get(field):
                local[field] = local[field].isoformat()
    return {"target_id": target_id, "name": target["name"], "container": target["container"],
            "available": available, "active": remote_active, "state": state,
            "mode": remote.get("mode"), "expires_at": remote.get("expires_at"),
            "detail": detail, "latest_run": local or None}


def reconcile_fault_runs_on_startup(app) -> dict:
    """Resume durable traffic measurement for active experiments after an API restart."""
    resumed = expired = unverifiable = 0
    token = os.environ.get("II_HTTP_FAULT_TOKEN", "")
    injection_enabled = _enabled()
    with app.state.pool.connection() as conn:
        rows = conn.execute(
            "SELECT run_id,target_id,mode,started_at,expires_at,duration_seconds FROM fault_injection_runs "
            "WHERE status='ACTIVE' ORDER BY started_at"
        ).fetchall()
    for row in rows:
        run_id, target_id, mode = str(row["run_id"]), row["target_id"], row["mode"]
        try:
            remote = _target_request(target_id, "status", token=token) if len(token) >= 32 else {"active": False}
            expires_at = row["expires_at"]
            remaining = max(0, int((expires_at - datetime.now(timezone.utc)).total_seconds())) if expires_at else 0
            if remote.get("active") and remaining > 0 and injection_enabled:
                app.state.fault_traffic_executor.submit(_traffic_worker, app, target_id, run_id, remaining)
                resumed += 1
                continue
            if remote.get("active"):
                # A restart into a disabled/production configuration must fail safe.
                _target_request(target_id, "deactivate", token=token, payload={})
            with app.state.pool.connection() as conn:
                conn.execute("UPDATE fault_injection_runs SET status='EXPIRED_OR_STOPPED',fault_ended_at=COALESCE(fault_ended_at,now()),ended_at=COALESCE(ended_at,now()),updated_at=now() WHERE run_id=%s AND status='ACTIVE'", (run_id,))
            _finish_run(app, run_id, target_id, mode, token)
            expired += 1
        except Exception as exc:
            with app.state.pool.connection() as conn:
                conn.execute(
                    "UPDATE fault_injection_runs SET status='RECOVERY_UNVERIFIED',fault_ended_at=COALESCE(fault_ended_at,now()),ended_at=COALESCE(ended_at,now()),"
                    "recovery_verification=%s::jsonb,updated_at=now() WHERE run_id=%s AND status='ACTIVE'",
                    (json.dumps({"verified": False, "reason": f"startup_reconciliation_failed:{type(exc).__name__}"}), run_id),
                )
            unverifiable += 1
    return {"resumed": resumed, "expired_and_checked": expired, "unverifiable": unverifiable}


@router.get("/api/fault-injection/status", tags=["fault-injection"], summary="Status of the allowlisted real Nimbus fault controllers")
def fault_status(request: FastAPIRequest, p: Principal = Depends(perm("fault:read")), conn=Depends(get_conn)):
    enabled = _enabled()
    if not enabled:
        return {"enabled": False, "environment": os.environ.get("II_FAULT_INJECTION_ENV", "unset"),
                "message": "Real fault injection is disabled; no service will be affected.",
                "targets": [{"target_id": key, "name": value["name"], "container": value["container"],
                             "available": False, "active": False, "state": "DISABLED", "modes": value["modes"]}
                            for key, value in TARGETS.items()]}
    token = _require_enabled()
    targets = [_status_for(key, token, request.app, conn) for key in TARGETS]
    for item in targets:
        item["modes"] = TARGETS[item["target_id"]]["modes"]
    return {"enabled": True, "environment": os.environ.get("II_FAULT_INJECTION_ENV", "development"),
            "duration_bounds_seconds": {"minimum": MIN_DURATION, "maximum": MAX_DURATION},
            "traffic_policy": "bounded read-only GET traffic at approximately 2 requests/second during each experiment",
            "targets": targets}


@router.post("/api/fault-injection/start", status_code=202, tags=["fault-injection"], summary="Start one bounded real fault on an allowlisted Nimbus container (admin only)")
def start_fault(req: FaultStart, request: FastAPIRequest, p: Principal = Depends(perm("fault:inject")), conn=Depends(get_conn)):
    token = _require_enabled()
    if req.acknowledge_real_impact is not True:
        raise HTTPException(400, detail="Explicit acknowledgement of real service impact is required")
    target = TARGETS[req.target_id]
    if req.mode not in target["modes"]:
        raise HTTPException(400, detail="Fault mode is not supported by this target")
    health_req = Request(target["base_url"] + "/health", headers={"Accept": "application/json"})
    try:
        with urlopen(health_req, timeout=3.0) as health:
            if health.status != 200:
                raise HTTPException(409, detail=f"{target['name']} is not healthy; refusing fault injection")
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(503, detail=f"{target['name']} health check failed; no fault was injected") from exc
    payload = {"mode": req.mode, "duration_seconds": req.duration_seconds}
    if req.mode == "latency":
        payload["delay_ms"] = req.delay_ms if req.delay_ms is not None else 750
    if req.mode in {"http_5xx", "connection_error"}:
        payload["error_rate"] = req.error_rate if req.error_rate is not None else 0.25
    now = datetime.now(timezone.utc)
    run_id = str(uuid.uuid4())
    run = {"run_id": run_id, "target_id": req.target_id, "target_name": target["name"], "container": target["container"],
           "mode": req.mode, "duration_seconds": req.duration_seconds, "reason": req.reason,
           "requested_by": p.actor, "status": "ACTIVE", "started_at": now.isoformat(),
           "expires_at": None, "traffic_sent": 0, "traffic_succeeded": 0, "traffic_failed": 0,
           "note": "Real fault applied inside the selected running service. Read-only traffic is generated to exercise and measure it."}
    # Transaction-scoped global lock protects the cross-process single-active-fault invariant.
    with conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (0x4641554C544C4142,))
        active = conn.execute("SELECT run_id,target_id FROM fault_injection_runs WHERE status='ACTIVE' LIMIT 1").fetchone()
        if active:
            raise HTTPException(409, detail=f"Fault run {active['run_id']} is already active on {active['target_id']}")
        for other_id in TARGETS:
            other_status = _target_request(other_id, "status", token=token)
            if other_status.get("active"):
                raise HTTPException(409, detail=f"Another real fault is already active on {TARGETS[other_id]['name']}; stop or wait for it to expire first")
        remote_status = _target_request(req.target_id, "status", token=token)
        if not remote_status.get("enabled"):
            raise HTTPException(503, detail=f"Fault injection is not enabled inside {target['name']}")
        if remote_status.get("active"):
            raise HTTPException(409, detail=f"{target['name']} already has an active fault")
        activated = _target_request(req.target_id, "activate", token=token, payload=payload)
        run["expires_at"] = activated.get("expires_at")
        expiry_value = activated.get("expires_at")
        if expiry_value:
            try:
                expiry_db = datetime.fromisoformat(str(expiry_value).replace("Z", "+00:00"))
                if expiry_db.tzinfo is None:
                    expiry_db = expiry_db.replace(tzinfo=timezone.utc)
            except ValueError:
                expiry_db = now + timedelta(seconds=req.duration_seconds)
        else:
            expiry_db = now + timedelta(seconds=req.duration_seconds)
        try:
            conn.execute(
                "INSERT INTO fault_injection_runs(run_id,target_id,mode,status,requested_by,reason,duration_seconds,details,controller_result,started_at,expires_at) "
                "VALUES (%s,%s,%s,'ACTIVE',%s,%s,%s,%s::jsonb,%s::jsonb,%s,%s)",
                (run_id, req.target_id, req.mode, p.actor, req.reason, req.duration_seconds,
                 json.dumps({"delay_ms": payload.get("delay_ms"), "error_rate": payload.get("error_rate")}),
                 json.dumps(activated), now, expiry_db),
            )
            audit(conn, p.actor, "REAL_FAULT_INJECTION_STARTED", "ACCEPTED", target=req.target_id,
                  details={"run_id": run_id, "container": target["container"], "mode": req.mode,
                           "duration_seconds": req.duration_seconds, "reason": req.reason, "execution_mode": "physical_local_container"})
        except Exception:
            try:
                _target_request(req.target_id, "deactivate", token=token, payload={})
            finally:
                raise
    request.app.state.fault_traffic_executor.submit(_traffic_worker, request.app, req.target_id, run_id, req.duration_seconds)
    return {"run": run, "controller": activated, "traffic_policy": "read-only GET requests; no order, stock, or database writes"}


@router.post("/api/fault-injection/stop", tags=["fault-injection"], summary="Stop an active real fault on an allowlisted Nimbus container (admin only)")
def stop_fault(req: FaultStop, request: FastAPIRequest, p: Principal = Depends(perm("fault:inject")), conn=Depends(get_conn)):
    token = _require_enabled()
    result = _target_request(req.target_id, "deactivate", token=token, payload={})
    run = conn.execute(
        "UPDATE fault_injection_runs SET status='STOPPED',fault_ended_at=COALESCE(fault_ended_at,now()),ended_at=now(),updated_at=now() "
        "WHERE target_id=%s AND status='ACTIVE' RETURNING run_id,mode",
        (req.target_id,),
    ).fetchone()
    verification = None
    if run:
        verification = _finish_run(request.app, str(run["run_id"]), req.target_id, run["mode"], token)
    audit(conn, p.actor, "REAL_FAULT_INJECTION_STOPPED", "ACCEPTED", target=req.target_id,
          details={"reason": req.reason, "was_active": bool(result.get("was_active")),
                   "recovery_verification": verification, "execution_mode": "physical_local_container"})
    return {"target_id": req.target_id, "stopped": bool(result.get("was_active")),
            "controller": result, "recovery_verification": verification}

