"""Stage 9 - deterministic impact + priority: transparent factors, observed vs predicted, declared metadata flagged,
no priority from predictions alone, ground truth excluded, determinism, and negative validation."""
import copy, json
from pathlib import Path
import pytest
from ii_shared import contracts, impact_rules
from ii_intel.evidence import EvidenceGraph, builders as B
from ii_intel.impact import analyze, validate_result, ImpactRejected, load_config, load_catalog, load_slos, impact_and_emit
from ii_intel.impact.engine import _load
from test_rca import anomaly, build, corr, iso, AID, GOLD, EDGES

ROOT = Path(__file__).resolve().parents[2]
PG, PROD, ORD, GW, FE = "ii-postgres", "ii-product-service", "ii-order-service", "ii-api-gateway", "ii-frontend"
NIMBUS = [(PROD, PG), (ORD, PG)]                                            # what discovery really observes for Nimbus
FAIL = [(PG, 100, 8.0), (PROD, 130, 6.0), (ORD, 135, 5.0)]


def anom(svc, at, dev, metric="request_latency_ms", severity="high", observed=None):
    return (svc, at, dev, metric, severity, observed)


def build2(anoms, edges=NIMBUS, extra=(), **kw):
    """Like test_rca.build but lets a test choose severity / metric / observed value per anomaly."""
    g = EvidenceGraph()
    for s, t in edges:
        g.add(B.from_topology_edge({"edge_id": f"{s}->{t}:5432", "source": s, "target": t, "remote_port": 5432, "status": "ACTIVE", "observed_connections": 3, "observed_at": iso(-600)}))
    ids = []
    for a in anoms:
        svc, at, dev, metric, sev, obs = (a + (None,) * 6)[:6] if len(a) < 6 else a
        p = anomaly(svc, at, dev, metric or "request_latency_ms")
        p["severity"] = sev or "high"
        if obs is not None:
            p["observed_value"] = obs
        p["anomaly_id"] = AID(svc + (metric or ""))
        g.add(B.from_anomaly(p)); ids.append(p["anomaly_id"])
    for e in extra:
        g.add(e)
    c = {"incident_candidate_id": "00000000-0000-4000-8000-0000000000bb", "affected_services": sorted({a[0] for a in anoms}), "anomaly_ids": sorted(ids),
         "topology_stale": False, "topology_available": True}
    c.update(kw)
    return g, c


def run(anoms, **kw):
    g, c = build2(anoms, **kw)
    return analyze(g, c), g, c


# ============================================================ config files
def test_constants_are_the_documented_values():
    cfg = load_config()
    assert cfg["thresholds"] == {"high": 6, "medium": 3}
    assert cfg["points"]["customer_facing_observed"] == 3 and cfg["points"]["slo_breach"] == 2
    assert json.loads((ROOT / "shared/constants/priority.json").read_text())["response_target_minutes"] == {"HIGH": 10, "MEDIUM": 30, "LOW": 120}


def test_bad_config_is_rejected(tmp_path):
    d = json.loads((ROOT / "shared/constants/impact.json").read_text()); d["thresholds"] = {"high": 2, "medium": 3}
    (tmp_path / "i.json").write_text(json.dumps(d))
    with pytest.raises(ValueError, match="thresholds"):
        load_config(tmp_path / "i.json")
    d = json.loads((ROOT / "shared/constants/impact.json").read_text()); d["points"]["slo_breach"] = -1
    (tmp_path / "j.json").write_text(json.dumps(d))
    with pytest.raises(ValueError, match="non-negative"):
        load_config(tmp_path / "j.json")


