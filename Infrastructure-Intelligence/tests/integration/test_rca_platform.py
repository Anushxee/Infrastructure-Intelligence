"""Stage 8 - GATE C and RCA_RESULT ingestion.
GATE C: 'the RCA result contains a suspect/hypothesis, a confidence or ranking rationale, and RESOLVABLE supporting evidence' -
proven end to end: REAL detector -> correlator -> evidence graph -> deterministic RCA -> events -> API -> readable incident."""
import copy, json, uuid
from pathlib import Path
import pytest
from api_helpers import U, assert_error, call, make_client
from ii_intel.anomaly import build_event
from ii_intel.correlation import Correlator, correlate_and_emit
from ii_intel.evidence import EvidenceGraph, builders as B
from ii_intel.rca import rca_and_emit
from ii_platform.ingestion import EventRejected, ingest_event
from test_correlation_platform import detect, real_graph, LAT, PG, PROD, ORD, FE

PGDOWN = lambda: [1] * 36 + [0] * 9


@pytest.fixture
def api(db, pg_url):
    with make_client(pg_url) as c:
        yield c


def post(api, ev, ok=(200, 201)):
    r = call(api, "POST", "/api/events", "service", ev)
    assert r.status_code in ok, r.text
    return r.json()


def pipeline(series, *, tg=None, extra=(), config=None):
    """Real detection + correlation, then the evidence graph built ONLY from what the pipeline observed."""
    anomalies = detect(series)
    corr = Correlator(tg or real_graph())
    chain = [e for a in anomalies for e in correlate_and_emit(corr, a)]
    result = [e for e in chain if e["event_type"] == "CORRELATION_RESULT"][-1]["payload"]
    g = EvidenceGraph()
    for a in anomalies:
        g.add(B.from_anomaly(a.to_payload()))
    for te in (tg or real_graph()).edges.values():
        g.add(B.from_topology_edge({"edge_id": te.edge_id, "source": te.source, "target": te.target, "remote_port": te.remote_port, "status": te.status.value,
                                    "observed_connections": te.last_observed_connections, "last_seen_at": te.last_seen_at}))
    for x in extra:
        g.add(x)
    return anomalies, chain, result, g


def open_incident(api, chain):
    return [post(api, e) for e in chain][0]["incident_id"]


def publish(api, g, corr, iid, **kw):
    res, events = rca_and_emit(g, corr, incident_id=iid, **kw)
    return res, events, [post(api, e) for e in events]


FAILURE = lambda: [(PG, "probe_success", PGDOWN(), "probe"), (PROD, "request_latency_ms", LAT(), "application"), (ORD, "request_latency_ms", LAT(), "application")]


# =============================================================== GATE C
def test_GATE_C_rca_names_the_real_root_cause_with_rationale_and_resolvable_evidence(api, db):
    anomalies, chain, corr, g = pipeline(FAILURE())
    assert sorted(a.service_id for a in anomalies) == sorted([PG, ORD, PROD])                      # the REAL detector saw all three
    iid = open_incident(api, chain)
    res, events, out = publish(api, g, corr, iid)
    rca = res.payload

    # (1) a suspect / hypothesis, derived - not scripted
    assert rca["primary_suspect"] == PG and rca["confidence_state"] in ("CONFIDENT", "PLAUSIBLE")
    assert [h["entity_id"] for h in rca["hypotheses"]][0] == PG and len(rca["hypotheses"]) >= 2
    # (2) a ranking + confidence rationale generated from the signals
    top = rca["hypotheses"][0]
    assert 0 < top["confidence"] <= top["score"] <= 1 and top["score"] > rca["hypotheses"][1]["score"]
    text = " | ".join(top["reasons"])
    for sig in ("temporal precedence", "dependency centrality", "symptom coverage", "change correlation", "metric strength"):
        assert sig in text
    assert "heuristic, not calibrated" in text
    assert any("no deployment/config change events" in m for m in rca["missing_evidence"])        # absence of change data is REPORTED, not hidden
    # (3) every cited evidence RESOLVES - in the engine's graph AND in what the platform stored for this incident
    api_evidence = {e["evidence_id"]: e for e in call(api, "GET", f"/api/incidents/{iid}/evidence", "viewer").json()["items"]}
    for h in rca["hypotheses"]:
        assert h["evidence_refs"]
        for ref in h["evidence_refs"]:
            assert g.get(ref) is not None and ref in api_evidence, ref
    # (4) read back over the API exactly as a responder would
    inc = call(api, "GET", f"/api/incidents/{iid}", "viewer").json()["incident"]
    assert inc["primary_suspect"] == PG and inc["confidence"] == top["confidence"]
    hyp = call(api, "GET", f"/api/incidents/{iid}/hypotheses", "viewer").json()["items"]
    assert [h["entity_id"] for h in hyp] == [h["entity_id"] for h in rca["hypotheses"]] and [h["rank"] for h in hyp] == list(range(1, len(hyp) + 1))
    assert hyp[0]["reasons"] == top["reasons"] and hyp[0]["evidence_refs"] == top["evidence_refs"]
    tl = [e["event_type"] for e in call(api, "GET", f"/api/incidents/{iid}/timeline", "viewer").json()["events"]]
    assert tl[-1] == "RCA_RESULT" and tl.count("EVIDENCE_ADDED") == len(events) - 1


