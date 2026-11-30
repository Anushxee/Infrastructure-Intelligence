"""D-27 (owner decision): CONTROLLED BACKWARD STATE TRANSITIONS + explicit, auditable reopening.
Covers: state machine, contract, service, API, persistence, audit, DB-level bypass protection, regression lifecycle."""
import json, re, uuid
from pathlib import Path
import psycopg, pytest
from api_helpers import assert_error, call, make_client, new_incident as api_new_incident
from ii_platform.incident import InvalidTransition, create_incident, get_incident, get_timeline, load_machine, transition_status
from ii_platform.incident.state import load_machine as _lm
from ii_platform.ingestion import ingest_event
from ii_shared import contracts

ROOT = Path(__file__).resolve().parents[2]
U = lambda: str(uuid.uuid4())
M = load_machine()
BACKWARD = [("MITIGATING", "INVESTIGATING"), ("RECOVERY_VERIFY", "MITIGATING"), ("RECOVERY_VERIFY", "INVESTIGATING")]
PATH = {"MITIGATING": ("ACKNOWLEDGED", "TRIAGED", "INVESTIGATING", "MITIGATING"), "RECOVERY_VERIFY": ("ACKNOWLEDGED", "TRIAGED", "INVESTIGATING", "MITIGATING", "RECOVERY_VERIFY")}


def mk(db):
    inc, _ = create_incident(db, title="t", priority="HIGH", priority_source="manual", priority_rationale=["x"], detected_at="2026-10-03T08:00:00Z",
                             affected_services=["ii-postgres"], actor="tester")
    return str(inc["id"])


def go(db, iid, *targets, reason="step"):
    for t in targets:
        transition_status(db, iid, t, actor="alice", reason=reason)


def evidence(db, iid, verified, passed=True):
    env = {"event_id": U(), "event_type": "RECOVERY_EVIDENCE", "schema_version": 1, "occurred_at": "2026-10-03T09:00:00Z", "producer": "recovery-verifier",
           "correlation_id": U(), "incident_id": iid, "payload": {"scenario_run_id": None, "verified": verified,
           "checks": [{"check": "dependency", "passed": passed, "observed_at": "2026-10-03T09:00:00Z", "detail": "edge"}]}}
    ingest_event(db, env)


def status_events(db, iid):
    return [e for e in get_timeline(db, iid) if e["event_type"] == "INCIDENT_STATUS_CHANGED"]


def audits(db, iid, result="OK"):
    return db.execute("SELECT * FROM audit_log WHERE incident_id=%s AND action='STATUS_CHANGE' AND result=%s ORDER BY created_at, id", (iid, result)).fetchall()


# ===================================================================== 1. state machine (config)
def test_backward_edges_are_exactly_the_owner_approved_set():
    assert {tuple(k.split("->")) for k in M.backward} == set(BACKWARD)
    assert {tuple(k.split("->")) for k in M.reason_required} == set(BACKWARD) | {("RESOLVED", "REOPENED")}
    for a, b in BACKWARD:
        assert b in M.allowed(a) and M.is_backward(a, b) and M.needs_reason(a, b) and M.required_guard(a, b) is None


@pytest.mark.parametrize("a,b", BACKWARD)
@pytest.mark.parametrize("reason", [None, "", "   ", "\n\t"])
def test_machine_rejects_backward_without_a_real_reason(a, b, reason):
    with pytest.raises(InvalidTransition) as e:
        M.check(a, b, frozenset(), reason)
    assert e.value.code == "REASON_REQUIRED"
    M.check(a, b, frozenset(), "mitigation failed")


def test_no_other_backward_or_skipping_edge_exists():
    order = {s: i for i, s in enumerate(M.order)}
    for a, ts in M.transitions.items():
        for b in ts:
            if a in order and b in order and (a, b) not in BACKWARD:
                assert order[b] == order[a] + 1, (a, b)


def _cfg(tmp_path, mutate):
    d = json.loads((ROOT / "shared/constants/incident_state_machine.json").read_text()); mutate(d)
    p = tmp_path / "m.json"; p.write_text(json.dumps(d)); return str(p)


def test_config_rejects_undeclared_backward_edge(tmp_path):
    with pytest.raises(ValueError, match="not declared in 'backward'"):
        _lm(_cfg(tmp_path, lambda d: d["transitions"]["INVESTIGATING"].append("TRIAGED")))


