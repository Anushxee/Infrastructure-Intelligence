"""Stage 4 - event ingestion and INTEGRATION GATE A:
   'Member 1's golden ANOMALY_DETECTED JSON creates exactly one intended incident.'"""
import copy, json, threading, uuid
from datetime import datetime, timezone
from pathlib import Path
import pytest
from ii_intel.anomaly.golden import build_golden_event
from ii_platform.db import connect
from ii_platform.incident import get_incident, get_timeline, transition_status
from ii_platform.ingestion import EventRejected, IdempotencyConflict, ingest_event
from ii_shared import contracts

ROOT = Path(__file__).resolve().parents[2]
GOLDEN_PATH = ROOT / "shared/contracts/examples/golden/anomaly_detected.golden.json"
U = lambda: str(uuid.uuid4())
count = lambda db, t, where="true": db.execute(f"SELECT count(*) c FROM {t} WHERE {where}").fetchone()["c"]


def golden():
    return json.loads(GOLDEN_PATH.read_text())


def variant(ev, *, severity=None, correlation_id=None, service=None, anomaly_id=None, event_id=None):
    e = copy.deepcopy(ev)
    e["event_id"] = event_id or U(); e["payload"]["anomaly_id"] = anomaly_id or U()
    if severity: e["payload"]["severity"] = severity
    if correlation_id: e["correlation_id"] = correlation_id
    if service: e["payload"]["service_id"] = service
    return e


# =================================================================== GATE A
def test_GATE_A_golden_anomaly_creates_exactly_one_intended_incident(db):
    ev = golden()
    assert ev == build_golden_event()                                      # the committed golden file IS what the real pipeline emits
    out = ingest_event(db, ev)
    assert out.status == "CREATED" and out.incident_id
    # --- exactly one incident, and it is the intended one
    assert count(db, "incidents") == 1
    inc = get_incident(db, out.incident_id)
    p = ev["payload"]
    assert inc["status"] == "DETECTED" and inc["version"] == 1
    assert inc["title"] == "request_latency_ms anomaly on ii-product-service"             # generated from the event's own fields
    assert inc["affected_services"] == ["ii-product-service"]
    assert inc["primary_suspect"] is None and inc["confidence"] is None                    # anomaly != root cause: nothing guessed
    assert inc["correlation_key"] == ev["correlation_id"]
    # --- provisional, EXPLAINED, flagged priority + deadline = detection + response target
    assert (inc["priority"], inc["priority_source"]) == ("HIGH", "provisional_anomaly_severity")
    assert "provisional" in inc["priority_rationale"][0] and p["severity"] in inc["priority_rationale"][0]
    assert inc["response_target_minutes"] == 10 and (inc["response_deadline"] - inc["detected_at"]).total_seconds() == 600
    assert inc["detected_at"].isoformat().replace("+00:00", "Z") == ev["occurred_at"]
    # --- anomaly persisted faithfully
    row = db.execute("SELECT * FROM anomalies").fetchone()
    assert str(row["id"]) == p["anomaly_id"] and str(row["incident_id"]) == out.incident_id and row["observed_value"] == p["observed_value"]
    assert row["payload"] == p and row["severity"] == p["severity"] and row["deviation"] == p["deviation"]
    # --- durable timeline: created (seq 1) then the ORIGINAL anomaly event (seq 2, same event_id)
    tl = get_timeline(db, out.incident_id)
    assert [(e["event_type"], e["sequence"]) for e in tl] == [("INCIDENT_CREATED", 1), ("ANOMALY_DETECTED", 2)]
    assert str(tl[1]["event_id"]) == ev["event_id"] and tl[1]["payload"] == p and tl[1]["producer"] == "intelligence-engine"
    assert tl[0]["payload"]["source_event_id"] == ev["event_id"]
    # --- raw event persisted, processed, linked
    raw = db.execute("SELECT * FROM raw_events").fetchone()
    assert (raw["status"], str(raw["incident_id"]), raw["envelope"]) == ("PROCESSED", out.incident_id, ev)
    # --- audit
    assert count(db, "audit_log", "action='INGEST_EVENT' AND result='OK'") == 1 and count(db, "audit_log", "action='INCIDENT_CREATED'") == 1
    # --- committed events handed back for post-commit broadcast match the database exactly
    assert [(e["sequence"], str(e["event_id"])) for e in out.committed_events] == [(e["sequence"], str(e["event_id"])) for e in tl]
    # --- the incident's own events are valid contract events
    for e in tl:
        contracts.validate_event({"event_id": str(e["event_id"]), "event_type": e["event_type"], "schema_version": 1, "occurred_at": e["occurred_at"].isoformat().replace("+00:00", "Z"),
                                  "producer": e["producer"], "correlation_id": str(e["correlation_id"]), "incident_id": out.incident_id, "payload": e["payload"]})


