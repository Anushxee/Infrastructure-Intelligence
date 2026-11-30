"""Scenario runs (Stage 14): the platform side of the scenario engine.

Run lifecycle (enforced here AND by migration 0005's trigger):
    PENDING -> INJECTING -> ACTIVE -> RECOVERING -> COMPLETED          (+ FAILED from any non-final state, EXPIRED from PENDING/ACTIVE)
Rules:
  * only an ADMIN may start a run (RBAC scenario:run); the request carries a scenario_id + bounded numeric overrides + a reason. NEVER a command.
  * every run is SIMULATED (this build has no physical injector; the database refuses to store anything else) and says so everywhere
  * every run expires (auto-expiry of the injection); an ACTIVE run that is not recovered in time becomes EXPIRED, never silently 'fine'
  * at most MAX_ACTIVE runs at once and one non-final run per scenario
  * the run's telemetry goes through the real pipeline and the real ingestion path (ingest_event); there is no side door and no manual DB edit
  * 'recover' re-derives the same deterministic timeline, applies the mitigation and verifies recovery from OBSERVED telemetry only. It does NOT
    change any incident's status and emits no RECOVERY_EVIDENCE event: wiring verified recovery into the incident (RESOLVED guard) is Stage 15.
"""
from __future__ import annotations
import logging
import uuid
from datetime import datetime, timedelta, timezone

from psycopg.types.json import Jsonb

from ii_scenarios import judge as judge_mod
from ii_scenarios.contract import ParameterError, Scenario, ScenarioError, load_all
from ii_scenarios.families import MAX_RUN_SECONDS
from ii_scenarios.runner import build_plan, run_detection, run_recovery
from ii_scenarios import recovery_evidence as rec_ev
from ..incident.service import NotFound, PlatformError, audit, get_incident, touched, transition_status
from ..ingestion import ingest_event
from ..evaluation import probe as eval_probe

log = logging.getLogger("ii_platform.scenarios")
SYSTEM = "system:scenario-sweeper"
MAX_ACTIVE = 3
OPEN = ("PENDING", "INJECTING", "ACTIVE", "RECOVERING")
STUCK_SECONDS = 300                       # INJECTING / RECOVERING longer than this = the worker died


class RunError(PlatformError):
    code, http_status = "SCENARIO_RUN_ERROR", 409


class InvalidParameters(RunError):
    code, http_status = "INVALID_SCENARIO_PARAMETERS", 400


class RunNotActive(RunError):
    code = "SCENARIO_RUN_NOT_ACTIVE"


class RunLimit(RunError):
    code = "SCENARIO_RUN_LIMIT"


class DuplicateRun(RunError):
    code = "SCENARIO_ALREADY_RUNNING"


class RunExpired(RunError):
    code = "SCENARIO_RUN_EXPIRED"


_CATALOG: dict[str, Scenario] | None = None


def catalog() -> dict[str, Scenario]:
    global _CATALOG
    if _CATALOG is None:
        _CATALOG = load_all()
    return _CATALOG


def get_scenario(scenario_id: str) -> Scenario:
    s = catalog().get(scenario_id)
    if s is None:
        raise NotFound(f"scenario {scenario_id!r} not found")
    return s


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _z(dt: datetime | None) -> str | None:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z") if dt else None


def sync_catalog(conn) -> int:
    """Mirror the validated definitions into the scenarios table (idempotent upsert). The files are the source of truth."""
    n = 0
    for s in catalog().values():
        d = s.d
        conn.execute("INSERT INTO scenarios(id,name,category,description,risk_level,injector_type,parameters,enabled,contract) VALUES (%s,%s,%s,%s,%s,%s,%s,true,%s) "
                     "ON CONFLICT (id) DO UPDATE SET name=EXCLUDED.name, category=EXCLUDED.category, description=EXCLUDED.description, risk_level=EXCLUDED.risk_level, "
                     "injector_type=EXCLUDED.injector_type, parameters=EXCLUDED.parameters, contract=EXCLUDED.contract",
                     (s.id, d["name"], d["category"], d["description"], d["risk_level"], d["injector_type"], Jsonb(d["parameters"]), Jsonb(d)))
        n += 1
    return n