def test_GATE_C_negative_unsupported_hypothesis_is_rejected_and_nothing_is_applied(api, db):
    anomalies, chain, corr, g = pipeline(FAILURE())
    iid = open_incident(api, chain)
    res, events = rca_and_emit(g, corr, incident_id=iid)
    for e in events[:-1]:
        post(api, e)                                                                       # evidence stored, RCA not yet sent
    bad = copy.deepcopy(events[-1]); bad["event_id"] = U()
    bad["payload"]["hypotheses"][0]["evidence_refs"] = [str(uuid.uuid4())]                 # cites evidence that does not exist
    bad["payload"]["evidence"].append({"type": "anomaly", "ref": bad["payload"]["hypotheses"][0]["evidence_refs"][0]})
    r = call(api, "POST", "/api/events", "service", bad)
    assert_error(r, 400, "RCA_UNSUPPORTED")
    inc = call(api, "GET", f"/api/incidents/{iid}", "viewer").json()["incident"]
    assert inc["primary_suspect"] is None and call(api, "GET", f"/api/incidents/{iid}/hypotheses", "viewer").json()["items"] == []
    row = db.execute("SELECT status, error FROM raw_events WHERE event_id=%s", (bad["event_id"],)).fetchone()
    assert row["status"] == "REJECTED" and "RCA_UNSUPPORTED" in row["error"]              # the rejection is durable and auditable
    assert db.execute("SELECT count(*) c FROM audit_log WHERE action='INGEST_EVENT' AND result='REJECTED' AND target=%s", (bad["event_id"],)).fetchone()["c"] == 1


# =============================================================== negative / edge cases
def test_redelivery_is_a_noop_and_rerun_on_same_evidence_is_the_same_event(api, db):
    anomalies, chain, corr, g = pipeline(FAILURE())
    iid = open_incident(api, chain)
    res, events, out = publish(api, g, corr, iid)
    v = call(api, "GET", f"/api/incidents/{iid}", "viewer").json()["incident"]["version"]
    again = [post(api, e) for e in events]
    assert [o["outcome"] for o in again] == ["DUPLICATE"] * len(events)
    res2, events2 = rca_and_emit(g, corr, incident_id=iid)
    assert [e["event_id"] for e in events2] == [e["event_id"] for e in events]              # deterministic
    assert call(api, "GET", f"/api/incidents/{iid}", "viewer").json()["incident"]["version"] == v


def test_inconsistent_payload_is_rejected_by_the_shared_rules(api, db):
    anomalies, chain, corr, g = pipeline(FAILURE())
    iid = open_incident(api, chain)
    res, events = rca_and_emit(g, corr, incident_id=iid)
    for e in events[:-1]:
        post(api, e)
    for mutate, why in [(lambda p: p.update(primary_suspect=None), "must name a primary_suspect"),
                        (lambda p: p["hypotheses"][0].update(confidence=0.99999 if p["hypotheses"][0]["score"] < 0.99 else 1.0, score=0.5), "exceeds score"),
                        (lambda p: p["hypotheses"].reverse(), "ranked")]:
        bad = copy.deepcopy(events[-1]); bad["event_id"] = U(); mutate(bad["payload"])
        r = call(api, "POST", "/api/events", "service", bad)
        assert_error(r, 400, "RCA_INVALID"); assert why in r.json()["error"]["message"]
    assert call(api, "GET", f"/api/incidents/{iid}/hypotheses", "viewer").json()["items"] == []


def test_evidence_about_another_service_does_not_support_a_hypothesis(api, db):
    anomalies, chain, corr, g = pipeline(FAILURE())
    iid = open_incident(api, chain)
    res, events = rca_and_emit(g, corr, incident_id=iid)
    for e in events[:-1]:
        post(api, e)
    bad = copy.deepcopy(events[-1]); bad["event_id"] = U()
    h0, h1 = bad["payload"]["hypotheses"][0], bad["payload"]["hypotheses"][1]
    own = {r for r in h0["evidence_refs"] if PG in g.get(r).services()}
    foreign = [r for r in h1["evidence_refs"] if PG not in g.get(r).services()]
    assert own and foreign
    h0["evidence_refs"] = foreign
    bad["payload"]["evidence"] = [{"type": g.get(r).evidence_type, "ref": r} for hh in bad["payload"]["hypotheses"] for r in hh["evidence_refs"]]
    assert_error(call(api, "POST", "/api/events", "service", bad), 400, "RCA_UNSUPPORTED")


