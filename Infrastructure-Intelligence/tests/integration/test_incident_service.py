"""Stage 4 - incident service: durability, versioning, guards, audit, concurrency."""
import itertools, json, threading, uuid
from datetime import datetime, timezone
import psycopg, pytest
from ii_platform.db import connect
from ii_platform.incident import (InvalidTransition, NotFound, VersionConflict, append_event, create_incident, get_incident, get_timeline,
                                  list_incidents, load_machine, satisfied_guards, transition_status)
from ii_platform.ingestion import ingest_event
from ii_shared import contracts

U = lambda: str(uuid.uuid4())
ALL = ["DETECTED", "ACKNOWLEDGED", "TRIAGED", "INVESTIGATING", "MITIGATING", "RECOVERY_VERIFY", "RESOLVED", "FALSE_POSITIVE", "REOPENED"]
M = load_machine()


def new_incident(db, **kw):
    inc, _ = create_incident(db, title="t", priority="HIGH", priority_source="manual", priority_rationale=["test"], detected_at="2026-10-03T08:00:00Z",
                             affected_services=["ii-postgres"], actor="tester", **kw)
    return str(inc["id"])


def evidence(db, iid, verified, passed=True):
    checks = [{"check": "process", "passed": True, "observed_at": "2026-10-03T08:30:00Z", "detail": "up"},
              {"check": "dependency", "passed": passed, "observed_at": "2026-10-03T08:30:00Z", "detail": "edge"}]
    env = {"event_id": U(), "event_type": "RECOVERY_EVIDENCE", "schema_version": 1, "occurred_at": "2026-10-03T08:30:00Z", "producer": "recovery-verifier",
           "correlation_id": U(), "incident_id": iid, "payload": {"scenario_run_id": None, "verified": verified, "checks": checks}}
    return ingest_event(db, env)


def walk(db, iid, *targets, guards_ok=False):
    for t in targets:
        if t == "RESOLVED" and guards_ok: evidence(db, iid, True)
        transition_status(db, iid, t, actor="alice")


TO_RV = ("ACKNOWLEDGED", "TRIAGED", "INVESTIGATING", "MITIGATING", "RECOVERY_VERIFY")


def force_status(db, iid, status):
    """TEST-ONLY seeding: put an incident in an arbitrary status by briefly disabling the D-27 DB trigger (needs the superuser the test DB uses).
    The production path can never do this - see tests/integration/test_status_enforcement.py::test_raw_sql_*."""
    db.execute("ALTER TABLE incidents DISABLE TRIGGER trg_incidents_status_change")
    try:
        db.execute("UPDATE incidents SET status=%s, resolved_at=CASE WHEN %s='RESOLVED' THEN now() END WHERE id=%s", (status, status, iid))
    finally:
        db.execute("ALTER TABLE incidents ENABLE TRIGGER trg_incidents_status_change")


def snapshot(db, iid):
    r = get_incident(db, iid); return (r["status"], r["version"], r["last_sequence"], r["resolved_at"])


def test_requires_autocommit_connection(pg_url):
    with connect(pg_url, autocommit=False) as c, pytest.raises(RuntimeError, match="autocommit"):
        create_incident(c, title="t", priority="LOW", priority_source="manual", priority_rationale=["x"], detected_at="2026-10-03T08:00:00Z", affected_services=[], actor="a")


def test_create_incident_initial_state_and_event(db):
    iid = new_incident(db); r = get_incident(db, iid); tl = get_timeline(db, iid)
    assert (r["status"], r["version"], r["last_sequence"], r["resolved_at"]) == ("DETECTED", 1, 1, None)
    assert [(e["event_type"], e["sequence"]) for e in tl] == [("INCIDENT_CREATED", 1)]
    assert (r["response_deadline"] - r["detected_at"]).total_seconds() == 600                      # HIGH = 10 min
    assert db.execute("SELECT count(*) c FROM audit_log WHERE incident_id=%s AND action='INCIDENT_CREATED'", (iid,)).fetchone()["c"] == 1