def summary(s: Scenario) -> dict:
    d = s.d
    return {"scenario_id": s.id, "name": d["name"], "category": d["category"], "description": d["description"], "risk_level": d["risk_level"], "injector_type": d["injector_type"],
            "injector_family": s.family.name, "execution_mode": d["execution_mode"], "classification": d["classification"], "challenge": d["challenge"],
            "parameters": {**d["parameters"], "seed": 0}, "parameter_bounds": {**d["parameter_bounds"], "seed": {"min": 0, "max": 9999}}, "expected_priority": d["expected_priority"], "response_target_minutes": d["response_target_minutes"],
            "expected_affected_services": d["expected_affected_services"]}


def get_run(conn, run_id: str) -> dict:
    r = conn.execute("SELECT * FROM scenario_runs WHERE id=%s", (run_id,)).fetchone()
    if r is None:
        raise NotFound(f"scenario run {run_id} not found")
    return r


def list_runs(conn, *, scenario_id: str | None = None, status: str | None = None, incident_id: str | None = None, limit: int = 50) -> list[dict]:
    where, args = "true", []
    for col, v in (("scenario_id", scenario_id), ("status", status), ("incident_id", incident_id)):
        if v:
            where += f" AND {col}=%s"; args.append(v)
    return conn.execute(f"SELECT * FROM scenario_runs WHERE {where} ORDER BY started_at DESC, id LIMIT %s", [*args, limit]).fetchall()


def _transition(conn, run_id: str, frm: str, to: str, **cols) -> dict | None:
    sets = ", ".join(f"{k}=%s" for k in cols)
    r = conn.execute(f"UPDATE scenario_runs SET status=%s{', ' + sets if sets else ''} WHERE id=%s AND status=%s RETURNING *", [to, *cols.values(), run_id, frm]).fetchone()
    return r


# ------------------------------------------------------------------------------------------------------------------ expiry sweep
def expire_due(conn, now: datetime | None = None) -> list[str]:
    """Time limits. ACTIVE/PENDING past expires_at -> EXPIRED (the injection ended on its own; recovery was NOT verified). A worker that died
    mid-INJECTING/RECOVERING -> FAILED. Idempotent. Returns the affected run ids."""
    now, done = now or _now(), []
    for r in conn.execute("SELECT id, status, updated_at, expires_at FROM scenario_runs WHERE (status IN ('PENDING','ACTIVE') AND expires_at <= %s) "
                          "OR (status IN ('INJECTING','RECOVERING') AND updated_at <= %s)", (now, now - timedelta(seconds=STUCK_SECONDS))).fetchall():
        with conn.transaction():
            cur = conn.execute("SELECT * FROM scenario_runs WHERE id=%s FOR UPDATE SKIP LOCKED", (r["id"],)).fetchone()
            if cur is None or cur["status"] not in OPEN:
                continue
            if cur["status"] in ("PENDING", "ACTIVE") and cur["expires_at"] <= now:
                res = dict(cur["result"] or {}, expired=True, note="the injection auto-expired before it was recovered; recovery was NEVER verified for this run")
                _transition(conn, str(cur["id"]), cur["status"], "EXPIRED", ended_at=now, result=Jsonb(res))
                audit(conn, SYSTEM, "SCENARIO_RUN_EXPIRED", "OK", incident_id=cur["incident_id"], target=f"scenario_run:{cur['id']}", details={"from": cur["status"]})
            elif cur["status"] in ("INJECTING", "RECOVERING"):
                _transition(conn, str(cur["id"]), cur["status"], "FAILED", ended_at=now, result=Jsonb(dict(cur["result"] or {}, error="the worker did not finish (process died or was cut off)")))
                audit(conn, SYSTEM, "SCENARIO_RUN_FAILED", "FAILED", incident_id=cur["incident_id"], target=f"scenario_run:{cur['id']}", details={"reason": "abandoned"})
            else:
                continue
            done.append(str(cur["id"]))
    return done


def fail_interrupted_at_startup(conn) -> int:
    """After a restart no worker survives: PENDING/INJECTING/RECOVERING runs of the previous process can never finish (ACTIVE ones are fine:
    their timeline is deterministic and can still be recovered)."""
    n = 0
    for r in conn.execute("SELECT id, status FROM scenario_runs WHERE status IN ('PENDING','INJECTING','RECOVERING')").fetchall():
        with conn.transaction():
            if _transition(conn, str(r["id"]), r["status"], "FAILED", ended_at=_now(), result=Jsonb({"error": "interrupted by an API restart"})):
                audit(conn, SYSTEM, "SCENARIO_RUN_FAILED", "FAILED", target=f"scenario_run:{r['id']}", details={"reason": "restart"})
                n += 1
    return n