def test_config_rejects_backward_edge_that_does_not_need_a_reason(tmp_path):
    with pytest.raises(ValueError, match="must require a reason"):
        _lm(_cfg(tmp_path, lambda d: d["reason_required"].remove("MITIGATING->INVESTIGATING")))


def test_config_rejects_forward_edge_declared_backward(tmp_path):
    def m(d): d["backward"].append("INVESTIGATING->MITIGATING"); d["reason_required"].append("INVESTIGATING->MITIGATING")
    with pytest.raises(ValueError, match="does not go backwards"):
        _lm(_cfg(tmp_path, m))


# ===================================================================== 2. contract
def _schema():
    return json.loads((ROOT / "shared/contracts/events/incident_status_changed.schema.json").read_text())


def test_contract_reason_rule_is_in_sync_with_the_state_machine():
    pairs = {(c["properties"]["from_status"]["const"], c["properties"]["to_status"]["const"]) for c in _schema()["allOf"][0]["if"]["anyOf"]}
    assert pairs == {tuple(k.split("->")) for k in M.reason_required}


@pytest.mark.parametrize("a,b", BACKWARD + [("RESOLVED", "REOPENED")])
@pytest.mark.parametrize("reason,ok", [(None, False), ("", False), ("  ", False), ("because", True)])
def test_contract_requires_reason_on_backward_and_reopen(a, b, reason, ok):
    p = {"from_status": a, "to_status": b, "actor": "alice", "reason": reason, "version": 5}
    if ok:
        contracts.validate("events/incident_status_changed.schema.json", p)
    else:
        with pytest.raises(contracts.ContractViolation):
            contracts.validate("events/incident_status_changed.schema.json", p)


def test_contract_does_not_demand_a_reason_for_forward_moves():
    contracts.validate("events/incident_status_changed.schema.json", {"from_status": "DETECTED", "to_status": "ACKNOWLEDGED", "actor": "a", "reason": None, "version": 2})


# ===================================================================== 3. service + persistence + audit
@pytest.mark.parametrize("a,b", BACKWARD)
def test_backward_transition_persists_reason_in_event_and_audit(db, a, b):
    iid = mk(db); go(db, iid, *PATH[a])
    before = get_incident(db, iid)
    inc, evs = transition_status(db, iid, b, actor="alice", reason="  restart did not clear 5xx  ")
    assert inc["status"] == b and inc["version"] == before["version"] + 1
    assert evs[0]["payload"] == {"from_status": a, "to_status": b, "actor": "alice", "reason": "restart did not clear 5xx", "version": inc["version"]}
    tl = status_events(db, iid)[-1]
    assert tl["payload"]["reason"] == "restart did not clear 5xx" and tl["payload"]["from_status"] == a
    contracts.validate_event({"event_id": str(tl["event_id"]), "event_type": "INCIDENT_STATUS_CHANGED", "schema_version": 1, "occurred_at": "2026-10-03T08:00:00Z",
                              "producer": "incident-platform", "correlation_id": iid, "incident_id": iid, "payload": tl["payload"]})
    a_row = audits(db, iid)[-1]
    assert a_row["actor"] == "alice" and a_row["details"] == {"from": a, "to": b, "version": inc["version"], "reason": "restart did not clear 5xx", "direction": "backward"}
    seqs = [e["sequence"] for e in get_timeline(db, iid)]
    assert seqs == list(range(1, len(seqs) + 1))


@pytest.mark.parametrize("a,b", BACKWARD)
@pytest.mark.parametrize("reason", [None, "", "   "])
def test_backward_without_reason_changes_nothing_and_is_audited_as_rejected(db, a, b, reason):
    iid = mk(db); go(db, iid, *PATH[a])
    before = get_incident(db, iid); n_events = len(get_timeline(db, iid))
    with pytest.raises(InvalidTransition) as e:
        transition_status(db, iid, b, actor="alice", reason=reason)
    assert e.value.code == "REASON_REQUIRED"
    after = get_incident(db, iid)
    assert (after["status"], after["version"], after["last_sequence"]) == (before["status"], before["version"], before["last_sequence"])
    assert len(get_timeline(db, iid)) == n_events
    rej = audits(db, iid, "REJECTED")[-1]
    assert rej["details"]["code"] == "REASON_REQUIRED" and (rej["details"]["from"], rej["details"]["to"]) == (a, b)


def test_forward_transitions_still_need_no_reason_and_store_null(db):
    iid = mk(db); transition_status(db, iid, "ACKNOWLEDGED", actor="a")
    assert status_events(db, iid)[-1]["payload"]["reason"] is None and audits(db, iid)[-1]["details"]["direction"] == "forward"