def test_GATE_A_redelivery_of_the_same_event_creates_nothing_new(db):
    ev = golden(); first = ingest_event(db, ev)
    for _ in range(3):
        again = ingest_event(db, ev)
        assert again.status == "DUPLICATE" and again.incident_id == first.incident_id and again.committed_events == []
    assert (count(db, "incidents"), count(db, "anomalies"), count(db, "incident_events"), count(db, "raw_events")) == (1, 1, 2, 1)
    assert count(db, "audit_log", "result='DUPLICATE'") == 3


def test_same_anomaly_resent_under_a_new_event_id_is_still_one_incident(db):
    ev = golden(); first = ingest_event(db, ev)
    resend = variant(ev, anomaly_id=ev["payload"]["anomaly_id"])
    out = ingest_event(db, resend)
    assert out.status == "DUPLICATE_ANOMALY" and out.incident_id == first.incident_id
    assert (count(db, "incidents"), count(db, "anomalies"), count(db, "incident_events")) == (1, 1, 2)


def test_same_event_id_with_different_content_is_an_idempotency_conflict(db):
    ev = golden(); ingest_event(db, ev)
    tampered = copy.deepcopy(ev); tampered["payload"]["observed_value"] = 1.0
    with pytest.raises(IdempotencyConflict):
        ingest_event(db, tampered)
    assert count(db, "incidents") == 1 and count(db, "audit_log", "result='CONFLICT'") == 1
    assert db.execute("SELECT envelope FROM raw_events").fetchone()["envelope"] == ev                  # original untouched


# =================================================================== rejection
def test_contract_violation_is_rejected_persisted_and_creates_nothing(db):
    ev = golden(); del ev["payload"]["reason"]
    with pytest.raises(EventRejected) as e:
        ingest_event(db, ev)
    assert e.value.extra["code"] == "CONTRACT_VIOLATION" and "reason" in e.value.message
    assert (count(db, "incidents"), count(db, "anomalies"), count(db, "incident_events")) == (0, 0, 0)
    raw = db.execute("SELECT status, error FROM raw_events").fetchone()
    assert raw["status"] == "REJECTED" and "CONTRACT_VIOLATION" in raw["error"] and count(db, "audit_log", "result='REJECTED'") == 1


def test_garbage_without_usable_ids_is_rejected_audited_but_not_stored_as_raw(db):
    for junk in ({}, {"event_type": "ANOMALY_DETECTED"}, {"event_id": "nope", "correlation_id": "nope"}):
        with pytest.raises(EventRejected):
            ingest_event(db, junk)
    assert count(db, "raw_events") == 0 and count(db, "audit_log", "result='REJECTED'") == 3


def test_unsupported_schema_version_is_rejected(db):
    ev = golden(); ev["schema_version"] = 2; ev["event_id"] = U()
    with pytest.raises(EventRejected) as e:
        ingest_event(db, ev)
    assert e.value.extra["code"] == "UNSUPPORTED_SCHEMA_VERSION" and count(db, "incidents") == 0


def test_unknown_event_type_is_rejected(db):
    ev = golden(); ev["event_type"] = "NOT_AN_EVENT"
    with pytest.raises(EventRejected):
        ingest_event(db, ev)


