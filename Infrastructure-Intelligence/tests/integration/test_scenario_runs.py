"""Stage 14 - scenario runs through the real API, ingestion path and database."""
import time
from datetime import datetime, timedelta, timezone

import psycopg
import pytest
from api_helpers import K, U, assert_error, call, make_client
from ii_platform.scenarios import service as svc

n = lambda db, t, w="true": db.execute(f"SELECT count(*) c FROM {t} WHERE {w}").fetchone()["c"]
TERMINAL = ("ACTIVE", "COMPLETED", "FAILED", "EXPIRED")


class Clock:
    def __init__(self): self.skew = timedelta(0)
    def __call__(self): return datetime.now(timezone.utc) + self.skew
    def advance(self, **kw): self.skew += timedelta(**kw)


@pytest.fixture
def env(db, pg_url):
    clock = Clock()
    with make_client(pg_url, clock=clock) as c:
        yield type("Env", (), {"api": c, "clock": clock, "db": db, "url": pg_url})


def start(env, sid="F01", params=None, role="admin", reason="demo run", key=True):
    return call(env.api, "POST", f"/api/scenarios/{sid}/runs", role, {"parameters": params or {}, "reason": reason}, key=K() if key else None)


def wait(env, rid, until=TERMINAL, timeout=90):
    end = time.time() + timeout
    while time.time() < end:
        r = call(env.api, "GET", f"/api/scenario-runs/{rid}", "viewer").json()["run"]
        if r["status"] in until:
            return r
        time.sleep(0.25)
    raise AssertionError(f"run {rid} did not reach {until}: {r['status']}")


def run_active(env, sid="F01", **kw):
    r = start(env, sid, **kw); assert r.status_code == 202, r.text
    return wait(env, r.json()["run"]["run_id"])


def recover(env, rid, role="admin"):
    return call(env.api, "POST", f"/api/scenario-runs/{rid}/recover", role, None, key=K())


# ================================================================ catalog
def test_catalog_lists_all_fifty_and_is_mirrored_into_the_scenarios_table(env):
    r = call(env.api, "GET", "/api/scenarios", "viewer").json()
    assert r["count"] == 50 and {i["scenario_id"] for i in r["items"]} == {f"F{i:02d}" for i in range(1, 51)}
    assert all(i["execution_mode"] == "simulated" and "seed" in i["parameter_bounds"] for i in r["items"])
    assert call(env.api, "GET", "/api/scenarios?category=database", "viewer").json()["count"] == 10
    assert n(env.db, "scenarios") == 50 and n(env.db, "scenarios", "contract IS NOT NULL") == 50
    one = call(env.api, "GET", "/api/scenarios/F21", "viewer").json()
    assert one["scenario"]["ground_truth"]["root_cause"] == "ii-redis" and "never read" not in one["note"] and "ONLY to judge" in one["note"]
    assert_error(call(env.api, "GET", "/api/scenarios/F99", "viewer"), 404, "NOT_FOUND")


# ================================================================ request validation (nothing runs unless valid, bounded and authorised)
def test_start_requires_idempotency_key_reason_and_a_known_scenario(env):
    assert_error(start(env, key=False), 400, "IDEMPOTENCY_KEY_REQUIRED")
    assert_error(call(env.api, "POST", "/api/scenarios/F01/runs", "admin", {"parameters": {}, "reason": ""}, key=K()), 400, "VALIDATION_ERROR")
    assert_error(start(env, "F99"), 404, "NOT_FOUND")
    assert n(env.db, "scenario_runs") == 0
    assert n(env.db, "audit_log", "action='SCENARIO_RUN_REQUESTED' AND result='REJECTED'") == 1          # the unknown-scenario refusal is audited


