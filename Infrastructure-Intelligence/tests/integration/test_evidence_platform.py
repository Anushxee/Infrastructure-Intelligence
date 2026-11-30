"""Stage 7 - EVIDENCE_ADDED ingestion: evidence rows are idempotent, immutable and attached to a real incident."""
import copy, json, uuid
from pathlib import Path
import pytest
from ii_intel.evidence import builders as B
from ii_platform.incident import get_timeline
from ii_platform.incident.service import NotFound
from ii_platform.ingestion import EventRejected, IdempotencyConflict, ingest_event

ROOT = Path(__file__).resolve().parents[2]
GOLDEN = json.loads((ROOT / "shared/contracts/examples/golden/anomaly_detected.golden.json").read_text())
T = "2026-10-03T08:12:00Z"
U = lambda: str(uuid.uuid4())


def incident(db):
    return ingest_event(db, copy.deepcopy(GOLDEN)).incident_id


def env(iid, ev, event_id=None):
    return {"event_id": event_id or U(), "event_type": "EVIDENCE_ADDED", "schema_version": 1, "occurred_at": T, "producer": "intelligence-engine",
            "correlation_id": GOLDEN["correlation_id"], "incident_id": iid, "payload": ev.to_dict()}


def rows(db, iid):
    return db.execute("SELECT * FROM evidence WHERE incident_id=%s ORDER BY id", (iid,)).fetchall()


def edge_ev(conns=4):
    return B.from_topology_edge({"edge_id": "ii-product-service->ii-postgres:5432", "source": "ii-product-service", "target": "ii-postgres",
                                 "remote_port": 5432, "status": "ACTIVE", "observed_connections": conns, "observed_at": T})


def test_evidence_is_stored_with_its_own_id_and_provenance(db):
    iid, ev = incident(db), edge_ev()
    out = ingest_event(db, env(iid, ev))
    assert out.status == "ATTACHED"
    (r,) = rows(db, iid)
    assert str(r["id"]) == ev.evidence_id and (r["evidence_type"], r["source_ref"], r["provenance"]) == ("topology_edge", ev.source_ref, "observed")
    assert r["payload"]["source"] == "ii-product-service" and r["payload"]["_summary"] == ev.summary
    assert any(t["event_type"] == "EVIDENCE_ADDED" for t in get_timeline(db, iid))


def test_simulated_provenance_is_preserved_not_upgraded(db):
    iid = incident(db)
    ingest_event(db, env(iid, B.from_scenario_ground_truth("run-1", "ii-postgres", "stop", T)))
    (r,) = rows(db, iid)
    assert r["provenance"] == "simulated" and r["payload"]["use"] == "evaluation_context"


def test_redelivery_same_event_and_same_evidence_new_event_are_noops(db):
    iid, ev = incident(db), edge_ev()
    e1 = env(iid, ev)
    ingest_event(db, e1)
    assert ingest_event(db, e1).status == "DUPLICATE"
    assert ingest_event(db, env(iid, ev)).status == "ATTACHED"          # new event_id, identical evidence
    assert len(rows(db, iid)) == 1
    assert sum(1 for t in get_timeline(db, iid) if t["event_type"] == "EVIDENCE_ADDED") == 1


def test_same_evidence_id_with_different_content_is_a_conflict_and_changes_nothing(db):
    iid, ev = incident(db), edge_ev(4)
    ingest_event(db, env(iid, ev))
    forged = env(iid, ev); forged["payload"]["payload"]["observed_connections"] = 99
    with pytest.raises(IdempotencyConflict):
        ingest_event(db, forged)
    (r,) = rows(db, iid)
    assert r["payload"]["observed_connections"] == 4


def test_evidence_for_unknown_incident_is_rejected_and_nothing_stored(db):
    with pytest.raises(NotFound):
        ingest_event(db, env(U(), edge_ev()))
    assert db.execute("SELECT count(*) c FROM evidence").fetchone()["c"] == 0


def test_evidence_without_incident_is_stored_as_event_only(db):
    e = env(None, edge_ev())              # envelope requires the key; null = "no incident yet"
    out = ingest_event(db, e)
    assert out.status == "STORED" and out.incident_id is None
    assert db.execute("SELECT count(*) c FROM evidence").fetchone()["c"] == 0


def test_contract_violation_rejected(db):
    iid = incident(db)
    bad = env(iid, edge_ev()); del bad["payload"]["provenance"]
    with pytest.raises(EventRejected):
        ingest_event(db, bad)
    assert rows(db, iid) == []