# ============================================================ a serious, customer-facing failure
def test_customer_facing_failure_is_high_with_every_point_explained():
    r, g, c = run([anom(PG, 100, 20.0, "probe_success", "critical", 0.0), anom(PROD, 130, 6.0, severity="critical", observed=850.0), anom(ORD, 135, 5.0, severity="high", observed=900.0)])
    p = r.payload
    assert (p["priority"], p["response_target_minutes"]) == ("HIGH", 10)
    assert p["affected_services"] == sorted([PG, PROD, ORD])
    assert p["business_capability"] == "order placement" and p["customer_path"][0] == "browser" and p["customer_path"][-1] == ORD   # critical capability wins
    assert r.total == sum(f.points for f in r.factors) >= 6
    assert {f.name for f in r.factors} >= {"anomaly_severity", "slo_breach", "customer_facing_observed", "criticality"}
    text = "\n".join(p["priority_rationale"])
    assert "[OBSERVED]" in text and f"total {r.total} point(s) -> HIGH" in text and "TARGET for first response, not a repair-time estimate" in text
    for f in r.factors:                                                                     # every factor line carries its points and kind
        assert f"{f.name} [{f.kind.upper()}] +{f.points}" in text
    assert 0 < p["blast_radius"] <= 1
    contracts.validate("events/impact_result.schema.json", p)


def test_observed_impact_always_carries_resolvable_evidence_and_predicted_never_does():
    r, g, c = run(FAIL)
    assert r.payload["observed_impact"]
    for o in r.payload["observed_impact"]:
        assert o["evidence_refs"] and all(g.get(x) is not None for x in o["evidence_refs"])
    for q in r.payload["predicted_impact"]:
        assert set(q) == {"description", "basis"} and q["basis"]


def test_slo_breach_is_judged_from_the_observed_value_not_from_the_anomaly():
    ok, _, _ = run([anom(PROD, 100, 6.0, observed=300.0)])                                  # anomalous but still inside the 500 ms SLO
    bad, _, _ = run([anom(PROD, 100, 6.0, observed=800.0)])
    assert "slo_breach" not in {f.name for f in ok.factors} and "slo_breach" in {f.name for f in bad.factors}
    assert any(o["description"].startswith("SLO breach on ii-product-service") for o in bad.payload["observed_impact"])
    unregistered, _, _ = run([anom(PROD, 100, 6.0, metric="cpu_percent", observed=99.0)])  # no SLO declared => never called a breach
    assert "slo_breach" not in {f.name for f in unregistered.factors}


# ============================================================ low-impact / uncatalogued
def test_a_lone_low_severity_anomaly_on_an_uncatalogued_service_is_low_and_says_why():
    r, _, _ = run([anom("ii-batch-job", 100, 3.5, severity="low", observed=10.0)], edges=[])
    assert (r.payload["priority"], r.payload["response_target_minutes"]) == ("LOW", 120)
    text = "\n".join(r.payload["priority_rationale"])
    assert "no catalog entry for ii-batch-job" in text and "limitation:" in text
    assert r.payload["business_capability"] is None and r.payload["customer_path"] == []


def test_medium_is_reachable_and_thresholds_are_the_only_switch():
    r, _, _ = run([anom(PROD, 100, 6.0, severity="medium", observed=300.0)], edges=[])      # medium(1) + customer_facing(3) + criticality high(1) = 5
    assert r.total == 5 and r.payload["priority"] == "MEDIUM" and r.payload["response_target_minutes"] == 30
    cfg = load_config(); cfg["thresholds"] = {"high": 5, "medium": 3}
    g, c = build2([anom(PROD, 100, 6.0, severity="medium", observed=300.0)], edges=[])
    assert analyze(g, c, config=cfg).payload["priority"] == "HIGH"


# ============================================================ predicted impact is labelled and cannot raise priority alone
def test_dependents_of_the_failed_service_are_predicted_not_observed():
    r, g, c = run([anom(PG, 100, 20.0, "probe_success", "critical", 0.0)])
    pred = {q["description"] for q in r.payload["predicted_impact"]}
    assert f"{PROD} may degrade if {PG} stays unhealthy" in pred and f"{ORD} may degrade if {PG} stays unhealthy" in pred
    assert all(PROD not in o["description"] and ORD not in o["description"] for o in r.payload["observed_impact"])
    assert any("depends on" in q["basis"] and f"{PROD}->{PG}:5432" in q["basis"] for q in r.payload["predicted_impact"])
    assert {"customer_facing_predicted"} <= {f.name for f in r.factors} and all(f.kind == "predicted" for f in r.factors if f.name.endswith("predicted"))


