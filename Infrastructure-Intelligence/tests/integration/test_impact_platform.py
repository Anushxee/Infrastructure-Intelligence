"""Stage 9 - GATE D and IMPACT_RESULT ingestion.
GATE D: 'One complete intelligence chain appears inside one incident: anomaly -> correlation -> RCA -> impact' - proven end to end:
REAL detector -> correlator -> evidence graph -> RCA -> impact -> events -> API."""
import copy
from datetime import timedelta
import pytest
from api_helpers import U, assert_error, call, make_client
from ii_intel.evidence import builders as B
from ii_intel.impact import impact_and_emit
from ii_intel.rca import rca_and_emit
from test_rca_platform import FAILURE, open_incident, pipeline, post, publish
from test_correlation_platform import FE, LAT, ORD, PG, PROD, detect

EMPTY_CATALOG = {"criticality_order": ["low", "medium", "high", "critical"], "services": {}, "capabilities": {}}


@pytest.fixture
def api(db, pg_url):
    with make_client(pg_url) as c:
        yield c


def inc(api, iid):
    return call(api, "GET", f"/api/incidents/{iid}", "viewer").json()["incident"]


def timeline(api, iid):
    return call(api, "GET", f"/api/incidents/{iid}/timeline", "viewer").json()["events"]


def chain(api):
    """The whole chain through the real pipeline; returns (iid, rca_result, impact_result, graph, corr)."""
    anomalies, ch, corr, g = pipeline(FAILURE())
    iid = open_incident(api, ch)
    rca, _, _ = publish(api, g, corr, iid)
    imp, events = impact_and_emit(g, corr, incident_id=iid, rca=rca.payload)
    out = [post(api, e) for e in events]
    return iid, rca, imp, g, corr, events, out


# =============================================================== GATE D
def test_GATE_D_one_incident_holds_anomaly_correlation_rca_and_impact(api, db):
    iid, rca, imp, g, corr, events, out = chain(api)
    assert db.execute("SELECT count(*) c FROM incidents").fetchone()["c"] == 1                         # ONE incident
    tl = timeline(api, iid)
    first = {}
    for e in tl:
        first.setdefault(e["event_type"], e["sequence"])
    assert first["ANOMALY_DETECTED"] < first["CORRELATION_RESULT"] < first["RCA_RESULT"] < first["IMPACT_RESULT"]     # the chain, in order, in one timeline
    assert [e["sequence"] for e in tl] == list(range(1, len(tl) + 1))                                   # gapless

    i = inc(api, iid)
    assert i["primary_suspect"] == PG                                                                    # from RCA
    assert (i["priority"], i["priority_source"], i["response_target_minutes"]) == ("HIGH", "impact_analysis", 10)   # from impact, not provisional
    assert i["priority_rationale"] == imp.payload["priority_rationale"] and any("[OBSERVED]" in r for r in i["priority_rationale"])
    assert any("total" in r and "TARGET for first response" in r for r in i["priority_rationale"])
    assert (i["response_deadline"] and i["detected_at"])

    r = call(api, "GET", f"/api/incidents/{iid}/impact", "viewer").json()
    assert r["applied"] is True and r["impact"] == imp.payload and r["sequence"] == first["IMPACT_RESULT"]
    ev = {e["evidence_id"] for e in call(api, "GET", f"/api/incidents/{iid}/evidence", "viewer").json()["items"]}
    for o in r["impact"]["observed_impact"]:
        assert o["evidence_refs"] and set(o["evidence_refs"]) <= ev                                      # observed impact: resolvable evidence
    for q in r["impact"]["predicted_impact"]:
        assert q["basis"] and "evidence_refs" not in q                                                   # predicted impact: a basis, never evidence_refs
    assert r["impact"]["business_capability"] and r["impact"]["customer_path"]
    assert set(r["impact"]["affected_services"]) <= set(i["affected_services"])


def test_GATE_D_negative_impact_with_unresolvable_evidence_is_rejected_and_changes_nothing(api, db):
    anomalies, ch, corr, g = pipeline(FAILURE())
    iid = open_incident(api, ch)
    imp, events = impact_and_emit(g, corr, incident_id=iid)
    for e in events[:-1]:
        post(api, e)
    before = inc(api, iid)
    bad = copy.deepcopy(events[-1]); bad["event_id"] = U()
    bad["payload"]["observed_impact"][0]["evidence_refs"] = [U()]
    r = call(api, "POST", "/api/events", "service", bad)
    assert_error(r, 400, "IMPACT_UNSUPPORTED")
    after = inc(api, iid)
    assert (after["priority"], after["priority_source"], after["version"]) == (before["priority"], before["priority_source"], before["version"])
    row = db.execute("SELECT status, error FROM raw_events WHERE event_id=%s", (bad["event_id"],)).fetchone()
    assert row["status"] == "REJECTED" and "IMPACT_UNSUPPORTED" in row["error"]
    assert call(api, "GET", f"/api/incidents/{iid}/impact", "viewer").json()["impact"] is None