@pytest.mark.parametrize("params", [{"severity": 5}, {"severity": 0}, {"duration_s": 1}, {"duration_s": 99999}, {"severity": True}, {"severity": "high"}, {"nope": 1}, {"seed": -1}, {"seed": 1.5}, {"command": "rm -rf /"}])
def test_invalid_or_out_of_bounds_parameters_are_400_audited_and_store_nothing(env, params):
    assert_error(start(env, params=params), 400, "INVALID_SCENARIO_PARAMETERS")
    assert n(env.db, "scenario_runs") == 0 and n(env.db, "incidents") == 0 and n(env.db, "raw_events") == 0
    assert n(env.db, "audit_log", "action='SCENARIO_RUN_REQUESTED' AND result='REJECTED'") == 1


@pytest.mark.parametrize("field", ["command", "cmd", "shell", "script", "target", "host", "argv"])
def test_a_command_like_field_in_the_body_is_rejected_outright(env, field):
    r = call(env.api, "POST", "/api/scenarios/F01/runs", "admin", {"parameters": {}, "reason": "x", field: "rm -rf /"}, key=K())
    assert_error(r, 400, "VALIDATION_ERROR")
    assert n(env.db, "scenario_runs") == 0


def test_only_an_admin_can_start_or_recover_and_service_roles_cannot(env):
    for role in ("viewer", "responder", "service"):
        assert_error(start(env, role=role), 403, "FORBIDDEN")
    assert n(env.db, "scenario_runs") == 0 and n(env.db, "audit_log", "action='AUTHZ_DENIED'") == 3


def test_same_idempotency_key_starts_exactly_one_run(env):
    key = K()
    a = call(env.api, "POST", "/api/scenarios/F01/runs", "admin", {"parameters": {}, "reason": "r"}, key=key)
    b = call(env.api, "POST", "/api/scenarios/F01/runs", "admin", {"parameters": {}, "reason": "r"}, key=key)
    assert a.status_code == b.status_code == 202 and b.headers["Idempotent-Replay"] == "true" and a.json()["run"]["run_id"] == b.json()["run"]["run_id"]
    wait(env, a.json()["run"]["run_id"])
    assert n(env.db, "scenario_runs") == 1 and n(env.db, "incidents") == 1
    assert_error(call(env.api, "POST", "/api/scenarios/F01/runs", "admin", {"parameters": {}, "reason": "different"}, key=key), 409, "IDEMPOTENCY_KEY_REUSED")


def test_one_run_per_scenario_and_a_global_concurrency_limit(env):
    first = start(env, "F01"); assert first.status_code == 202
    assert_error(start(env, "F01"), 409, "SCENARIO_ALREADY_RUNNING")
    others = [start(env, s) for s in ("F02", "F05")]; assert all(o.status_code == 202 for o in others)
    assert_error(start(env, "F06"), 409, "SCENARIO_RUN_LIMIT")
    for r in [first, *others]:
        wait(env, r.json()["run"]["run_id"])


# ================================================================ a real run: injection -> incident, only through ingestion
def test_a_run_becomes_an_explainable_incident_only_through_the_ingestion_path(env):
    published = []
    env.api.app.state.bus.publish = lambda ids: published.append(list(ids))
    run = run_active(env, "F01")
    assert run["status"] == "ACTIVE" and run["injected"] and not run["recovered"] and run["execution_mode"] == "simulated" and run["requested_by"] == "root"
    iid = run["incident_id"]; assert iid and run["result"]["mode"] == "simulated" and "No physical fault" in run["result"]["note"]
    tl = call(env.api, "GET", f"/api/incidents/{iid}/timeline", "viewer").json()["events"]
    first = {}
    for e in tl: first.setdefault(e["event_type"], e["sequence"])
    assert first["ANOMALY_DETECTED"] < first["CORRELATION_RESULT"] < first["RCA_RESULT"] < first["IMPACT_RESULT"]
    assert [e["sequence"] for e in tl] == list(range(1, len(tl) + 1))
    inc = call(env.api, "GET", f"/api/incidents/{iid}", "viewer").json()["incident"]
    assert inc["primary_suspect"] == run["result"]["outcome"]["rca"]["primary_suspect"] == "ii-postgres" and inc["priority_source"] == "impact_analysis"
    ev = call(env.api, "GET", f"/api/incidents/{iid}/evidence", "viewer").json()["items"]
    assert {e["provenance"] for e in ev if e["evidence_type"] == "anomaly"} == {"simulated"}                  # simulated data is never labelled observed
    assert any(e["evidence_type"] == "scenario_ground_truth" for e in ev)                                       # the label is visible, as evaluation context
    # every event of the incident arrived through ingest_event: each has a PROCESSED raw_events row from the engine producer
    engine_events = n(env.db, "incident_events", f"incident_id='{iid}' AND producer='intelligence-engine'")
    assert engine_events == n(env.db, "raw_events", f"incident_id='{iid}' AND status='PROCESSED' AND producer='intelligence-engine'") > 5
    assert n(env.db, "raw_events", "status='REJECTED'") == 0
    acts = [r["action"] for r in env.db.execute("SELECT action FROM audit_log WHERE action LIKE 'SCENARIO%%' ORDER BY created_at, id").fetchall()]
    assert acts == ["SCENARIO_RUN_REQUESTED", "SCENARIO_INJECTED", "SCENARIO_INJECTED"]                        # requested, started, completed
    assert any(iid in ids for ids in published)                                                                  # connected browsers were woken after the commits