# ------------------------------------------------------------------------------------------------------------------ request
def request_run(conn, scenario_id: str, *, parameters: dict | None, reason: str, actor: str, now: datetime | None = None) -> dict:
    now = now or _now()
    expire_due(conn, now)
    target = f"scenario:{scenario_id}"
    try:
        reason = (reason or "").strip()
        if not reason:
            raise InvalidParameters("a reason is required: say why this scenario is being run")
        scn = get_scenario(scenario_id)
        try:
            params = scn.validate_parameters(parameters)
            plan = build_plan(scn, params)                 # compiles the signal model with these parameters: bad values fail HERE, not mid-run
        except (ParameterError, ScenarioError, ValueError) as e:
            raise InvalidParameters(str(e), scenario_id=scenario_id)
        with conn.transaction():
            sync_catalog_one(conn, scn)
            rows = conn.execute("SELECT scenario_id FROM scenario_runs WHERE status IN ('PENDING','INJECTING','ACTIVE','RECOVERING') FOR UPDATE").fetchall()
            if any(r["scenario_id"] == scenario_id for r in rows):
                raise DuplicateRun(f"{scenario_id} already has a run in progress; recover or wait for it to expire", scenario_id=scenario_id)
            if len(rows) >= MAX_ACTIVE:
                raise RunLimit(f"at most {MAX_ACTIVE} scenario runs may be in progress at once")
            rid = str(uuid.uuid4())
            expires = now + timedelta(seconds=min(MAX_RUN_SECONDS, int(scn.duration_s(params)) + 900))
            conn.execute("INSERT INTO scenario_runs(id,scenario_id,started_at,status,injected,recovered,verified,expires_at,execution_mode,requested_by,reason,parameters) "
                         "VALUES (%s,%s,%s,'PENDING',false,false,false,%s,'simulated',%s,%s,%s)", (rid, scenario_id, now, expires, actor, reason, Jsonb(params)))
            audit(conn, actor, "SCENARIO_RUN_REQUESTED", "OK", target=f"scenario_run:{rid}",
                  details={"scenario_id": scenario_id, "parameters": params, "execution_mode": "simulated", "expires_at": _z(expires), "family": scn.family.name})
            return get_run(conn, rid)
    except (RunError, NotFound) as e:
        audit(conn, actor, "SCENARIO_RUN_REQUESTED", "REJECTED", target=target, details={"code": e.code, "message": e.message})
        raise


def sync_catalog_one(conn, s: Scenario) -> None:
    d = s.d
    conn.execute("INSERT INTO scenarios(id,name,category,description,risk_level,injector_type,parameters,enabled,contract) VALUES (%s,%s,%s,%s,%s,%s,%s,true,%s) "
                 "ON CONFLICT (id) DO NOTHING", (s.id, d["name"], d["category"], d["description"], d["risk_level"], d["injector_type"], Jsonb(d["parameters"]), Jsonb(d)))


# ------------------------------------------------------------------------------------------------------------------ execute (worker thread)
def _outcome_summary(o) -> dict:
    return {"fault_start": o.fault_start, "observed_until": o.t_end, "alerts_raw": o.raw_alerts, "alerts_before_fault": o.baseline_false_positives,
            "incident_ids": sorted(set(o.incident_ids.values())), "events_emitted": o.events_emitted, "topology_stale": o.topology_stale,
            "rca": {"primary_suspect": (o.rca or {}).get("primary_suspect"), "confidence_state": (o.rca or {}).get("confidence_state"),
                    "ranked": [h["entity_id"] for h in (o.rca or {}).get("hypotheses", [])[:5]]},
            "impact": {"priority": (o.impact or {}).get("priority"), "affected_services": (o.impact or {}).get("affected_services", [])}}