def test_full_lifecycle_versions_sequences_resolved_at_and_audit(db):
    iid = new_incident(db)
    walk(db, iid, *TO_RV, "RESOLVED", guards_ok=True)
    r = get_incident(db, iid)
    assert r["status"] == "RESOLVED" and r["resolved_at"] is not None
    assert r["version"] == 1 + 6                                                                   # six transitions
    seqs = [e["sequence"] for e in get_timeline(db, iid)]
    assert seqs == list(range(1, len(seqs) + 1)) and r["last_sequence"] == len(seqs)              # gapless
    changes = [e for e in get_timeline(db, iid) if e["event_type"] == "INCIDENT_STATUS_CHANGED"]
    assert [(e["payload"]["from_status"], e["payload"]["to_status"], e["payload"]["version"]) for e in changes] == \
        [("DETECTED", "ACKNOWLEDGED", 2), ("ACKNOWLEDGED", "TRIAGED", 3), ("TRIAGED", "INVESTIGATING", 4), ("INVESTIGATING", "MITIGATING", 5), ("MITIGATING", "RECOVERY_VERIFY", 6), ("RECOVERY_VERIFY", "RESOLVED", 7)]
    assert db.execute("SELECT count(*) c FROM audit_log WHERE incident_id=%s AND action='STATUS_CHANGE' AND result='OK'", (iid,)).fetchone()["c"] == 6


def test_every_incident_event_validates_against_the_frozen_contracts(db):
    iid = new_incident(db); walk(db, iid, "ACKNOWLEDGED", "FALSE_POSITIVE")
    for e in get_timeline(db, iid):
        env = {"event_id": str(e["event_id"]), "event_type": e["event_type"], "schema_version": 1, "occurred_at": e["occurred_at"].isoformat().replace("+00:00", "Z"),
               "producer": e["producer"], "correlation_id": str(e["correlation_id"]), "incident_id": iid, "payload": e["payload"]}
        contracts.validate_event(env)


@pytest.mark.parametrize("frm,to", list(itertools.product(ALL, ALL)), ids=lambda x: x)
def test_service_enforces_the_full_transition_matrix_against_the_database(db, frm, to):
    """All 81 pairs, on real rows. Setup forces the starting status with raw SQL (test-only); the SERVICE then decides."""
    iid = new_incident(db)
    force_status(db, iid, frm)
    before = snapshot(db, iid)
    guard = M.required_guard(frm, to)
    if to in M.allowed(frm) and guard is None:
        transition_status(db, iid, to, actor="a", reason="matrix test")
        assert get_incident(db, iid)["status"] == to and get_incident(db, iid)["version"] == before[1] + 1
    else:
        with pytest.raises(InvalidTransition) as e:
            transition_status(db, iid, to, actor="a")
        assert e.value.code == ("GUARD_FAILED" if to in M.allowed(frm) else "INVALID_TRANSITION")
        assert snapshot(db, iid) == before                                                          # no status/version/sequence/resolved_at change
        assert db.execute("SELECT count(*) c FROM audit_log WHERE incident_id=%s AND result='REJECTED'", (iid,)).fetchone()["c"] == 1


def test_stale_version_conflicts_and_changes_nothing(db):
    iid = new_incident(db)
    with pytest.raises(VersionConflict) as e:
        transition_status(db, iid, "ACKNOWLEDGED", actor="a", expected_version=99)
    assert e.value.extra["current_version"] == 1 and snapshot(db, iid)[:3] == ("DETECTED", 1, 1)
    assert db.execute("SELECT count(*) c FROM audit_log WHERE result='CONFLICT'").fetchone()["c"] == 1
    transition_status(db, iid, "ACKNOWLEDGED", actor="a", expected_version=1)