# =============================================================== negative / semantic rules
@pytest.mark.parametrize("mutate,code,why", [
    (lambda p: p.update(response_target_minutes=120), "IMPACT_INVALID", "does not match priority"),
    (lambda p: p.update(observed_impact=[]), "IMPACT_INVALID", "requires OBSERVED impact"),
    (lambda p: p.update(affected_services=[]), "IMPACT_INVALID", "affected_services is empty"),
])
def test_inconsistent_impact_is_rejected(api, db, mutate, code, why):
    anomalies, ch, corr, g = pipeline(FAILURE())
    iid = open_incident(api, ch)
    imp, events = impact_and_emit(g, corr, incident_id=iid)
    for e in events[:-1]:
        post(api, e)
    bad = copy.deepcopy(events[-1]); bad["event_id"] = U(); mutate(bad["payload"])
    r = call(api, "POST", "/api/events", "service", bad)
    assert_error(r, 400, code); assert why in r.json()["error"]["message"]
    assert call(api, "GET", f"/api/incidents/{iid}/impact", "viewer").json()["impact"] is None


def test_observed_evidence_about_another_service_is_rejected(api, db):
    anomalies, ch, corr, g = pipeline(FAILURE())
    iid = open_incident(api, ch)
    imp, events = impact_and_emit(g, corr, incident_id=iid)
    for e in events[:-1]:
        post(api, e)
    bad = copy.deepcopy(events[-1]); bad["event_id"] = U()
    bad["payload"]["affected_services"] = [FE]                                                          # evidence is about PG/PROD/ORD, not FE
    bad["payload"]["observed_impact"] = bad["payload"]["observed_impact"][:1]
    assert_error(call(api, "POST", "/api/events", "service", bad), 400, "IMPACT_UNSUPPORTED")


def test_scenario_ground_truth_cannot_back_observed_impact(api, db):
    gt = B.from_scenario_ground_truth("run-1", PG, "stop", "2026-10-03T08:09:00Z")
    anomalies, ch, corr, g = pipeline(FAILURE(), extra=[gt])
    iid = open_incident(api, ch)
    imp, events = impact_and_emit(g, corr, incident_id=iid)
    assert gt.evidence_id in imp.excluded_evidence_ids and all(gt.evidence_id not in o["evidence_refs"] for o in imp.payload["observed_impact"])
    for e in events[:-1]:
        post(api, e)
    from ii_intel.rca import build_evidence_event
    post(api, build_evidence_event(gt, incident_id=iid, correlation_id=corr["incident_candidate_id"], occurred_at=gt.observed_at))   # stored for evaluation ...
    bad = copy.deepcopy(events[-1]); bad["event_id"] = U()
    bad["payload"]["observed_impact"][0]["evidence_refs"].append(gt.evidence_id)
    assert_error(call(api, "POST", "/api/events", "service", bad), 400, "IMPACT_UNSUPPORTED")          # ... never accepted as an impact signal


# =============================================================== lifecycle / guards
def test_redelivery_changes_nothing(api, db):
    iid, rca, imp, g, corr, events, out = chain(api)
    v = inc(api, iid)["version"]; n = db.execute("SELECT count(*) c FROM incident_events").fetchone()["c"]
    again = [post(api, e) for e in events]
    assert all(o["outcome"] in ("DUPLICATE",) for o in again)
    assert inc(api, iid)["version"] == v and db.execute("SELECT count(*) c FROM incident_events").fetchone()["c"] == n


def test_priority_change_is_audited_and_deadline_is_recomputed_from_detection_time(api, db):
    anomalies, ch, corr, g = pipeline([(FE, "request_latency_ms", LAT(), "application")])
    iid = open_incident(api, ch)
    before = inc(api, iid)
    imp, events = impact_and_emit(g, corr, incident_id=iid, catalog=EMPTY_CATALOG)                      # nothing declared about the service: severity points only
    assert imp.payload["priority"] != before["priority"], (imp.payload["priority"], before["priority"])  # scenario guard: the impact analysis must DISAGREE with the provisional priority
    [post(api, e) for e in events]
    after = inc(api, iid)
    assert after["priority"] == imp.payload["priority"] and after["priority_source"] == "impact_analysis"
    from datetime import datetime
    det = datetime.fromisoformat(after["detected_at"].replace("Z", "+00:00")); dl = datetime.fromisoformat(after["response_deadline"].replace("Z", "+00:00"))
    assert dl - det == timedelta(minutes=imp.payload["response_target_minutes"])
    rows = db.execute("SELECT details FROM audit_log WHERE action='PRIORITY_CHANGE' AND incident_id=%s", (iid,)).fetchall()
    assert len(rows) == 1 and rows[0]["details"]["from"] == before["priority"] and rows[0]["details"]["to"] == after["priority"]
    assert rows[0]["details"]["from_source"] == "provisional_anomaly_severity" and rows[0]["details"]["to_source"] == "impact_analysis"