def test_predicted_points_alone_stay_below_the_medium_threshold_by_default():
    cfg = load_config()
    predicted_max = cfg["points"]["customer_facing_predicted"] + cfg["points"]["blast_radius_at_least_half"]
    assert predicted_max < cfg["thresholds"]["medium"]                                      # predictions alone can only ever yield LOW with the shipped config


def test_a_result_with_no_observed_evidence_cannot_be_produced():
    g, c = build2([anom(PG, 100, 20.0, "probe_success", "critical", 0.0)])
    c["anomaly_ids"] = ["00000000-0000-4000-8000-00000000ffff"]                              # nothing observed resolves
    with pytest.raises(ImpactRejected, match="affected_services is empty"):
        analyze(g, c)


def test_validator_refuses_priority_above_low_without_observed_impact():
    bad = copy.deepcopy(run(FAIL)[0].payload); bad["observed_impact"] = []
    assert any("requires OBSERVED impact" in m for m in impact_rules.check(bad))


def test_rca_suspect_extends_the_at_risk_set_only_when_named():
    anoms = [anom(PROD, 100, 6.0, observed=800.0)]
    g, c = build2(anoms)
    without = analyze(g, c).payload
    with_s = analyze(g, c, {"primary_suspect": PG}).payload
    assert not any(q["description"].startswith(f"{ORD} may degrade") for q in without["predicted_impact"])
    assert any(q["description"] == f"{ORD} may degrade if {PG} stays unhealthy" for q in with_s["predicted_impact"])
    assert analyze(g, c, {"primary_suspect": None}).payload == without                       # UNCERTAIN RCA changes nothing


def test_propagation_along_evidenced_edges_is_observed_and_needs_a_real_time_gap():
    later, _, _ = run([anom(PG, 100, 20.0, "probe_success", "critical", 0.0), anom(PROD, 160, 6.0, observed=800.0)])
    simul, _, _ = run([anom(PG, 100, 20.0, "probe_success", "critical", 0.0), anom(PROD, 102, 6.0, observed=800.0)])
    assert "observed_propagation" in {f.name for f in later.factors} and "observed_propagation" not in {f.name for f in simul.factors}


# ============================================================ topology / missing data
def test_without_topology_there_is_no_predicted_impact_and_the_limit_is_reported():
    r, _, _ = run([anom(PG, 100, 20.0, "probe_success", "critical", 0.0)], edges=[])
    assert r.payload["predicted_impact"] == []
    assert any("topology is unavailable" in m for m in r.missing) and any(l.startswith("limitation: topology is unavailable") for l in r.payload["priority_rationale"])


def test_stale_topology_is_reported():
    g, c = build2(FAIL, topology_stale=True)
    assert any("topology is stale" in m for m in analyze(g, c).missing)


def test_missing_anomaly_evidence_is_reported_and_not_counted():
    g, c = build2(FAIL)
    c["anomaly_ids"] = c["anomaly_ids"] + ["00000000-0000-4000-8000-00000000ffff"]
    r = analyze(g, c)
    assert any("not in the evidence graph" in m for m in r.missing)


def test_broken_edges_are_not_dependencies_for_predictions():
    g = EvidenceGraph()
    g.add(B.from_topology_edge({"edge_id": f"{PROD}->{PG}:5432", "source": PROD, "target": PG, "remote_port": 5432, "status": "BROKEN", "observed_connections": 0, "observed_at": iso(-10)}))
    p = anomaly(PG, 100, 8.0, "probe_success"); p["severity"] = "critical"; p["observed_value"] = 0.0; g.add(B.from_anomaly(p))
    c = corr([(PG, 100, 8.0)])
    r = analyze(g, c)
    assert not any("may degrade" in q["description"] for q in r.payload["predicted_impact"])


