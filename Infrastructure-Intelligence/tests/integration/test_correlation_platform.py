"""Stage 6 - GATE B: the correlated dependency evidence reaches the incident (API level), end to end from raw telemetry."""
import json, copy
from datetime import datetime, timedelta, timezone
from pathlib import Path
import pytest
from api_helpers import K, U, assert_error, call, make_client
from ii_intel.anomaly import AnomalyEngine
from ii_intel.correlation import Correlator, build_correlation_event, correlate_and_emit
from ii_intel.telemetry import ServiceResolver, TelemetryStore
from ii_intel.topology import TopologyGraph, normalize_snapshot

ROOT = Path(__file__).resolve().parents[2]
T0 = datetime(2026, 10, 3, 8, 0, 0, tzinfo=timezone.utc)
ts = lambda i: (T0 + timedelta(seconds=15 * i)).isoformat().replace("+00:00", "Z")
PROD, ORD, PG, FE = "ii-product-service", "ii-order-service", "ii-postgres", "ii-frontend"


def real_graph():
    """The REAL recorded healthy Nimbus topology (order->postgres, product->postgres), re-timestamped so it is fresh for the test."""
    raw = json.loads((ROOT / "tests/fixtures/recorded_mvp/snapshots/topology_20260906_192430.json").read_text())
    raw["generated_at"] = "2026-10-03T08:00:00Z"
    g = TopologyGraph(900); g.update(normalize_snapshot(raw)); return g


def detect(series):
    """series: [(service, metric, [values], source)] -> Anomaly objects found by the REAL detector, in time order."""
    store = TelemetryStore(ServiceResolver({PROD, ORD, PG, FE}), clock=lambda: T0 + timedelta(days=2))
    for svc, metric, values, source in series:
        for i, v in enumerate(values):
            assert store.ingest_raw({"service_id": svc, "metric": metric, "value": v, "timestamp": ts(i), "labels": {"route": "*"}, "source": source}).status == "ACCEPTED"
    eng, found = AnomalyEngine(store), []
    for i in range(38, 46):
        for k in store.series_keys():
            r = eng.evaluate_series(k, ts(i))
            if r.anomaly: found.append(r.anomaly)
    return sorted(found, key=lambda a: (a.window_end, a.service_id))


alt = [110.0 if i % 2 == 0 else 130.0 for i in range(40)]
LAT = lambda: alt + [850.0] * 5
PROBE = lambda: [1] * 40 + [0] * 5


@pytest.fixture
def api(db, pg_url):
    with make_client(pg_url) as c:
        yield c


def post(api, ev):
    r = call(api, "POST", "/api/events", "service", ev)
    assert r.status_code in (200, 201), r.text
    return r.json()


def run_chain(api, anomalies, correlator=None):
    c = correlator or Correlator(real_graph())
    events = [e for a in anomalies for e in correlate_and_emit(c, a)]
    return events, [post(api, e) for e in events]


def evidence(api, iid):
    return call(api, "GET", f"/api/incidents/{iid}/evidence", "viewer").json()["items"]


# =============================================================== GATE B
def test_GATE_B_api_exposes_correlated_dependency_evidence_from_real_telemetry(api, db):
    anomalies = detect([(PROD, "request_latency_ms", LAT(), "application"), (ORD, "request_latency_ms", LAT(), "application")])
    assert [a.service_id for a in anomalies] == [ORD, PROD]                                  # the REAL detector found both
    events, out = run_chain(api, anomalies)
    assert [e["event_type"] for e in events] == ["ANOMALY_DETECTED", "CORRELATION_RESULT", "ANOMALY_DETECTED", "CORRELATION_RESULT"]
    assert [o["outcome"] for o in out] == ["CREATED", "ATTACHED", "ATTACHED", "ATTACHED"]    # ONE incident; both anomalies and both results join it
    iid = out[0]["incident_id"]; assert len({o["incident_id"] for o in out}) == 1
    assert db.execute("SELECT count(*) c FROM incidents").fetchone()["c"] == 1

    inc = call(api, "GET", f"/api/incidents/{iid}", "viewer").json()["incident"]
    assert inc["affected_services"] == sorted([ORD, PROD])                                   # symptoms only: the silent dependency is NOT claimed as affected
    ev = evidence(api, iid)
    assert {e["source_ref"] for e in ev} == {f"{ORD}->{PG}:5432", f"{PROD}->{PG}:5432"}      # dependency edges that really exist in the discovered topology
    assert all(e["evidence_type"] == "topology_edge" and e["provenance"] == "observed" and e["weight"] and e["weight"] > 0 for e in ev)
    assert all(e["payload"]["reason"].startswith("common_dependency") and e["payload"]["source"] in (ORD, PROD) and e["payload"]["target"] == PG for e in ev)

    tl = call(api, "GET", f"/api/incidents/{iid}/timeline", "viewer").json()
    assert [e["event_type"] for e in tl["events"]] == ["INCIDENT_CREATED", "ANOMALY_DETECTED", "CORRELATION_RESULT", "ANOMALY_DETECTED", "CORRELATION_RESULT"]
    assert [e["sequence"] for e in tl["events"]] == [1, 2, 3, 4, 5]
    last = tl["events"][-1]["payload"]
    assert (last["alert_count_raw"], last["alert_count_grouped"], last["related_services"]) == (2, 1, [PG]) and all(l["evidence_refs"] for l in last["links"])
    assert len(call(api, "GET", f"/api/incidents/{iid}/anomalies", "viewer").json()["items"]) == 2


