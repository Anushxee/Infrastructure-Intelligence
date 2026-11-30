"""Stage 15 / GATE F - an incident can be RESOLVED only on verified, observed recovery evidence (never because a command 'succeeded')."""
import pytest
from api_helpers import K, U, assert_error, call
from test_scenario_runs import env, recover, run_active, wait  # noqa: F401  (fixtures + helpers shared with the Stage 14 tests)

PATH = ["ACKNOWLEDGED", "TRIAGED", "INVESTIGATING", "MITIGATING"]


def status(env, iid, to, role="responder", reason=None, version=None):
    inc = call(env.api, "GET", f"/api/incidents/{iid}", "viewer").json()["incident"]
    body = {"status": to, "expected_version": version or inc["version"]}
    if reason: body["reason"] = reason
    return call(env.api, "PATCH", f"/api/incidents/{iid}/status", role, body, key=K())


def advance(env, iid, upto):
    for s in PATH[: PATH.index(upto) + 1]:
        r = status(env, iid, s); assert r.status_code == 200, r.text


def rec(env, iid):
    r = call(env.api, "GET", f"/api/incidents/{iid}/recovery", "viewer"); assert r.status_code == 200, r.text
    return r.json()


def evs(env, iid, et="RECOVERY_EVIDENCE"):
    return env.db.execute("SELECT * FROM incident_events WHERE incident_id=%s AND event_type=%s ORDER BY sequence", (iid, et)).fetchall()


def test_gate_f_verified_recovery_allows_resolved_and_only_then(env):
    run = run_active(env, "F01"); iid = run["incident_id"]
    advance(env, iid, "MITIGATING")
    assert rec(env, iid)["phase"] == "NOT_IN_RECOVERY" and rec(env, iid)["can_resolve"] is False
    assert_error(status(env, iid, "RESOLVED"), 409, "INVALID_TRANSITION")                      # cannot skip RECOVERY_VERIFY
    r = recover(env, run["run_id"]); assert r.status_code == 200, r.text
    assert r.json()["run"]["verified"] is True
    inc = call(env.api, "GET", f"/api/incidents/{iid}", "viewer").json()["incident"]
    assert inc["status"] == "RECOVERY_VERIFY"                                                  # recovery run moved it into verification, NOT to RESOLVED
    e = evs(env, iid); assert len(e) == 1 and e[0]["payload"]["verified"] is True and e[0]["producer"] == "intelligence-engine"
    kinds = {c["check"] for c in e[0]["payload"]["checks"]}
    assert {"telemetry", "stability_window", "regression"} <= kinds and all(c["passed"] for c in e[0]["payload"]["checks"])
    rv = rec(env, iid); assert rv["phase"] == "VERIFIED" and rv["can_resolve"] is True and rv["blocking"] == []
    ok = status(env, iid, "RESOLVED"); assert ok.status_code == 200, ok.text
    assert ok.json()["incident"]["status"] == "RESOLVED" and rec(env, iid)["phase"] == "RESOLVED"


def test_gate_f_partial_recovery_f50_never_reaches_resolved(env):
    run = run_active(env, "F50"); iid = run["incident_id"]
    advance(env, iid, "MITIGATING")
    r = recover(env, run["run_id"]); assert r.status_code == 200
    assert r.json()["run"]["verified"] is False and r.json()["run"]["result"]["recovery"]["state"] in ("NOT_RECOVERED", "REGRESSED")
    assert call(env.api, "GET", f"/api/incidents/{iid}", "viewer").json()["incident"]["status"] == "RECOVERY_VERIFY"
    e = evs(env, iid)[0]["payload"]; assert e["verified"] is False and any(not c["passed"] for c in e["checks"])
    rv = rec(env, iid)
    assert rv["phase"] == "NOT_VERIFIED" and rv["can_resolve"] is False and rv["blocking"] and rv["failed_checks"]
    for role in ("responder", "admin"):
        assert_error(status(env, iid, "RESOLVED", role=role), 409, "GUARD_FAILED")      # no role, however privileged, can click it through
    assert call(env.api, "GET", f"/api/incidents/{iid}", "viewer").json()["incident"]["status"] == "RECOVERY_VERIFY"
    back = status(env, iid, "MITIGATING", reason="recovery incomplete - more mitigation needed"); assert back.status_code == 200      # controlled backward step (D-27)


def test_a_mitigation_action_result_is_not_recovery_evidence(env):
    run = run_active(env, "F01"); iid = run["incident_id"]
    advance(env, iid, "MITIGATING"); assert status(env, iid, "RECOVERY_VERIFY").status_code == 200
    assert rec(env, iid)["phase"] == "AWAITING_EVIDENCE" and "no RECOVERY_EVIDENCE" in rec(env, iid)["blocking"][0]
    assert_error(status(env, iid, "RESOLVED"), 409, "GUARD_FAILED")                    # in RECOVERY_VERIFY with no evidence: still blocked