def test_stale_version_still_wins_over_backward_move(db):
    iid = mk(db); go(db, iid, *PATH["MITIGATING"])
    from ii_platform.incident import VersionConflict
    with pytest.raises(VersionConflict):
        transition_status(db, iid, "INVESTIGATING", actor="a", reason="r", expected_version=1)


# ===================================================================== 4/5/6. failed mitigation never resolves; verification is objective
def test_failed_mitigation_cannot_be_resolved_directly(db):
    iid = mk(db); go(db, iid, *PATH["MITIGATING"])
    transition_status(db, iid, "INVESTIGATING", actor="a", reason="mitigation failed")
    with pytest.raises(InvalidTransition) as e:
        transition_status(db, iid, "RESOLVED", actor="a", reason="done")
    assert e.value.code == "INVALID_TRANSITION"
    assert get_incident(db, iid)["status"] == "INVESTIGATING" and get_incident(db, iid)["resolved_at"] is None


def test_verified_evidence_from_before_a_backward_move_does_not_resolve_after_returning(db):
    iid = mk(db); go(db, iid, *PATH["RECOVERY_VERIFY"])
    evidence(db, iid, True)                                                   # recovery looked verified...
    transition_status(db, iid, "MITIGATING", actor="a", reason="new errors seen; verification withdrawn")
    go(db, iid, "RECOVERY_VERIFY")                                            # re-enter verification
    with pytest.raises(InvalidTransition) as e:
        transition_status(db, iid, "RESOLVED", actor="a")                    # the OLD verification must not count
    assert e.value.code == "GUARD_FAILED"
    evidence(db, iid, True)
    assert transition_status(db, iid, "RESOLVED", actor="a")[0]["status"] == "RESOLVED"


def test_failed_verification_goes_back_and_needs_fresh_objective_evidence(db):
    iid = mk(db); go(db, iid, *PATH["RECOVERY_VERIFY"])
    evidence(db, iid, False, passed=False)
    with pytest.raises(InvalidTransition):
        transition_status(db, iid, "RESOLVED", actor="a")
    transition_status(db, iid, "INVESTIGATING", actor="a", reason="verification failed: dependency check red")
    go(db, iid, "MITIGATING", "RECOVERY_VERIFY")
    with pytest.raises(InvalidTransition) as e:
        transition_status(db, iid, "RESOLVED", actor="a")
    assert e.value.code == "GUARD_FAILED"                                     # the red evidence is still the latest: not resolvable
    evidence(db, iid, True)
    assert transition_status(db, iid, "RESOLVED", actor="a")[0]["resolved_at"] is not None


def test_a_reason_alone_never_substitutes_for_recovery_evidence(db):
    iid = mk(db); go(db, iid, *PATH["RECOVERY_VERIFY"])
    with pytest.raises(InvalidTransition) as e:
        transition_status(db, iid, "RESOLVED", actor="a", reason="I checked by hand, trust me")
    assert e.value.code == "GUARD_FAILED"


# ===================================================================== 7. regression lifecycle
def test_regression_reopen_lifecycle_is_explicit_auditable_and_never_rewrites_history(db):
    iid = mk(db); go(db, iid, *PATH["RECOVERY_VERIFY"]); evidence(db, iid, True)
    transition_status(db, iid, "RESOLVED", actor="alice")
    resolved = get_incident(db, iid)
    history = [dict(e) for e in get_timeline(db, iid)]
    with pytest.raises(InvalidTransition) as e:                                                    # no regression evidence yet
        transition_status(db, iid, "REOPENED", actor="alice", reason="I think it is back")
    assert e.value.code == "GUARD_FAILED"
    evidence(db, iid, False, passed=False)                                                         # objective regression
    with pytest.raises(InvalidTransition) as e:                                                    # evidence is not enough: must be explained
        transition_status(db, iid, "REOPENED", actor="alice")
    assert e.value.code == "REASON_REQUIRED"
    inc, _ = transition_status(db, iid, "REOPENED", actor="alice", reason="dependency check failing again after resolution")
    assert (inc["status"], inc["resolved_at"], inc["reopen_count"]) == ("REOPENED", None, 1)
    assert inc["last_resolved_at"] == resolved["resolved_at"]                                     # the old resolution time is preserved, not erased
    after = [dict(e) for e in get_timeline(db, iid)]
    assert after[:len(history)] == history                                                        # old timeline is byte-for-byte untouched
    assert [e["sequence"] for e in after] == list(range(1, len(after) + 1))
    reopen = audits(db, iid)[-1]
    assert reopen["details"]["direction"] == "reopen" and reopen["details"]["reason"].startswith("dependency check failing")
    assert [e["payload"]["to_status"] for e in status_events(db, iid)][-2:] == ["RESOLVED", "REOPENED"]