def test_redelivering_the_whole_chain_changes_nothing(api, db):
    anomalies = detect([(PROD, "request_latency_ms", LAT(), "application"), (ORD, "request_latency_ms", LAT(), "application")])
    events, out = run_chain(api, anomalies); iid = out[0]["incident_id"]
    before = (db.execute("SELECT count(*) c FROM incident_events").fetchone()["c"], len(evidence(api, iid)), call(api, "GET", f"/api/incidents/{iid}", "viewer").json()["incident"]["version"])
    again = [post(api, e) for e in events]
    assert [o["outcome"] for o in again] == ["DUPLICATE"] * 4
    assert (db.execute("SELECT count(*) c FROM incident_events").fetchone()["c"], len(evidence(api, iid)), call(api, "GET", f"/api/incidents/{iid}", "viewer").json()["incident"]["version"]) == before


def test_unrelated_failure_becomes_a_separate_incident_with_its_own_evidence(api):
    anomalies = detect([(PROD, "request_latency_ms", LAT(), "application"), (FE, "probe_success", PROBE(), "probe")])
    events, out = run_chain(api, anomalies)
    ids = {o["incident_id"] for o in out}
    assert len(ids) == 2                                                                     # frontend has no topology relation to product-service
    for iid in ids:
        inc = call(api, "GET", f"/api/incidents/{iid}", "viewer").json()["incident"]
        assert len(inc["affected_services"]) == 1 and evidence(api, iid) == []


def test_alert_compression_many_raw_anomalies_become_one_incident(api):
    anomalies = detect([(PROD, "request_latency_ms", LAT(), "application"), (PROD, "error_rate", [0.0] * 40 + [0.5] * 5, "application"),
                        (ORD, "request_latency_ms", LAT(), "application"), (ORD, "http_5xx_rate", [0.0] * 40 + [0.6] * 5, "application")])
    assert len(anomalies) == 4
    events, out = run_chain(api, anomalies)
    iid = out[0]["incident_id"]
    assert len({o["incident_id"] for o in out}) == 1
    final = [e for e in events if e["event_type"] == "CORRELATION_RESULT"][-1]["payload"]
    assert (final["alert_count_raw"], final["alert_count_grouped"]) == (4, 1)                # 4 raw alerts -> 1 incident
    assert call(api, "GET", "/api/incidents", "viewer").json()["total"] == 1 and len(evidence(api, iid)) == 2


def test_simulated_telemetry_is_labelled_simulated_all_the_way_to_the_incident(api):
    anomalies = detect([(PROD, "request_latency_ms", LAT(), "simulation")])
    events, out = run_chain(api, anomalies); iid = out[0]["incident_id"]
    assert call(api, "GET", f"/api/incidents/{iid}/anomalies", "viewer").json()["items"][0]["payload"]["provenance"] == "simulated"


# =============================================================== platform edge cases
def test_correlation_result_before_any_anomaly_is_stored_not_lost_or_projected(api, db):
    a = detect([(PROD, "request_latency_ms", LAT(), "application")])[0]
    c = Correlator(real_graph()); ev = build_correlation_event(c.add_anomaly(a.to_payload()).result)
    out = post(api, ev)
    assert out["outcome"] == "STORED" and out["incident_id"] is None
    assert db.execute("SELECT status FROM raw_events WHERE event_id=%s", (ev["event_id"],)).fetchone()["status"] == "PROCESSED" and db.execute("SELECT count(*) c FROM evidence").fetchone()["c"] == 0