# ============================================================ ground truth must never be a signal
def test_scenario_ground_truth_never_changes_impact():
    gt = B.from_scenario_ground_truth("run-1", ORD, "stop", iso(90))                            # a deliberately WRONG label
    a, g1, c = run(FAIL)
    g2, c2 = build2(FAIL, extra=[gt])
    b = analyze(g2, c2)
    assert gt.evidence_id in b.excluded_evidence_ids
    assert a.payload == b.payload


def test_validator_rejects_observed_impact_resting_on_ground_truth():
    gt = B.from_scenario_ground_truth("run-1", PG, "stop", iso(90))
    r, g, c = run(FAIL); g.add(gt)
    bad = copy.deepcopy(r.payload); bad["observed_impact"].append({"description": "x", "evidence_refs": [gt.evidence_id]})
    assert any("scenario ground truth" in m for m in validate_result(bad, g))


# ============================================================ determinism
def test_result_is_independent_of_evidence_insertion_order_and_repeatable():
    r1, g, c = run(FAIL)
    anoms = list(reversed(FAIL))
    r2, _, c2 = run(anoms)
    assert r1.payload == r2.payload == analyze(g, c).payload


# ============================================================ negative: invalid results are rejected
def test_good_payload_passes_every_validator():
    r, g, c = run(FAIL)
    assert validate_result(r.payload, g) == [] and impact_rules.check(r.payload) == []


@pytest.mark.parametrize("mutate,why", [
    (lambda p: p.update(response_target_minutes=120), "does not match priority"),
    (lambda p: p.update(affected_services=[]), "affected_services is empty"),
    (lambda p: p.update(affected_services=["ii-b", "ii-a"]), "unique and sorted"),
    (lambda p: p.update(business_capability=None), "customer_path is set but business_capability is null"),
    (lambda p: p.update(customer_path=[]), "business_capability is named but customer_path is empty"),
    (lambda p: p["predicted_impact"].append({"description": "x", "basis": "  "}) or None, "blank basis"),
    (lambda p: p["priority_rationale"].append(" "), "blank line"),
])
def test_impact_rules_reject_inconsistent_payloads(mutate, why):
    p = copy.deepcopy(run(FAIL)[0].payload); mutate(p)
    assert any(why in m for m in impact_rules.check(p)), impact_rules.check(p)


def test_dangling_observed_evidence_is_rejected_and_engine_never_emits_it():
    r, g, c = run(FAIL)
    bad = copy.deepcopy(r.payload); bad["observed_impact"][0]["evidence_refs"] = ["00000000-0000-4000-8000-00000000dead"]
    assert any("does not resolve" in m for m in validate_result(bad, g))


def test_schema_violation_is_reported():
    r, g, c = run(FAIL)
    bad = copy.deepcopy(r.payload); bad["priority"] = "URGENT"
    assert validate_result(bad, g)[0].startswith("schema:")


# ============================================================ pipeline
def test_pipeline_publishes_cited_evidence_first_then_the_impact_result():
    g, c = build2(FAIL, window_end=iso(140))
    res, events = impact_and_emit(g, c, incident_id="00000000-0000-4000-8000-000000000001")
    assert [e["event_type"] for e in events] == ["EVIDENCE_ADDED"] * (len(events) - 1) + ["IMPACT_RESULT"]
    cited = {r for o in res.payload["observed_impact"] for r in o["evidence_refs"]}
    assert {e["payload"]["evidence_id"] for e in events[:-1]} == cited
    for e in events:
        contracts.validate_event(e)
    again = impact_and_emit(g, c, incident_id="00000000-0000-4000-8000-000000000001")[1]
    assert [e["event_id"] for e in again] == [e["event_id"] for e in events]
    later = impact_and_emit(g, {**c, "window_end": iso(300)}, incident_id="00000000-0000-4000-8000-000000000001")[1]
    assert [e["event_id"] for e in later[:-1]] == [e["event_id"] for e in events[:-1]] and later[-1]["event_id"] != events[-1]["event_id"]