def test_scenario_ground_truth_evidence_cannot_back_a_hypothesis_on_the_platform(api, db):
    gt = B.from_scenario_ground_truth("run-1", PG, "stop", "2026-10-03T08:09:00Z")
    anomalies, chain, corr, g = pipeline(FAILURE(), extra=[gt])
    iid = open_incident(api, chain)
    res, events = rca_and_emit(g, corr, incident_id=iid)
    assert gt.evidence_id in res.excluded_evidence_ids and gt.evidence_id not in {r for h in res.payload["hypotheses"] for r in h["evidence_refs"]}
    for e in events[:-1]:
        post(api, e)
    post(api, B_evt(gt, iid, corr))                                                          # ground truth may be STORED (for evaluation)...
    bad = copy.deepcopy(events[-1]); bad["event_id"] = U()
    bad["payload"]["hypotheses"][0]["evidence_refs"].append(gt.evidence_id)
    bad["payload"]["evidence"].append({"type": "scenario_ground_truth", "ref": gt.evidence_id})
    assert_error(call(api, "POST", "/api/events", "service", bad), 400, "RCA_UNSUPPORTED")   # ...but never accepted as a cause signal
    assert call(api, "GET", f"/api/incidents/{iid}/hypotheses", "viewer").json()["items"] == []


def B_evt(e, iid, corr):
    from ii_intel.rca import build_evidence_event
    return build_evidence_event(e, incident_id=iid, correlation_id=corr["incident_candidate_id"], occurred_at=e.observed_at)


def test_scenario_labels_do_not_change_the_platform_result(api, db):
    gt = B.from_scenario_ground_truth("run-1", PROD, "stop", "2026-10-03T08:09:00Z")               # a deliberately WRONG label
    _, _, corr, g1 = pipeline(FAILURE()); _, _, _, g2 = pipeline(FAILURE(), extra=[gt])
    from ii_intel.rca import analyze
    assert analyze(g1, corr).payload == analyze(g2, corr).payload


def test_uncertain_result_names_no_suspect_and_clears_a_previous_one(api, db):
    anomalies, chain, corr, g = pipeline(FAILURE())
    iid = open_incident(api, chain)
    publish(api, g, corr, iid)
    assert call(api, "GET", f"/api/incidents/{iid}", "viewer").json()["incident"]["primary_suspect"] == PG
    # later, evidence degrades: only a weak lone symptom with no topology -> UNCERTAIN, and the platform must not keep claiming PG
    anomalies2, chain2, corr2, g2 = pipeline([(FE, "request_latency_ms", LAT(), "application")], tg=real_graph())
    weak = {**corr2, "incident_candidate_id": corr["incident_candidate_id"], "window_end": "2026-10-03T08:20:00Z"}
    res, events = rca_and_emit(g2, weak, incident_id=iid)
    assert res.payload["confidence_state"] == "UNCERTAIN" and res.payload["primary_suspect"] is None
    out = [post(api, e) for e in events]
    inc = call(api, "GET", f"/api/incidents/{iid}", "viewer").json()["incident"]
    assert inc["primary_suspect"] is None and inc["confidence"] is None
    tl = [e for e in call(api, "GET", f"/api/incidents/{iid}/timeline", "viewer").json()["events"] if e["event_type"] == "RCA_RESULT"]
    assert len(tl) == 2                                                                      # history preserved: both RCA results remain in the timeline


def test_older_rca_result_is_recorded_but_does_not_overwrite_a_newer_one(api, db):
    anomalies, chain, corr, g = pipeline(FAILURE())
    iid = open_incident(api, chain)
    publish(api, g, corr, iid)                                                               # applied: PG, window_end 08:10:15
    _, _, corr2, g2 = pipeline([(FE, "request_latency_ms", LAT(), "application")])
    older = {**corr2, "incident_candidate_id": corr["incident_candidate_id"], "window_end": "2026-10-03T08:00:00Z"}
    res, events = rca_and_emit(g2, older, incident_id=iid)
    assert res.payload["primary_suspect"] is None
    out = [post(api, e) for e in events]
    assert out[-1]["outcome"] == "ATTACHED" and "older" in out[-1]["detail"]
    inc = call(api, "GET", f"/api/incidents/{iid}", "viewer").json()["incident"]
    assert inc["primary_suspect"] == PG                                                      # the stale result did not clear the newer suspect
    assert len([e for e in call(api, "GET", f"/api/incidents/{iid}/timeline", "viewer").json()["events"] if e["event_type"] == "RCA_RESULT"]) == 2