def test_reopened_incident_goes_through_investigation_and_needs_fresh_evidence_each_cycle(db):
    iid = mk(db); go(db, iid, *PATH["RECOVERY_VERIFY"]); evidence(db, iid, True); go(db, iid, "RESOLVED")
    evidence(db, iid, False, passed=False); transition_status(db, iid, "REOPENED", actor="a", reason="regression 1")
    for bad in ("RESOLVED", "MITIGATING", "RECOVERY_VERIFY"):
        with pytest.raises(InvalidTransition):
            transition_status(db, iid, bad, actor="a")
    go(db, iid, "INVESTIGATING", "MITIGATING", "RECOVERY_VERIFY")
    with pytest.raises(InvalidTransition):                                                          # regression-red evidence is the latest
        transition_status(db, iid, "RESOLVED", actor="a")
    evidence(db, iid, True); go(db, iid, "RESOLVED")
    with pytest.raises(InvalidTransition) as e:                                                    # first regression evidence must NOT reopen the second resolution
        transition_status(db, iid, "REOPENED", actor="a", reason="stale evidence")
    assert e.value.code == "GUARD_FAILED"
    evidence(db, iid, False, passed=False); transition_status(db, iid, "REOPENED", actor="a", reason="regression 2")
    assert get_incident(db, iid)["reopen_count"] == 2


def test_reopened_can_still_be_marked_false_positive_with_history_kept(db):
    iid = mk(db); go(db, iid, *PATH["RECOVERY_VERIFY"]); evidence(db, iid, True); go(db, iid, "RESOLVED")
    evidence(db, iid, False, passed=False); transition_status(db, iid, "REOPENED", actor="a", reason="r")
    assert transition_status(db, iid, "FALSE_POSITIVE", actor="a", reason="measurement glitch")[0]["status"] == "FALSE_POSITIVE"


# ===================================================================== 4. no bypasses
def test_raw_sql_cannot_make_an_illegal_status_change(db):
    iid = mk(db)
    with pytest.raises(psycopg.errors.CheckViolation, match="not an allowed transition"):
        db.execute("UPDATE incidents SET status='TRIAGED' WHERE id=%s", (iid,))                     # DETECTED -> TRIAGED skips a stage
    assert get_incident(db, iid)["status"] == "DETECTED"


def test_raw_sql_cannot_make_a_legal_edge_without_event_and_audit(db):
    iid = mk(db)
    with pytest.raises(psycopg.errors.CheckViolation, match="no INCIDENT_STATUS_CHANGED event"):
        db.execute("UPDATE incidents SET status='ACKNOWLEDGED', version=version+1 WHERE id=%s", (iid,))
    assert get_incident(db, iid)["status"] == "DETECTED"


def test_raw_sql_backward_move_without_a_reason_is_refused_even_with_event_and_audit(db):
    iid = mk(db); go(db, iid, *PATH["MITIGATING"])
    row = get_incident(db, iid); v = row["version"] + 1
    from ii_platform.incident import append_event
    from ii_platform.incident.service import audit
    with pytest.raises(psycopg.errors.CheckViolation, match="requires a non-empty reason"):
        with db.transaction():
            db.execute("UPDATE incidents SET status='INVESTIGATING', version=%s WHERE id=%s", (v, iid))
            append_event(db, iid, event_type="INCIDENT_STATUS_CHANGED", producer="x", correlation_id=iid, occurred_at="2026-10-03T08:00:00Z",
                         payload={"from_status": "MITIGATING", "to_status": "INVESTIGATING", "actor": "x", "reason": "  ", "version": v})
            audit(db, "x", "STATUS_CHANGE", "OK", incident_id=iid, details={"from": "MITIGATING", "to": "INVESTIGATING", "version": v})
    assert get_incident(db, iid)["status"] == "MITIGATING"