def test_rejected_event_can_be_corrected_and_resubmitted_with_a_new_id(db):
    bad = golden(); bad["event_id"] = U(); del bad["payload"]["reason"]
    with pytest.raises(EventRejected): ingest_event(db, bad)
    good = golden(); good["event_id"] = U()
    assert ingest_event(db, good).status == "CREATED" and count(db, "incidents") == 1


# =================================================================== correlation / attach
def test_anomalies_sharing_a_correlation_id_attach_to_one_incident(db):
    ev = golden(); corr = ev["correlation_id"]
    a = ingest_event(db, ev)
    b = ingest_event(db, variant(ev, correlation_id=corr, service="ii-postgres", severity="low"))
    assert (a.status, b.status, b.incident_id) == ("CREATED", "ATTACHED", a.incident_id)
    inc = get_incident(db, a.incident_id)
    assert inc["affected_services"] == ["ii-postgres", "ii-product-service"] and inc["priority"] == "HIGH"       # attaching a LOW anomaly never lowers priority
    assert (count(db, "incidents"), count(db, "anomalies")) == (1, 2)
    assert [e["sequence"] for e in get_timeline(db, a.incident_id)] == [1, 2, 3]


def test_attach_bumps_version_only_when_new_service_is_added(db):
    ev = golden(); a = ingest_event(db, ev); v1 = get_incident(db, a.incident_id)["version"]
    ingest_event(db, variant(ev, correlation_id=ev["correlation_id"]))                                         # same service again
    assert get_incident(db, a.incident_id)["version"] == v1
    ingest_event(db, variant(ev, correlation_id=ev["correlation_id"], service="ii-postgres"))
    assert get_incident(db, a.incident_id)["version"] == v1 + 1


def test_unrelated_anomalies_stay_separate_incidents(db):
    ev = golden()
    a, b = ingest_event(db, ev), ingest_event(db, variant(ev, correlation_id=U(), service="ii-frontend"))
    assert a.incident_id != b.incident_id and count(db, "incidents") == 2


def test_closed_incident_does_not_capture_new_anomalies(db):
    ev = golden(); a = ingest_event(db, ev); transition_status(db, a.incident_id, "FALSE_POSITIVE", actor="alice")
    b = ingest_event(db, variant(ev, correlation_id=ev["correlation_id"]))
    assert b.status == "CREATED" and b.incident_id != a.incident_id and count(db, "incidents") == 2


@pytest.mark.parametrize("sev,prio,mins", [("critical", "HIGH", 10), ("high", "HIGH", 10), ("medium", "MEDIUM", 30), ("low", "LOW", 120)])
def test_provisional_priority_and_response_deadline_follow_severity(db, sev, prio, mins):
    out = ingest_event(db, variant(golden(), severity=sev)); inc = get_incident(db, out.incident_id)
    assert (inc["priority"], inc["response_target_minutes"]) == (prio, mins) and (inc["response_deadline"] - inc["detected_at"]).total_seconds() == mins * 60


# =================================================================== other event types
def test_other_events_for_a_known_incident_join_the_durable_timeline(db):
    out = ingest_event(db, golden()); ex = json.loads((ROOT / "shared/contracts/examples/event_correlation_result.valid.json").read_text())
    ex.update(event_id=U(), incident_id=out.incident_id)
    r = ingest_event(db, ex)
    assert r.status == "ATTACHED" and [e["event_type"] for e in get_timeline(db, out.incident_id)][-1] == "CORRELATION_RESULT"
    assert ingest_event(db, ex).status == "DUPLICATE"


def test_other_events_without_an_incident_are_stored_not_dropped(db):
    ex = json.loads((ROOT / "shared/contracts/examples/event_rca_result.valid.json").read_text()); ex["event_id"] = U()
    r = ingest_event(db, ex)
    assert r.status == "STORED" and count(db, "raw_events", "status='PROCESSED'") == 1 and count(db, "incidents") == 0


def test_event_for_unknown_incident_fails_atomically(db):
    ex = json.loads((ROOT / "shared/contracts/examples/event_rca_result.valid.json").read_text()); ex.update(event_id=U(), incident_id=U())
    with pytest.raises(Exception) as e:
        ingest_event(db, ex)
    assert "not found" in str(e.value) and count(db, "raw_events") == 0