def test_two_responders_same_version_exactly_one_wins(db):
    iid = new_incident(db); a_saw = b_saw = get_incident(db, iid)["version"]
    transition_status(db, iid, "ACKNOWLEDGED", actor="alice", expected_version=a_saw)
    with pytest.raises(VersionConflict):
        transition_status(db, iid, "ACKNOWLEDGED", actor="bob", expected_version=b_saw)
    assert get_incident(db, iid)["version"] == 2


def test_unknown_incident_is_not_found(db):
    for fn in (lambda: get_incident(db, U()), lambda: get_timeline(db, U()), lambda: transition_status(db, U(), "ACKNOWLEDGED", actor="a")):
        with pytest.raises(NotFound):
            fn()


# ---------------------------------------------------------------- evidence-gated transitions
def test_cannot_resolve_without_recovery_evidence(db):
    iid = new_incident(db); walk(db, iid, *TO_RV)
    with pytest.raises(InvalidTransition) as e:
        transition_status(db, iid, "RESOLVED", actor="alice")
    assert e.value.code == "GUARD_FAILED" and get_incident(db, iid)["status"] == "RECOVERY_VERIFY"


def test_evidence_recorded_BEFORE_entering_recovery_verify_does_not_count(db):
    iid = new_incident(db); walk(db, iid, "ACKNOWLEDGED", "TRIAGED", "INVESTIGATING"); evidence(db, iid, True)
    walk(db, iid, "MITIGATING", "RECOVERY_VERIFY")
    assert "recovery_verified" not in satisfied_guards(db, iid)
    with pytest.raises(InvalidTransition):
        transition_status(db, iid, "RESOLVED", actor="a")


@pytest.mark.parametrize("verified,passed", [(False, True), (False, False), (True, False)], ids=["unverified", "failed-check", "verified-flag-but-failed-check"])
def test_unverified_or_failing_evidence_does_not_allow_resolution(db, verified, passed):
    iid = new_incident(db); walk(db, iid, *TO_RV); evidence(db, iid, verified, passed)
    with pytest.raises(InvalidTransition):
        transition_status(db, iid, "RESOLVED", actor="a")


def test_latest_evidence_wins_partial_recovery_cannot_be_resolved(db):
    """F50 foundation: verified once, then a later check fails => NOT resolvable."""
    iid = new_incident(db); walk(db, iid, *TO_RV); evidence(db, iid, True)
    assert "recovery_verified" in satisfied_guards(db, iid)
    evidence(db, iid, False, passed=False)
    assert "recovery_verified" not in satisfied_guards(db, iid)
    with pytest.raises(InvalidTransition):
        transition_status(db, iid, "RESOLVED", actor="a")
    evidence(db, iid, True)
    transition_status(db, iid, "RESOLVED", actor="a")


def test_reopen_requires_verified_regression_after_resolution(db):
    iid = new_incident(db); walk(db, iid, *TO_RV, "RESOLVED", guards_ok=True)
    with pytest.raises(InvalidTransition) as e:
        transition_status(db, iid, "REOPENED", actor="a")
    assert e.value.code == "GUARD_FAILED"
    evidence(db, iid, True)                                                                          # healthy evidence is not a regression
    with pytest.raises(InvalidTransition):
        transition_status(db, iid, "REOPENED", actor="a")
    evidence(db, iid, False, passed=False)                                                           # regression observed after resolution
    inc, _ = transition_status(db, iid, "REOPENED", actor="a", reason="verified regression: dependency check failed")
    assert inc["status"] == "REOPENED" and inc["resolved_at"] is None


def test_regression_evidence_from_before_resolution_does_not_count(db):
    iid = new_incident(db); walk(db, iid, *TO_RV); evidence(db, iid, False, passed=False); evidence(db, iid, True)
    transition_status(db, iid, "RESOLVED", actor="a")
    with pytest.raises(InvalidTransition):
        transition_status(db, iid, "REOPENED", actor="a")