def test_same_request_gives_the_same_outcome_and_another_seed_is_a_different_but_valid_run(env):
    def one(**kw):
        run = run_active(env, "F02", **kw)
        return recover(env, run["run_id"]).json()["run"]                                   # completing it frees the scenario for the next run
    a, b, c = one(), one(), one(params={"seed": 3})
    sig = lambda r: (r["result"]["outcome"]["rca"], r["result"]["outcome"]["alerts_raw"], r["result"]["outcome"]["impact"], r["result"]["evaluation"]["verdict"], r["result"]["recovery"]["state"])
    assert sig(a) == sig(b)                                                               # identical request => identical observable outcome
    assert (a["result"]["noise_seed"], c["result"]["noise_seed"]) == ("F02|0", "F02|3") and a["run_id"] != b["run_id"] and a["incident_id"] != b["incident_id"]
    assert c["status"] == "COMPLETED" and c["result"]["outcome"]["rca"]["primary_suspect"] == "ii-postgres"


def test_two_simultaneous_failures_stay_two_separate_incidents(env):
    a = start(env, "F01").json()["run"]["run_id"]; b = start(env, "F21").json()["run"]["run_id"]
    ra, rb = wait(env, a), wait(env, b)
    assert ra["incident_id"] and rb["incident_id"] and ra["incident_id"] != rb["incident_id"] and n(env.db, "incidents") == 2
    assert ra["result"]["outcome"]["rca"]["primary_suspect"] == "ii-postgres" and rb["result"]["outcome"]["rca"]["primary_suspect"] == "ii-redis"
    for r, other in ((ra, rb), (rb, ra)):
        ev = env.db.execute("SELECT payload FROM evidence WHERE incident_id=%s", (r["incident_id"],)).fetchall()
        assert other["run_id"] not in str(ev)                                                                    # no cross-contamination between runs


def test_a_failed_worker_settles_the_run_as_failed_and_never_leaves_it_hanging(env, monkeypatch):
    def boom(*a, **k): raise RuntimeError("injector exploded")
    monkeypatch.setattr(svc, "run_detection", boom)
    r = run_active(env, "F01")
    assert r["status"] == "FAILED" and "injector exploded" in r["result"]["error"] and r["ended_at"] and not r["injected"] and r["incident_id"] is None
    assert n(env.db, "audit_log", "action='SCENARIO_RUN_FAILED'") == 1
    assert_error(recover(env, r["run_id"]), 409, "SCENARIO_RUN_NOT_ACTIVE")
    assert start(env, "F01").status_code == 202                                                                   # a failed run does not block the scenario
    time.sleep(0.1)