# =================================================================== atomicity
def test_failure_midway_leaves_no_partial_state_and_retry_succeeds(db, monkeypatch):
    from ii_platform.incident import service as svc
    real, ev = svc.append_event, golden()
    def boom(conn, iid, **kw):
        if kw["event_type"] == "ANOMALY_DETECTED": raise RuntimeError("disk on fire")
        return real(conn, iid, **kw)
    monkeypatch.setattr(svc, "append_event", boom)
    with pytest.raises(RuntimeError):
        ingest_event(db, ev)
    assert (count(db, "incidents"), count(db, "anomalies"), count(db, "incident_events"), count(db, "raw_events")) == (0, 0, 0, 0)     # all-or-nothing
    monkeypatch.setattr(svc, "append_event", real)
    assert ingest_event(db, ev).status == "CREATED" and count(db, "incidents") == 1


# =================================================================== concurrency
def _race(pg_url, events):
    out, errs = [], []
    def run(e):
        try:
            with connect(pg_url) as c: out.append(ingest_event(c, e))
        except Exception as ex: errs.append(ex)                # noqa: BLE001
    ts = [threading.Thread(target=run, args=(e,)) for e in events]
    [t.start() for t in ts]; [t.join() for t in ts]
    return out, errs


def test_same_event_delivered_concurrently_creates_exactly_one_incident(db, pg_url):
    out, errs = _race(pg_url, [golden()] * 8)
    assert not errs and sorted(o.status for o in out) == ["CREATED"] + ["DUPLICATE"] * 7 and len({o.incident_id for o in out}) == 1
    assert (count(db, "incidents"), count(db, "anomalies"), count(db, "incident_events")) == (1, 1, 2)


def test_distinct_anomalies_with_one_correlation_id_race_into_one_incident(db, pg_url):
    ev, corr = golden(), golden()["correlation_id"]
    out, errs = _race(pg_url, [variant(ev, correlation_id=corr) for _ in range(6)])
    assert not errs and sorted(o.status for o in out) == ["ATTACHED"] * 5 + ["CREATED"]
    assert (count(db, "incidents"), count(db, "anomalies")) == (1, 6)
    seqs = [e["sequence"] for e in get_timeline(db, out[0].incident_id)]
    assert seqs == list(range(1, 8))                                                                    # created + 6 anomalies, gapless


def test_rejection_does_not_poison_the_event_id__corrected_resubmission_succeeds(db):
    """Event ids are deterministic (D-23): a producer that once sent an invalid event must be able to fix it under the SAME id."""
    good = golden(); bad = copy.deepcopy(good); del bad["payload"]["reason"]
    with pytest.raises(EventRejected): ingest_event(db, bad)
    assert db.execute("SELECT status FROM raw_events WHERE event_id=%s", (good["event_id"],)).fetchone()["status"] == "REJECTED"
    out = ingest_event(db, good)
    assert out.status == "CREATED" and count(db, "incidents") == 1
    row = db.execute("SELECT status, error, envelope FROM raw_events WHERE event_id=%s", (good["event_id"],)).fetchone()
    assert (row["status"], row["error"], row["envelope"]) == ("PROCESSED", None, good)          # rejected record replaced, not duplicated
    assert count(db, "raw_events") == 1


def test_a_processed_event_id_can_never_be_overwritten_by_a_later_invalid_or_different_event(db):
    good = golden(); ingest_event(db, good)
    bad = copy.deepcopy(good); del bad["payload"]["reason"]
    with pytest.raises(EventRejected): ingest_event(db, bad)
    assert db.execute("SELECT status, envelope FROM raw_events WHERE event_id=%s", (good["event_id"],)).fetchone() == {"status": "PROCESSED", "envelope": good}
    with pytest.raises(IdempotencyConflict):
        t = copy.deepcopy(good); t["payload"]["observed_value"] = 1.0; ingest_event(db, t)