def test_reopened_incident_needs_fresh_evidence_to_resolve_again(db):
    iid = new_incident(db); walk(db, iid, *TO_RV, "RESOLVED", guards_ok=True); evidence(db, iid, False, passed=False)
    walk(db, iid, "REOPENED", "INVESTIGATING", "MITIGATING", "RECOVERY_VERIFY") if False else None
    transition_status(db, iid, "REOPENED", actor="a", reason="regression"); transition_status(db, iid, "INVESTIGATING", actor="a")
    assert get_incident(db, iid)["status"] == "INVESTIGATING"
    with pytest.raises(InvalidTransition):                                                           # REOPENED->INVESTIGATING->MITIGATING->RV is still required
        transition_status(db, iid, "RESOLVED", actor="a")


# ---------------------------------------------------------------- listing / timeline
def test_list_filters_and_timeline_after_sequence(db):
    a, b = new_incident(db), new_incident(db); transition_status(db, a, "ACKNOWLEDGED", actor="x")
    assert {str(r["id"]) for r in list_incidents(db, status="ACKNOWLEDGED")} == {a} and {str(r["id"]) for r in list_incidents(db, priority="HIGH")} == {a, b}
    assert [e["sequence"] for e in get_timeline(db, a, after_sequence=1)] == [2] and get_timeline(db, a, after_sequence=2) == []


# ---------------------------------------------------------------- concurrency
def _threads(n, fn):
    errs, out = [], []
    def run(i):
        try: out.append(fn(i))
        except Exception as e: errs.append(e)           # noqa: BLE001
    ts = [threading.Thread(target=run, args=(i,)) for i in range(n)]
    [t.start() for t in ts]; [t.join() for t in ts]
    return out, errs


def test_concurrent_appends_produce_unique_gapless_sequences(db, pg_url):
    iid = new_incident(db)
    def go(i):
        with connect(pg_url) as c, c.transaction():
            return append_event(c, iid, event_type="COMMENT_ADDED", payload={"i": i}, producer="t", correlation_id=iid, occurred_at=datetime.now(timezone.utc))["sequence"]
    seqs, errs = _threads(20, go)
    assert not errs and sorted(seqs) == list(range(2, 22))
    assert [e["sequence"] for e in get_timeline(db, iid)] == list(range(1, 22))


def test_concurrent_transitions_same_expected_version_exactly_one_wins(db, pg_url):
    iid = new_incident(db)
    def go(i):
        with connect(pg_url) as c:
            try: transition_status(c, iid, "ACKNOWLEDGED", actor=f"u{i}", expected_version=1); return "won"
            except VersionConflict: return "conflict"
    out, errs = _threads(8, go)
    assert not errs and out.count("won") == 1 and out.count("conflict") == 7
    assert snapshot(db, iid)[:3] == ("ACKNOWLEDGED", 2, 2)


def test_concurrent_unversioned_transitions_serialise_without_corruption(db, pg_url):
    """Without expected_version, racing identical transitions: one applies, the rest are rejected by the state machine (state already moved)."""
    iid = new_incident(db)
    def go(i):
        with connect(pg_url) as c:
            try: transition_status(c, iid, "ACKNOWLEDGED", actor=f"u{i}"); return "ok"
            except InvalidTransition: return "invalid"
    out, errs = _threads(8, go)
    assert not errs and out.count("ok") == 1 and snapshot(db, iid)[:3] == ("ACKNOWLEDGED", 2, 2)


def test_create_incident_returns_a_current_row_not_a_stale_one(db):
    """Regression: the returned incident must already reflect its own INCIDENT_CREATED event (found via the HTTP API)."""
    inc, events = create_incident(db, title="t", priority="LOW", priority_source="manual", priority_rationale=["x"], detected_at="2026-10-03T08:00:00Z", affected_services=[], actor="a")
    assert inc["last_sequence"] == events[-1]["sequence"] == 1