# ================================================================ recovery + verification (scenario level; incident status is Stage 15)
def test_recover_verifies_from_telemetry_records_an_evaluation_and_never_moves_an_unmitigated_incident(env):
    run = run_active(env, "F01"); iid = run["incident_id"]
    before = call(env.api, "GET", f"/api/incidents/{iid}", "viewer").json()["incident"]
    r = recover(env, run["run_id"]); assert r.status_code == 200, r.text
    done = r.json()["run"]
    assert done["status"] == "COMPLETED" and done["recovered"] and done["verified"] and done["result"]["recovery"]["state"] == "VERIFIED"
    assert done["result"]["evaluation"]["verdict"] == "PASS" and done["result"]["recovery"]["observations"]
    ev = env.db.execute("SELECT * FROM evaluations WHERE scenario_run_id=%s", (run["run_id"],)).fetchone()
    assert ev["recovery_verified"] is True and ev["rca_correct"] is True and ev["metrics"]["verdict"] == "PASS" and ev["metrics"]["time_basis"] == "simulated"
    after = call(env.api, "GET", f"/api/incidents/{iid}", "viewer").json()["incident"]
    assert (after["status"], after["version"]) == (before["status"], before["version"]) and after["last_sequence"] == before["last_sequence"] + 1      # evidence recorded, status NOT advanced (Stage 15)
    assert n(env.db, "incident_events", f"incident_id='{iid}' AND event_type='RECOVERY_EVIDENCE'") == 1
    assert_error(recover(env, run["run_id"]), 409, "SCENARIO_RUN_NOT_ACTIVE")                                     # exactly once


def test_a_partial_recovery_scenario_is_recorded_as_not_verified_and_that_is_the_expected_pass(env):
    run = run_active(env, "F50"); done = recover(env, run["run_id"]).json()["run"]
    assert done["verified"] is False and done["result"]["recovery"]["state"] == "NOT_RECOVERED" and done["result"]["evaluation"]["verdict"] == "PASS"
    assert any(not o["ok"] for o in done["result"]["recovery"]["observations"])
    assert env.db.execute("SELECT recovery_verified FROM evaluations").fetchone()["recovery_verified"] is False


def test_recover_on_unknown_or_pending_or_foreign_run(env):
    assert_error(recover(env, U()), 404, "NOT_FOUND")
    assert_error(recover(env, run_active(env, "F01")["run_id"], role="responder"), 403, "FORBIDDEN")


# ================================================================ expiry + restart safety
def test_an_unrecovered_run_auto_expires_and_can_never_be_recovered_afterwards(env):
    run = run_active(env, "F01")
    env.clock.advance(hours=3)
    r = call(env.api, "GET", f"/api/scenario-runs/{run['run_id']}", "viewer").json()["run"]
    assert r["status"] == "EXPIRED" and r["result"]["expired"] and "NEVER verified" in r["result"]["note"] and r["ended_at"] and not r["verified"]
    assert_error(recover(env, run["run_id"]), 409, "SCENARIO_RUN_EXPIRED")
    assert n(env.db, "evaluations") == 0 and n(env.db, "audit_log", "action='SCENARIO_RUN_EXPIRED'") == 1
    assert start(env, "F01").status_code == 202


def test_every_run_has_an_expiry_bounded_by_the_hard_ceiling(env):
    run = run_active(env, "F01", params={"duration_s": 600})
    exp = datetime.fromisoformat(run["expires_at"].replace("Z", "+00:00")) - datetime.fromisoformat(run["started_at"].replace("Z", "+00:00"))
    assert timedelta(0) < exp <= timedelta(seconds=3600)


def test_restart_fails_unfinished_runs_but_an_active_run_survives_and_can_still_be_recovered(env, pg_url):
    run = run_active(env, "F01")
    pending = svc.request_run(env.db, "F02", parameters={}, reason="queued when the process died", actor="root")           # never executed: its worker died with the process
    with make_client(pg_url) as c2:                                                                              # a fresh API process on the same database
        lost = call(c2, "GET", f"/api/scenario-runs/{pending['id']}", "viewer").json()["run"]
        assert lost["status"] == "FAILED" and "restart" in lost["result"]["error"]
        r = call(c2, "POST", f"/api/scenario-runs/{run['run_id']}/recover", "admin", None, key=K())
        assert r.status_code == 200 and r.json()["run"]["verified"] is True                                       # deterministic timeline re-derived after the restart


