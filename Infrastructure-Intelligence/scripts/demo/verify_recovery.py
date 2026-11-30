#!/usr/bin/env python3
"""Verify real service recovery and attach RECOVERY_EVIDENCE to an incident.

Run only after an authorized responder has moved the incident to RECOVERY_VERIFY.
This script performs read-only health/metrics/API requests, then posts one evidence
EventEnvelope. It NEVER executes remediation and NEVER resolves the incident.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[2]
EVENT_NAMESPACE = uuid.UUID("b2f52f65-7a80-47c7-bd1a-f90a2a5c1a31")


@dataclass(frozen=True)
class Target:
    service_id: str
    base_url: str


def build_targets() -> dict[str, Target]:
    host = os.getenv("II_BIND_ADDRESS", "127.0.0.1")
    return {
        "ii-product-service": Target("ii-product-service", f"http://{host}:{os.getenv('NIMBUS_PRODUCT_PORT', '14001')}"),
        "ii-order-service": Target("ii-order-service", f"http://{host}:{os.getenv('NIMBUS_ORDER_PORT', '14002')}"),
        "ii-api-gateway": Target("ii-api-gateway", f"http://{host}:{os.getenv('NIMBUS_GATEWAY_PORT', '18080')}"),
        "taskflow-auth-service": Target("taskflow-auth-service", f"http://{host}:{os.getenv('TASKFLOW_AUTH_PORT', '18001')}"),
        "taskflow-task-service": Target("taskflow-task-service", f"http://{host}:{os.getenv('TASKFLOW_TASK_PORT', '18002')}"),
        "taskflow-api-gateway": Target("taskflow-api-gateway", f"http://{host}:{os.getenv('TASKFLOW_GATEWAY_PORT', '18010')}"),
    }


TARGETS = build_targets()


def load_env(path: Path = ROOT / ".env") -> None:
    """Read simple KEY=value entries; never source/execute shell syntax."""
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if value[:1] in {"'", '"'} and value[-1:] == value[:1]:
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


def token_pair() -> tuple[str, str]:
    shared = os.getenv("II_RECOVERY_TOKEN", "")
    read_token = os.getenv("II_RECOVERY_READ_TOKEN", shared)
    ingest_token = os.getenv("II_RECOVERY_INGEST_TOKEN", shared)
    if not read_token or not ingest_token:
        raise RuntimeError("Set II_RECOVERY_TOKEN (admin token), or separate II_RECOVERY_READ_TOKEN and II_RECOVERY_INGEST_TOKEN")
    return read_token, ingest_token


def http_json(url: str, *, token: str = "", method: str = "GET", payload: dict | None = None,
              timeout: float = 4.0) -> tuple[int, dict | str]:
    data = json.dumps(payload, separators=(",", ":")).encode() if payload is not None else None
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = Request(url, data=data, headers=headers, method=method)
    try:
        with urlopen(req, timeout=timeout) as response:
            status, raw = response.status, response.read().decode("utf-8", errors="replace")
    except HTTPError as exc:
        status, raw = exc.code, exc.read().decode("utf-8", errors="replace")
    except URLError as exc:
        raise RuntimeError(f"request failed: {type(exc.reason).__name__}") from exc
    try:
        return status, json.loads(raw)
    except json.JSONDecodeError:
        return status, raw


def prometheus_gauge(text: str, name: str) -> float | None:
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if not line.startswith(name + "{") and not line.startswith(name + " "):
            continue
        try:
            value = float(line.rsplit(None, 1)[1])
        except (ValueError, IndexError):
            return None
        return value if value == value and abs(value) != float("inf") else None
    return None


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _stamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _parse_stamp(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def verify_recovery(incident_id: str, *, api_url: str, read_token: str, ingest_token: str,
                    samples: int = 3, interval_s: float = 15.0, max_5xx_rate: float = 0.05,
                    http: Callable = http_json, sleep: Callable = time.sleep,
                    now: Callable = _utc_now) -> dict:
    """Observe a stable recovery window and append its result; no status transition occurs."""
    incident_uuid = str(uuid.UUID(incident_id))
    if not 2 <= samples <= 10:
        raise ValueError("samples must be between 2 and 10")
    if not 1 <= interval_s <= 300:
        raise ValueError("interval_s must be between 1 and 300 seconds")
    if not 0 <= max_5xx_rate <= 1:
        raise ValueError("max_5xx_rate must be between 0 and 1")
    base = api_url.rstrip("/")
    status, body = http(f"{base}/api/incidents/{incident_uuid}", token=read_token)
    if status != 200 or not isinstance(body, dict):
        raise RuntimeError(f"could not read incident: HTTP {status}")
    incident = body.get("incident", {})
    if incident.get("status") != "RECOVERY_VERIFY":
        raise RuntimeError(f"incident must be in RECOVERY_VERIFY, current status is {incident.get('status')!r}")
    service_ids = sorted(set(incident.get("affected_services") or []))
    if not service_ids:
        raise RuntimeError("incident has no affected_services; refusing to manufacture recovery checks")
    targets = build_targets()
    unknown = sorted(set(service_ids) - set(targets))
    if unknown:
        raise RuntimeError("no live recovery probe configured for: " + ", ".join(unknown))

    started = now()
    checks: list[dict] = []
    per_service: dict[str, list[float]] = {sid: [] for sid in service_ids}
    observed_telemetry: dict[str, list[str]] = {sid: [] for sid in service_ids}
    previous_sample: dict[str, str] = {}

    for sample_index in range(samples):
        # Wait one scrape interval before the first observation too: otherwise the
        # latest persisted sample may predate this verification window.
        sleep(interval_s)
        observed_at = _stamp(now())
        for service_id in service_ids:
            target = targets[service_id]
            try:
                health_status, health_body = http(f"{target.base_url}/health", timeout=4.0)
                health_ok = 200 <= health_status < 300
                checks.append({"check": "process", "passed": health_ok, "observed_at": observed_at,
                               "detail": f"{service_id} /health returned HTTP {health_status}"})
            except Exception as exc:
                checks.append({"check": "process", "passed": False, "observed_at": observed_at,
                               "detail": f"{service_id} /health failed: {type(exc).__name__}"})

            try:
                metric_status, metric_body = http(f"{target.base_url}/metrics", timeout=4.0)
                local_rate = prometheus_gauge(metric_body, "ii_app_error_rate_ratio") if metric_status == 200 and isinstance(metric_body, str) else None
                local_ok = local_rate is not None and 0 <= local_rate <= max_5xx_rate
                checks.append({"check": "telemetry", "passed": local_ok, "observed_at": observed_at,
                               "detail": f"{service_id} local 5xx ratio={local_rate!r}; threshold={max_5xx_rate}"})
            except Exception as exc:
                local_rate = None
                checks.append({"check": "telemetry", "passed": False, "observed_at": observed_at,
                               "detail": f"{service_id} /metrics failed: {type(exc).__name__}"})

            query = urlencode({"service_id": service_id, "metric": "http_5xx_rate", "limit": 10})
            try:
                persisted_status, persisted = http(f"{base}/api/telemetry/metrics?{query}", token=read_token)
                items = persisted.get("items", []) if persisted_status == 200 and isinstance(persisted, dict) else []
                fresh = None
                previous_time = _parse_stamp(previous_sample[service_id]) if service_id in previous_sample else started
                for item in items:
                    stamp = str(item.get("observed_at", ""))
                    if not stamp:
                        continue
                    try:
                        sample_time = _parse_stamp(stamp)
                    except ValueError:
                        continue
                    if sample_time > previous_time and sample_time >= started:
                        fresh = item
                        break
                if fresh is None:
                    checks.append({"check": "telemetry", "passed": False, "observed_at": observed_at,
                                   "detail": f"{service_id} has no new persisted http_5xx_rate observation"})
                else:
                    value = float(fresh["value"])
                    stamp = str(fresh["observed_at"])
                    previous_sample[service_id] = stamp
                    observed_telemetry[service_id].append(stamp)
                    per_service[service_id].append(value)
                    passed = 0 <= value <= max_5xx_rate
                    checks.append({"check": "telemetry", "passed": passed, "observed_at": observed_at,
                                   "detail": f"{service_id} persisted http_5xx_rate={value}; threshold={max_5xx_rate}; observed_at={stamp}"})
            except Exception as exc:
                checks.append({"check": "telemetry", "passed": False, "observed_at": observed_at,
                               "detail": f"{service_id} persisted telemetry query failed: {type(exc).__name__}"})

    ended = now()
    stability_passed = all(len(per_service[sid]) == samples and all(v <= max_5xx_rate for v in per_service[sid])
                           and len(set(observed_telemetry[sid])) == samples for sid in service_ids)
    checks.append({"check": "stability_window", "passed": stability_passed, "observed_at": _stamp(ended),
                   "detail": f"{samples} distinct persisted telemetry samples per affected service across {(ended-started).total_seconds():.1f}s; 5xx ratio threshold={max_5xx_rate}"})
    verified = bool(checks) and all(check["passed"] for check in checks)
    # Include the interval endpoints in the deterministic key: retrying the same evidence is idempotent.
    event_key = f"recovery|{incident_uuid}|{_stamp(started)}|{_stamp(ended)}"
    envelope = {
        "event_id": str(uuid.uuid5(EVENT_NAMESPACE, event_key)),
        "event_type": "RECOVERY_EVIDENCE",
        "schema_version": 1,
        "occurred_at": _stamp(ended),
        "producer": "live-recovery-verifier",
        "correlation_id": incident_uuid,
        "incident_id": incident_uuid,
        "payload": {"scenario_run_id": None, "verified": verified, "checks": checks},
    }
    ingest_status, ingest_result = http(f"{base}/api/events", token=ingest_token, method="POST", payload=envelope)
    if ingest_status not in (200, 201) or not isinstance(ingest_result, dict):
        raise RuntimeError(f"could not append RECOVERY_EVIDENCE: HTTP {ingest_status}")
    return {"verified": verified, "incident_id": incident_uuid, "event": ingest_result,
            "services": {sid: {"persisted_5xx_samples": per_service[sid], "sample_times": observed_telemetry[sid]} for sid in service_ids},
            "checks_passed": sum(1 for c in checks if c["passed"]), "checks_total": len(checks),
            "note": "Evidence was appended. This command does not resolve the incident; an authorized responder must perform the guarded transition."}


def main(argv: list[str] | None = None) -> int:
    load_env()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("incident_id", help="UUID of an incident already in RECOVERY_VERIFY")
    parser.add_argument("--api-url", default=os.getenv("II_API_URL", f"http://127.0.0.1:{os.getenv('II_API_PORT', '18000')}"))
    parser.add_argument("--samples", type=int, default=3)
    parser.add_argument("--interval", type=float, default=15.0)
    parser.add_argument("--max-5xx-rate", type=float, default=0.05)
    args = parser.parse_args(argv)
    try:
        read_token, ingest_token = token_pair()
        result = verify_recovery(args.incident_id, api_url=args.api_url, read_token=read_token,
                                 ingest_token=ingest_token, samples=args.samples,
                                 interval_s=args.interval, max_5xx_rate=args.max_5xx_rate)
    except Exception as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0 if result["verified"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