def test_correlation_result_does_not_attach_to_a_closed_incident(api):
    anomalies = detect([(PROD, "request_latency_ms", LAT(), "application"), (ORD, "request_latency_ms", LAT(), "application")])
    c = Correlator(real_graph()); e1 = correlate_and_emit(c, anomalies[0]); out = post(api, e1[0]); iid = out["incident_id"]
    assert call(api, "PATCH", f"/api/incidents/{iid}/status", "responder", {"status": "FALSE_POSITIVE"}).status_code == 200
    late = correlate_and_emit(c, anomalies[1])[1]
    assert post(api, late)["outcome"] == "STORED" and evidence(api, iid) == []


def test_affected_services_version_bumps_only_when_new_services_arrive(api):
    anomalies = detect([(PROD, "request_latency_ms", LAT(), "application"), (PROD, "error_rate", [0.0] * 40 + [0.5] * 5, "application")])
    c = Correlator(real_graph()); a1, a2 = anomalies
    e1 = correlate_and_emit(c, a1); o = post(api, e1[0]); iid = o["incident_id"]
    v0 = call(api, "GET", f"/api/incidents/{iid}", "viewer").json()["incident"]["version"]
    post(api, e1[1]); assert call(api, "GET", f"/api/incidents/{iid}", "viewer").json()["incident"]["version"] == v0           # same service: no change
    for e in correlate_and_emit(c, a2): post(api, e)
    assert call(api, "GET", f"/api/incidents/{iid}", "viewer").json()["incident"]["version"] == v0


def test_evidence_is_upserted_not_duplicated_when_the_group_grows(api):
    anomalies = detect([(PROD, "request_latency_ms", LAT(), "application"), (ORD, "request_latency_ms", LAT(), "application"), (PROD, "error_rate", [0.0] * 40 + [0.5] * 5, "application")])
    events, out = run_chain(api, anomalies); iid = out[0]["incident_id"]
    assert len({o["incident_id"] for o in out}) == 1 and len(evidence(api, iid)) == 2                  # three results re-state the same two edges: still two rows


def test_correlation_event_is_visible_in_the_audit_trail(api):
    anomalies = detect([(PROD, "request_latency_ms", LAT(), "application")])
    events, out = run_chain(api, anomalies); iid = out[0]["incident_id"]
    a = call(api, "GET", f"/api/incidents/{iid}/audit", "viewer").json()["items"]
    assert [x["action"] for x in a].count("INGEST_EVENT") == 2 and all(x["actor"] in ("intelligence-engine", "alice", "root") or x["actor"] for x in a)


def test_topology_change_symptoms_extend_the_incident_with_services_that_raised_no_anomaly(api):
    """A real outage: the product-service probe fails (anomaly) AND discovery loses postgres + broken edges (topology changes).
    order-service and postgres raised NO anomaly, yet the correlation names them; the incident must reflect that, with BROKEN-edge evidence."""
    g = TopologyGraph(900)
    healthy = json.loads((ROOT / "tests/fixtures/recorded_mvp/snapshots/topology_20260906_192430.json").read_text()); healthy["generated_at"] = "2026-10-03T08:00:00Z"
    failed = json.loads((ROOT / "tests/fixtures/recorded_mvp/snapshots/topology_20260906_192653.json").read_text()); failed["generated_at"] = "2026-10-03T08:10:10Z"
    g.update(normalize_snapshot(healthy)); up = g.update(normalize_snapshot(failed))
    probe = detect([(PROD, "probe_success", PROBE(), "probe")])[0]
    c = Correlator(g)
    out_a = post(api, correlate_and_emit(c, probe)[0]); iid = out_a["incident_id"]
    assert call(api, "GET", f"/api/incidents/{iid}", "viewer").json()["incident"]["affected_services"] == [PROD]
    result = build_correlation_event([u for u in c.add_topology_changes(up.events)][-1].result)
    assert post(api, result)["outcome"] == "ATTACHED"
    inc = call(api, "GET", f"/api/incidents/{iid}", "viewer").json()["incident"]
    assert inc["affected_services"] == sorted([ORD, PG, PROD])
    ev = {e["source_ref"]: e for e in evidence(api, iid)}
    assert set(ev) == {f"{ORD}->{PG}:5432", f"{PROD}->{PG}:5432"} and all(e["payload"]["reason"] == "topology_change; edge BROKEN" for e in ev.values())
    assert result["payload"]["alert_count_raw"] == 5 and result["payload"]["alert_count_grouped"] == 1