# ================================================================ the database refuses illegal run states on its own
def mk(db, **kw):
    rid = U(); db.execute("INSERT INTO scenarios(id,name,category,description,risk_level,injector_type,parameters) VALUES ('X1','n','database','d','low','database.x','{}') ON CONFLICT DO NOTHING")
    cols = {"id": rid, "scenario_id": "X1", "started_at": datetime.now(timezone.utc), "status": "PENDING", "expires_at": datetime.now(timezone.utc) + timedelta(hours=1), "requested_by": "a", **kw}
    db.execute(f"INSERT INTO scenario_runs({','.join(cols)}) VALUES ({','.join('%s' for _ in cols)})", list(cols.values()))
    return rid


def test_db_refuses_physical_mode_unverifiable_flags_and_missing_expiry(db):
    for bad in (dict(execution_mode="physical"), dict(verified=True), dict(recovered=True), dict(status="WHATEVER"), dict(status="COMPLETED"), dict(status="ACTIVE"), dict(status="FAILED"),
                dict(expires_at=datetime(2000, 1, 1, tzinfo=timezone.utc))):
        with pytest.raises(psycopg.errors.CheckViolation):
            mk(db, **bad)
    mk(db)


def test_db_enforces_the_run_lifecycle_and_immutability(db):
    rid = mk(db)
    for to in ("ACTIVE", "RECOVERING", "COMPLETED"):
        with pytest.raises(psycopg.errors.CheckViolation, match="not an allowed transition"):
            db.execute("UPDATE scenario_runs SET status=%s WHERE id=%s", (to, rid))
    for col, val in (("requested_by", "evil"), ("parameters", '{"x":1}'), ("execution_mode", "simulated"), ("scenario_id", "X1")):
        if col in ("execution_mode", "scenario_id"):
            db.execute(f"UPDATE scenario_runs SET {col}=%s WHERE id=%s", (val, rid)); continue                     # unchanged value is fine
        with pytest.raises(psycopg.errors.CheckViolation, match="immutable"):
            db.execute(f"UPDATE scenario_runs SET {col}=%s WHERE id=%s", (val, rid))
    db.execute("UPDATE scenario_runs SET status='INJECTING' WHERE id=%s", (rid,))
    db.execute("UPDATE scenario_runs SET status='ACTIVE', injected=true WHERE id=%s", (rid,))
    with pytest.raises(psycopg.errors.CheckViolation, match="cannot be un-set"):
        db.execute("UPDATE scenario_runs SET injected=false WHERE id=%s", (rid,))
    db.execute("UPDATE scenario_runs SET status='EXPIRED', ended_at=now() WHERE id=%s", (rid,))
    with pytest.raises(psycopg.errors.CheckViolation, match="finished scenario run is immutable"):
        db.execute("UPDATE scenario_runs SET status='ACTIVE' WHERE id=%s", (rid,))


def test_db_allows_one_evaluation_per_run(db):
    rid = mk(db)
    db.execute("INSERT INTO evaluations(id,scenario_run_id) VALUES (%s,%s)", (U(), rid))
    with pytest.raises(psycopg.errors.UniqueViolation):
        db.execute("INSERT INTO evaluations(id,scenario_run_id) VALUES (%s,%s)", (U(), rid))


def test_db_transition_table_mirrors_the_documented_lifecycle(db):
    edges = {(r["from_status"], r["to_status"]) for r in db.execute("SELECT * FROM scenario_run_transitions").fetchall()}
    assert edges == {("PENDING", "INJECTING"), ("PENDING", "EXPIRED"), ("PENDING", "FAILED"), ("INJECTING", "ACTIVE"), ("INJECTING", "FAILED"), ("ACTIVE", "RECOVERING"),
                     ("ACTIVE", "EXPIRED"), ("ACTIVE", "FAILED"), ("RECOVERING", "COMPLETED"), ("RECOVERING", "FAILED")}