def execute_run(conn, run_id: str, *, now: datetime | None = None, publish=None) -> dict:
    """Inject (simulated), observe, detect, correlate, RCA, impact: every event through ingest_event on `conn` (autocommit). `publish(ids)` is called
    after each committed event so connected browsers see the incident grow live."""
    now = now or _now()
    run = conn.execute("SELECT * FROM scenario_runs WHERE id=%s", (run_id,)).fetchone()
    if run is None or run["status"] != "PENDING":
        return run
    if run["expires_at"] <= now:
        expire_due(conn, now); return get_run(conn, run_id)
    with conn.transaction():
        claimed = _transition(conn, run_id, "PENDING", "INJECTING")
        if claimed is None:
            return get_run(conn, run_id)                                          # someone else claimed it: exactly one executor
        audit(conn, run["requested_by"], "SCENARIO_INJECTED", "STARTED", target=f"scenario_run:{run_id}", details={"scenario_id": run["scenario_id"], "execution_mode": "simulated"})
    scn = get_scenario(run["scenario_id"])
    try:
        plan = build_plan(scn, run["parameters"])

        def emit(ev: dict):
            out = ingest_event(conn, ev)
            ids = list(touched(conn))
            if ids:
                touched(conn).clear()
                if publish:
                    publish(ids)
            return out.incident_id

        outcome, _ = run_detection(plan, run_id, now, emit)
        if not outcome.incident_ids:
            raise RuntimeError("the injected fault did not produce any incident (nothing was detected)")
        t0 = datetime.fromisoformat(outcome.t_end.replace("Z", "+00:00")) - timedelta(seconds=plan.world.tick_s * (plan.n_detect - 1))
        detection_eval = judge_mod.judge(scn, outcome, None)
        result = {"mode": "simulated", "time_basis": "simulated (the world's clock, not wall-clock)", "t0": _z(t0), "noise_seed": plan.seed, "run_id": run_id, "parameters": plan.params, "outcome": _outcome_summary(outcome),
                  "evaluation_detection_phase": detection_eval,
                  "note": "No physical fault was injected: the scenario's signal model produced simulated telemetry that was fed through the real detection pipeline."}
        with conn.transaction():
            _transition(conn, run_id, "INJECTING", "ACTIVE", injected=True, incident_id=outcome.incident_id, result=Jsonb(result))
            audit(conn, run["requested_by"], "SCENARIO_INJECTED", "OK", incident_id=outcome.incident_id, target=f"scenario_run:{run_id}",
                  details={"scenario_id": run["scenario_id"], "incidents": result["outcome"]["incident_ids"], "events_emitted": outcome.events_emitted})
    except Exception as e:                                                         # noqa: BLE001 - the claim must always be settled
        log.exception("scenario run %s failed", run_id)
        with conn.transaction():
            _transition(conn, run_id, "INJECTING", "FAILED", ended_at=_now(), result=Jsonb({"error": f"{type(e).__name__}: {e}"[:900]}))
            audit(conn, run["requested_by"], "SCENARIO_RUN_FAILED", "FAILED", target=f"scenario_run:{run_id}", details={"error": f"{type(e).__name__}: {e}"[:500]})
    return get_run(conn, run_id)