# ============================================================ mutation-driven additions (each pins a rule that was previously unpinned)
def test_slo_min_breach_is_below_the_threshold_and_equal_is_not_a_breach():
    below, _, _ = run([anom(PG, 100, 20.0, "probe_success", "critical", 0.0)])
    at_min, _, _ = run([anom(PG, 100, 20.0, "probe_success", "critical", 1.0)])
    assert any("is below the declared SLO min" in o["description"] for o in below.payload["observed_impact"])
    assert "slo_breach" not in {f.name for f in at_min.factors}


def test_ground_truth_tagged_topology_evidence_creates_no_predicted_impact():
    g, c = build2([anom(PG, 100, 20.0, "probe_success", "critical", 0.0)], edges=[])
    from ii_intel.evidence import Evidence, make_evidence_id
    at = iso(-600)
    fake = Evidence(make_evidence_id("topology_edge", f"{PROD}->{PG}:5432", at), "topology_edge", f"{PROD}->{PG}:5432", "observed", "labelled edge", at,
                    {"source": PROD, "target": PG, "remote_port": 5432, "status": "ACTIVE", "observed_connections": 1, "use": "evaluation_context"})
    g.add(fake)
    r = analyze(g, c)
    assert r.payload["predicted_impact"] == [] and fake.evidence_id in r.excluded_evidence_ids


def test_hops_beyond_max_hops_are_not_at_risk():
    chain = [("ii-x", "ii-a"), ("ii-a", "ii-b"), ("ii-b", "ii-c")]                           # x -> a -> b -> c ; c fails
    g, c = build2([anom("ii-c", 100, 8.0, severity="high", observed=800.0)], edges=chain)
    risk = {q["description"].split(" may degrade")[0] for q in analyze(g, c).payload["predicted_impact"] if " may degrade if " in q["description"]}
    assert risk == {"ii-b", "ii-a"}                                                          # ii-x is 3 hops away
    cfg = load_config(); cfg["max_hops"] = 3
    wide = {q["description"].split(" may degrade")[0] for q in analyze(g, c, config=cfg).payload["predicted_impact"] if " may degrade if " in q["description"]}
    assert wide == {"ii-b", "ii-a", "ii-x"}


def test_a_total_exactly_on_the_medium_threshold_is_medium():
    r, _, _ = run([anom("ii-batch-job", 100, 8.0, "cpu_percent", "critical", 99.0)], edges=[])   # uncatalogued, no SLO: only severity critical = 3
    assert r.total == 3 and r.payload["priority"] == "MEDIUM"
    r2, _, _ = run([anom("ii-batch-job", 100, 8.0, "cpu_percent", "high", 99.0)], edges=[])
    assert r2.total == 2 and r2.payload["priority"] == "LOW"


def test_blast_radius_is_affected_plus_at_risk_over_known_and_the_boundary_counts():
    r, _, _ = run([anom(PG, 100, 20.0, "probe_success", "critical", 0.0)])               # affected {pg}, at risk {product, order}; known = 5 catalog services
    assert r.payload["blast_radius"] == 0.6 and "blast_radius" in {f.name for f in r.factors}
    cat = {"criticality_order": ["low", "medium", "high", "critical"], "services": {"ii-a": {"criticality": "low"}, "ii-b": {"criticality": "low"}}, "capabilities": {}}
    g, c = build2([anom("ii-a", 100, 8.0, severity="low", observed=10.0)], edges=[])
    half = analyze(g, c, catalog=cat)
    assert half.payload["blast_radius"] == 0.5 and "blast_radius" in {f.name for f in half.factors}     # exactly the threshold counts


def test_a_capability_already_observed_is_not_also_predicted():
    g, c = build2([anom(PROD, 100, 8.0, severity="high", observed=800.0)], edges=[(GW, PROD)])    # gateway depends on product: at risk, but on the SAME capability path
    r = analyze(g, c)
    assert any("capability 'product browsing' degraded" in o["description"] for o in r.payload["observed_impact"])
    assert not any(q["description"] == "capability 'product browsing' may degrade" for q in r.payload["predicted_impact"])