def test_rca_on_a_closed_incident_is_recorded_not_applied(api, db):
    anomalies, chain, corr, g = pipeline(FAILURE())
    iid = open_incident(api, chain)
    assert call(api, "PATCH", f"/api/incidents/{iid}/status", "responder", {"status": "FALSE_POSITIVE"}).status_code == 200
    publish(api, g, corr, iid)
    assert call(api, "GET", f"/api/incidents/{iid}/hypotheses", "viewer").json()["items"] == []
    assert call(api, "GET", f"/api/incidents/{iid}", "viewer").json()["incident"]["primary_suspect"] is None


def test_rca_without_an_incident_is_stored_only(api, db):
    anomalies, chain, corr, g = pipeline(FAILURE())
    res, events = rca_and_emit(g, corr, incident_id=U())
    ev = copy.deepcopy(events[-1]); ev["incident_id"] = None; ev["correlation_id"] = U()
    assert post(api, ev)["outcome"] == "STORED"
    assert db.execute("SELECT count(*) c FROM hypotheses").fetchone()["c"] == 0


def test_status_is_untouched_by_rca(api, db):
    anomalies, chain, corr, g = pipeline(FAILURE())
    iid = open_incident(api, chain)
    before = call(api, "GET", f"/api/incidents/{iid}", "viewer").json()["incident"]["status"]
    publish(api, g, corr, iid)
    assert call(api, "GET", f"/api/incidents/{iid}", "viewer").json()["incident"]["status"] == before == "DETECTED"


def test_a_newer_result_replaces_the_hypothesis_set_and_keeps_the_old_one_in_the_timeline(api, db):
    anomalies, chain, corr, g = pipeline(FAILURE())
    iid = open_incident(api, chain)
    first, _, _ = publish(api, g, corr, iid)
    # new evidence arrives: a deployment on postgres shortly before the first symptom -> same entities, different scores
    g.add(B.from_change_event({"change_id": "chg-pg-1", "kind": "deployment", "service_id": PG, "occurred_at": "2026-10-03T08:09:00Z", "actor": "ci",
                               "provenance": "observed", "details": {}}))
    newer = {**corr, "window_end": "2026-10-03T08:30:00Z"}
    second, events, out = publish(api, g, newer, iid)
    assert [h["entity_id"] for h in second.payload["hypotheses"]] == [h["entity_id"] for h in first.payload["hypotheses"]]
    assert second.payload["hypotheses"][0]["score"] > first.payload["hypotheses"][0]["score"]
    hyp = call(api, "GET", f"/api/incidents/{iid}/hypotheses", "viewer").json()["items"]
    assert [h["entity_id"] for h in hyp] == [h["entity_id"] for h in second.payload["hypotheses"]]
    assert hyp[0]["score"] == second.payload["hypotheses"][0]["score"] and len(hyp) == len(second.payload["hypotheses"])
    rcas = [e["payload"] for e in call(api, "GET", f"/api/incidents/{iid}/timeline", "viewer").json()["events"] if e["event_type"] == "RCA_RESULT"]
    assert [r["hypotheses"][0]["score"] for r in rcas] == [first.payload["hypotheses"][0]["score"], second.payload["hypotheses"][0]["score"]]


def test_the_set_is_replaced_not_merged_when_entities_differ(api, db):
    anomalies, chain, corr, g = pipeline(FAILURE())
    iid = open_incident(api, chain)
    publish(api, g, corr, iid)
    _, _, corr2, g2 = pipeline([(FE, "request_latency_ms", LAT(), "application")])
    newer = {**corr2, "incident_candidate_id": corr["incident_candidate_id"], "window_end": "2026-10-03T08:40:00Z"}
    res, _, _ = publish(api, g2, newer, iid)
    hyp = call(api, "GET", f"/api/incidents/{iid}/hypotheses", "viewer").json()["items"]
    assert {h["entity_id"] for h in hyp} == {h["entity_id"] for h in res.payload["hypotheses"]} and PG not in {h["entity_id"] for h in hyp}


def test_evidence_listed_with_the_wrong_type_is_rejected(api, db):
    anomalies, chain, corr, g = pipeline(FAILURE())
    iid = open_incident(api, chain)
    res, events = rca_and_emit(g, corr, incident_id=iid)
    for e in events[:-1]:
        post(api, e)
    bad = copy.deepcopy(events[-1]); bad["event_id"] = U()
    bad["payload"]["evidence"][0]["type"] = "metric" if bad["payload"]["evidence"][0]["type"] != "metric" else "anomaly"
    assert_error(call(api, "POST", "/api/events", "service", bad), 400, "RCA_UNSUPPORTED")