def test_raw_sql_status_change_with_event_but_no_audit_is_refused(db):
    iid = mk(db); v = get_incident(db, iid)["version"] + 1
    from ii_platform.incident import append_event
    with pytest.raises(psycopg.errors.CheckViolation, match="no audit record"):
        with db.transaction():
            db.execute("UPDATE incidents SET status='ACKNOWLEDGED', version=%s WHERE id=%s", (v, iid))
            append_event(db, iid, event_type="INCIDENT_STATUS_CHANGED", producer="x", correlation_id=iid, occurred_at="2026-10-03T08:00:00Z",
                         payload={"from_status": "DETECTED", "to_status": "ACKNOWLEDGED", "actor": "x", "reason": None, "version": v})
    assert get_incident(db, iid)["status"] == "DETECTED"


def test_status_transitions_table_mirrors_the_state_machine_config(db):
    rows = {(r["from_status"], r["to_status"]): (r["reason_required"], r["backward"]) for r in db.execute("SELECT * FROM status_transitions").fetchall()}
    want = {(a, b): (f"{a}->{b}" in M.reason_required, f"{a}->{b}" in M.backward) for a, ts in M.transitions.items() for b in ts}
    assert rows == want


def test_ingesting_a_status_changed_event_cannot_change_the_status(db):
    iid = mk(db); go(db, iid, *PATH["MITIGATING"])
    env = {"event_id": U(), "event_type": "INCIDENT_STATUS_CHANGED", "schema_version": 1, "occurred_at": "2026-10-03T08:00:00Z", "producer": "evil",
           "correlation_id": U(), "incident_id": iid, "payload": {"from_status": "MITIGATING", "to_status": "RESOLVED", "actor": "evil", "reason": "x", "version": 99}}
    ingest_event(db, env)
    assert get_incident(db, iid)["status"] == "MITIGATING"


def test_only_the_service_layer_writes_incident_status():
    """Static guard: nothing outside incident/service.py may UPDATE incidents.status."""
    pat = re.compile(r"UPDATE\s+incidents\s+SET[^\"']*\bstatus\s*=", re.I)
    hits = [str(p.relative_to(ROOT)) for p in (ROOT / "services").rglob("*.py") if pat.search(p.read_text())]
    assert hits == ["services/incident-platform/ii_platform/incident/service.py"]


# ===================================================================== API
@pytest.fixture
def api(db, pg_url):
    with make_client(pg_url) as c:
        yield c


def test_api_backward_move_needs_reason_and_persists_it(api, db):
    iid = api_new_incident(api)["incident_id"]
    S = lambda s, reason=None, role="responder": call(api, "PATCH", f"/api/incidents/{iid}/status", role, {"status": s, **({"reason": reason} if reason is not None else {})})
    for s in PATH["MITIGATING"]: assert S(s).status_code == 200
    assert_error(S("INVESTIGATING"), 422, "REASON_REQUIRED")
    assert_error(S("INVESTIGATING", "   "), 422, "REASON_REQUIRED")
    assert_error(S("INVESTIGATING", "x", role="viewer"), 403, "FORBIDDEN")
    assert get_incident(db, iid)["status"] == "MITIGATING"
    r = S("INVESTIGATING", "restart failed")
    assert r.status_code == 200 and r.json()["incident"]["status"] == "INVESTIGATING"
    tl = call(api, "GET", f"/api/incidents/{iid}/timeline", "viewer").json()
    ev = [e for e in (tl["events"] if isinstance(tl, dict) else tl) if e["event_type"] == "INCIDENT_STATUS_CHANGED"][-1]
    assert ev["payload"]["reason"] == "restart failed"
    assert audits(db, iid)[-1]["details"]["reason"] == "restart failed"


def test_api_cannot_resolve_after_a_failed_mitigation(api, db):
    iid = api_new_incident(api)["incident_id"]
    S = lambda s, reason="r": call(api, "PATCH", f"/api/incidents/{iid}/status", "responder", {"status": s, "reason": reason})
    for s in PATH["MITIGATING"]: S(s)
    assert S("INVESTIGATING", "mitigation failed").status_code == 200
    assert_error(S("RESOLVED"), 409, "INVALID_TRANSITION")


def test_api_has_no_other_route_that_can_set_incident_status(api):
    spec = api.app.openapi(); paths, schemas = spec["paths"], spec["components"]["schemas"]

    def body_props(op):
        ref = op.get("requestBody", {}).get("content", {}).get("application/json", {}).get("schema", {}).get("$ref")
        return set(schemas[ref.rsplit("/", 1)[1]].get("properties", {})) if ref else set()
    writers = [(m.upper(), p) for p, ops in paths.items() for m, op in ops.items()
               if m in ("put", "patch", "post", "delete") and "status" in body_props(op) and "tasks" not in p]
    assert writers == [("PATCH", "/api/incidents/{incident_id}/status")]