def test_evidence_recorded_before_recovery_verify_does_not_count(env):
    run = run_active(env, "F01"); iid = run["incident_id"]
    advance(env, iid, "INVESTIGATING")                                                         # NOT mitigating: recovery run records evidence but advances nothing
    assert recover(env, run["run_id"]).status_code == 200
    assert len(evs(env, iid)) == 1 and call(env.api, "GET", f"/api/incidents/{iid}", "viewer").json()["incident"]["status"] == "INVESTIGATING"
    assert status(env, iid, "MITIGATING").status_code == 200 and status(env, iid, "RECOVERY_VERIFY").status_code == 200
    assert rec(env, iid)["can_resolve"] is False and rec(env, iid)["phase"] == "AWAITING_EVIDENCE"      # old evidence predates entering RECOVERY_VERIFY
    assert_error(status(env, iid, "RESOLVED"), 409, "GUARD_FAILED")


def test_verified_regression_after_resolution_allows_reopen_and_nothing_else_does(env):
    run = run_active(env, "F01"); iid = run["incident_id"]
    advance(env, iid, "MITIGATING"); assert recover(env, run["run_id"]).status_code == 200
    assert status(env, iid, "RESOLVED").status_code == 200
    assert_error(status(env, iid, "REOPENED", reason="feels broken again"), 409, "GUARD_FAILED")          # an opinion is not a verified regression
    bad = {"event_id": U(), "event_type": "RECOVERY_EVIDENCE", "schema_version": 1, "occurred_at": "2026-10-20T12:30:00Z", "producer": "intelligence-engine", "correlation_id": U(),
           "incident_id": iid, "payload": {"scenario_run_id": None, "verified": False, "checks": [{"check": "regression", "passed": False, "observed_at": "2026-10-20T12:30:00Z", "detail": "ii-postgres:connection_count anomalous again"}]}}
    r = call(env.api, "POST", "/api/events", "service", bad, key=K()); assert r.status_code in (200, 201, 202), r.text
    rv = rec(env, iid); assert rv["phase"] == "REGRESSED" and rv["reopen_allowed"] is True
    assert status(env, iid, "REOPENED", reason="verified regression: connection_count anomalous again").status_code == 200


def test_recover_is_not_repeatable_and_evidence_event_is_deterministic(env):
    run = run_active(env, "F01"); iid = run["incident_id"]; advance(env, iid, "MITIGATING")
    assert recover(env, run["run_id"]).status_code == 200
    assert_error(recover(env, run["run_id"]), 409, "SCENARIO_RUN_NOT_ACTIVE")
    assert len(evs(env, iid)) == 1


def test_recovery_endpoint_is_read_only_and_authenticated(env):
    run = run_active(env, "F01"); iid = run["incident_id"]
    assert call(env.api, "GET", f"/api/incidents/{iid}/recovery", None).status_code == 401
    assert call(env.api, "POST", f"/api/incidents/{iid}/recovery", "admin").status_code in (404, 405)
    assert_error(call(env.api, "GET", f"/api/incidents/{U()}/recovery", "viewer"), 404, "NOT_FOUND")


# ---- pure: the evidence builder
def test_every_scenario_verification_maps_to_a_schema_valid_event_that_agrees_with_the_verifier():
    from datetime import datetime, timezone
    from ii_shared import contracts
    from ii_scenarios.contract import load_all
    from ii_scenarios.recovery_evidence import build_event
    from ii_scenarios.runner import build_plan, run_recovery
    t0 = datetime(2026, 10, 20, 10, 0, tzinfo=timezone.utc)
    for sid in ("F01", "F12", "F15", "F26", "F41", "F50"):
        ver = run_recovery(build_plan(load_all()[sid], {}), "run-" + sid, t0)
        ev = build_event(run_id="00000000-0000-4000-8000-0000000000" + sid[1:], incident_id=U(), ver=ver, t0=t0)
        contracts.validate_event(ev)
        assert ev["payload"]["verified"] == ver.verified, sid
        assert (not ver.verified) == any(not c["passed"] for c in ev["payload"]["checks"]), sid


def test_a_returning_fault_produces_its_own_failed_regression_check():
    from datetime import datetime, timezone
    from ii_scenarios.contract import load_all
    from ii_scenarios.recovery_evidence import build_event
    from ii_scenarios.runner import build_plan, run_recovery
    t0 = datetime(2026, 10, 20, 10, 0, tzinfo=timezone.utc)
    ver = run_recovery(build_plan(load_all()["F15"], {}), "r15", t0)
    ev = build_event(run_id=U(), incident_id=U(), ver=ver, t0=t0)
    reg = [c for c in ev["payload"]["checks"] if c["check"] == "regression"]
    assert len(reg) == 1 and reg[0]["passed"] is False and "ii-product-service:request_latency_ms" in reg[0]["detail"]


def test_edge_recovery_criteria_are_reported_as_dependency_checks():
    from datetime import datetime, timezone
    from ii_scenarios.contract import load_all
    from ii_scenarios.recovery_evidence import build_event
    from ii_scenarios.runner import build_plan, run_recovery
    t0 = datetime(2026, 10, 20, 10, 0, tzinfo=timezone.utc)
    ver = run_recovery(build_plan(load_all()["F41"], {}), "r41", t0)
    ev = build_event(run_id=U(), incident_id=U(), ver=ver, t0=t0)
    dep = [c for c in ev["payload"]["checks"] if c["check"] == "dependency"]
    assert dep and all("[peer=" in c["detail"] for c in dep) and ev["payload"]["verified"] is True