# ------------------------------------------------------------------------------------------------------------------ recover + verify
def recover_run(conn, run_id: str, *, actor: str, now: datetime | None = None, publish=None) -> dict:
    now = now or _now()
    expire_due(conn, now)
    try:
        with conn.transaction():
            run = conn.execute("SELECT * FROM scenario_runs WHERE id=%s FOR UPDATE", (run_id,)).fetchone()
            if run is None:
                raise NotFound(f"scenario run {run_id} not found")
            if run["status"] == "EXPIRED":
                raise RunExpired("this run's injection already expired; start a new run", expires_at=_z(run["expires_at"]))
            if run["status"] != "ACTIVE":
                raise RunNotActive(f"run is {run['status']}; only an ACTIVE run can be recovered", status=run["status"])
            _transition(conn, run_id, "ACTIVE", "RECOVERING")
            audit(conn, actor, "SCENARIO_RECOVERY_STARTED", "OK", incident_id=run["incident_id"], target=f"scenario_run:{run_id}")
    except (RunError, NotFound) as e:
        audit(conn, actor, "SCENARIO_RECOVERY", "REJECTED", target=f"scenario_run:{run_id}", details={"code": e.code, "message": e.message})
        raise
    scn = get_scenario(run["scenario_id"])
    prior = run["result"] or {}
    ver = None
    try:
        plan = build_plan(scn, run["parameters"])
        t0 = datetime.fromisoformat(prior["t0"].replace("Z", "+00:00"))
        ver = run_recovery(plan, run_id, t0)
        final = judge_mod.with_recovery(scn, prior["evaluation_detection_phase"], ver)       # detection-phase checks as RECORDED at injection time + the recovery check
        result = dict(prior, recovery={"state": ver.state, "verified": ver.verified, "observations": ver.observations, "unrecovered": ver.unrecovered, "regressed": ver.regressed,
                                       "recovered_at": ver.recovered_at, "stability_window_s": ver.stability_window_s, "observed_s": ver.window_observed_s,
                                       "note": "Verified from observed (simulated) telemetry only. The result is recorded on the incident as RECOVERY_EVIDENCE; RESOLVED stays a separate, guarded transition."},
                      evaluation=final)
        with conn.transaction():
            _transition(conn, run_id, "RECOVERING", "COMPLETED", recovered=True, verified=ver.verified, ended_at=_now(), result=Jsonb(result))
            m = final["metrics"]
            conn.execute("INSERT INTO evaluations(id,scenario_run_id,detection_seconds,rca_correct,recovery_verified,false_positive,notes,metrics) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                         (str(uuid.uuid4()), run_id, m["detection_latency_s"], m["rca_correct"], ver.verified, m["false_positive_anomalies"] > 0, final["notes"][:2000], Jsonb({**m, "verdict": final["verdict"], "checks": final["checks"]})))
            audit(conn, actor, "SCENARIO_RECOVERED", "OK", incident_id=run["incident_id"], target=f"scenario_run:{run_id}", details={"verification": ver.state, "verified": ver.verified, "verdict": final["verdict"]})
    except Exception as e:                                                         # noqa: BLE001
        log.exception("scenario recovery %s failed", run_id)
        with conn.transaction():
            _transition(conn, run_id, "RECOVERING", "FAILED", ended_at=_now(), result=Jsonb(dict(prior, error=f"{type(e).__name__}: {e}"[:900])))
            audit(conn, actor, "SCENARIO_RECOVERY", "FAILED", incident_id=run["incident_id"], target=f"scenario_run:{run_id}", details={"error": f"{type(e).__name__}: {e}"[:500]})
        ver = None
    if ver is not None and run["incident_id"]:
        try:
            _record_recovery(conn, run, ver, t0, actor, publish)
        except Exception as e:                                                     # noqa: BLE001 - fails SAFE: no evidence recorded => the incident cannot be resolved
            log.exception("recording recovery evidence for run %s failed", run_id)
            audit(conn, actor, "RECOVERY_EVIDENCE", "FAILED", incident_id=str(run["incident_id"]), target=f"scenario_run:{run_id}", details={"error": f"{type(e).__name__}: {e}"[:500]})
        try:                                                                       # measured AFTER the recovery evidence is on the stream, so the probes see the complete log
            eval_probe.record(conn, run_id, str(run["incident_id"]), fault_start=(prior.get("outcome") or {}).get("fault_start"), recovered_at=ver.recovered_at if ver.verified else None)
        except Exception:                                                          # noqa: BLE001 - a failed probe leaves the probe fields null (reported as unmeasured); it never changes the verdict
            log.exception("evaluation probes for run %s failed", run_id)
    return get_run(conn, run_id)


def _record_recovery(conn, run: dict, ver, t0: datetime, actor: str, publish) -> None:
    """Put the verifier's observations on the incident's durable timeline. If the responders are in MITIGATING the incident moves to RECOVERY_VERIFY first
    (the only status in which evidence counts); in any other status the evidence is still recorded but nothing is advanced. It NEVER resolves: RESOLVED is a
    separate guarded transition that is allowed only when this evidence is verified."""
    iid = str(run["incident_id"])
    inc = get_incident(conn, iid)
    if inc["status"] == "MITIGATING":
        transition_status(conn, iid, "RECOVERY_VERIFY", actor=actor, reason="mitigation applied; automated recovery verification started")
    ev = rec_ev.build_event(run_id=str(run["id"]), incident_id=iid, ver=ver, t0=t0)
    out = ingest_event(conn, ev)
    ids = list(touched(conn))
    if ids:
        touched(conn).clear()
        if publish:
            publish(ids)
    audit(conn, actor, "RECOVERY_EVIDENCE", "OK", incident_id=iid, target=f"scenario_run:{run['id']}",
          details={"verified": ev["payload"]["verified"], "failed_checks": [c["check"] for c in ev["payload"]["checks"] if not c["passed"]], "ingest": out.status, "incident_status_before": inc["status"]})