def test_manual_priority_is_never_overridden(api, db):
    anomalies, ch, corr, g = pipeline(FAILURE())
    manual = call(api, "POST", "/api/incidents", "responder", {"title": "human-filed", "priority": "LOW"}, key="k-" + U()).json()["incident"]
    iid = manual["incident_id"]
    imp, events = impact_and_emit(g, corr, incident_id=iid)
    out = [post(api, e) for e in events]
    assert "set manually" in out[-1]["detail"]
    i = inc(api, iid)
    assert (i["priority"], i["priority_source"]) == ("LOW", "manual")
    r = call(api, "GET", f"/api/incidents/{iid}/impact", "viewer").json()
    assert r["impact"]["priority"] == "HIGH" and r["applied"] is False                                   # the analysis is visible, but not applied


def test_impact_on_a_closed_incident_is_recorded_not_applied(api, db):
    anomalies, ch, corr, g = pipeline(FAILURE())
    iid = open_incident(api, ch)
    assert call(api, "PATCH", f"/api/incidents/{iid}/status", "responder", {"status": "FALSE_POSITIVE"}).status_code == 200
    before = inc(api, iid)
    imp, events = impact_and_emit(g, corr, incident_id=iid)
    [post(api, e) for e in events]
    after = inc(api, iid)
    assert (after["priority"], after["priority_source"]) == (before["priority"], before["priority_source"])
    assert call(api, "GET", f"/api/incidents/{iid}/impact", "viewer").json()["applied"] is False


def weak_result(iid, corr, window_end):
    """A genuinely weaker impact result (lone frontend latency anomaly, nothing declared about it) for the SAME incident candidate."""
    _, _, corr2, g2 = pipeline([(FE, "request_latency_ms", LAT(), "application")])
    c = {**corr2, "incident_candidate_id": corr["incident_candidate_id"], "window_end": window_end}
    return impact_and_emit(g2, c, incident_id=iid, catalog=EMPTY_CATALOG)


def test_an_older_result_does_not_overwrite_a_newer_one(api, db):
    anomalies, ch, corr, g = pipeline(FAILURE())
    iid = open_incident(api, ch)
    imp, events = impact_and_emit(g, corr, incident_id=iid)
    [post(api, e) for e in events]
    assert inc(api, iid)["priority"] == "HIGH"
    older, oevents = weak_result(iid, corr, "2026-10-03T08:00:00Z")
    assert older.payload["priority"] != "HIGH" and older.payload["priority_rationale"] != imp.payload["priority_rationale"]
    out = [post(api, e) for e in oevents]
    assert "older" in out[-1]["detail"]
    after = inc(api, iid)
    assert (after["priority"], after["priority_source"]) == ("HIGH", "impact_analysis") and after["priority_rationale"] == imp.payload["priority_rationale"]
    assert len([e for e in timeline(api, iid) if e["event_type"] == "IMPACT_RESULT"]) == 2              # both remain in the immutable timeline


def test_a_newer_result_replaces_the_applied_priority_and_each_application_is_audited(api, db):
    anomalies, ch, corr, g = pipeline(FAILURE())
    iid = open_incident(api, ch)
    first, ev1 = weak_result(iid, corr, "2026-10-03T08:20:00Z")
    [post(api, e) for e in ev1]
    assert inc(api, iid)["priority_rationale"] == first.payload["priority_rationale"] and inc(api, iid)["priority"] == first.payload["priority"] != "HIGH"
    newer, ev2 = impact_and_emit(g, {**corr, "window_end": "2026-10-03T08:30:00Z"}, incident_id=iid)
    [post(api, e) for e in ev2]
    after = inc(api, iid)
    assert (after["priority"], after["response_target_minutes"]) == ("HIGH", 10) and after["priority_rationale"] == newer.payload["priority_rationale"]
    rows = db.execute("SELECT details FROM audit_log WHERE action='PRIORITY_CHANGE' AND incident_id=%s ORDER BY created_at, id", (iid,)).fetchall()
    assert [(r["details"]["from"], r["details"]["to"]) for r in rows] == [(rows[0]["details"]["from"], first.payload["priority"]), (first.payload["priority"], "HIGH")]


def test_impact_without_an_incident_is_stored_only(api, db):
    anomalies, ch, corr, g = pipeline(FAILURE())
    imp, events = impact_and_emit(g, corr, incident_id=U())
    ev = copy.deepcopy(events[-1]); ev["incident_id"] = None; ev["correlation_id"] = U()
    assert post(api, ev)["outcome"] == "STORED"


def test_impact_never_changes_status_and_unanalysed_incident_reports_null_impact(api, db):
    anomalies, ch, corr, g = pipeline(FAILURE())
    iid = open_incident(api, ch)
    assert call(api, "GET", f"/api/incidents/{iid}/impact", "viewer").json() == {"incident_id": iid, "impact": None, "event_id": None, "sequence": None, "occurred_at": None, "applied": False}
    imp, events = impact_and_emit(g, corr, incident_id=iid)
    [post(api, e) for e in events]
    assert inc(api, iid)["status"] == "DETECTED"


def test_impact_endpoint_needs_read_permission_and_a_real_incident(api, db):
    assert call(api, "GET", f"/api/incidents/{U()}/impact", None).status_code == 401
    assert_error(call(api, "GET", f"/api/incidents/{U()}/impact", "viewer"), 404, "NOT_FOUND")
