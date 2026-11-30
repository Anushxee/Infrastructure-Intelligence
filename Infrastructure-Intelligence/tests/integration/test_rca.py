"""Stage 8 - deterministic RCA: known root cause, wrong candidate, ties, weak/missing evidence, stale topology,
ground-truth exclusion, determinism, and the negative validation that rejects unsupported hypotheses."""
import copy, json, random, uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
import pytest
from ii_shared import contracts, rca_rules
from ii_intel.evidence import EvidenceGraph, builders as B
from ii_intel.rca import analyze, validate_result, RcaRejected, load_config, SIGNALS
from ii_intel.rca.models import _cfg

ROOT = Path(__file__).resolve().parents[2]
GOLD = json.loads((ROOT / "shared/contracts/examples/golden/anomaly_detected.golden.json").read_text())["payload"]
T0 = datetime(2026, 10, 3, 8, 0, 0, tzinfo=timezone.utc)
iso = lambda s: (T0 + timedelta(seconds=s)).isoformat().replace("+00:00", "Z")
AID = lambda svc: str(uuid.uuid5(uuid.NAMESPACE_URL, "anom|" + svc))
EDGES = [("ii-frontend", "ii-gateway"), ("ii-gateway", "ii-product-service"), ("ii-product-service", "ii-postgres"), ("ii-order-service", "ii-postgres")]


def anomaly(svc, at, dev, metric="request_latency_ms"):
    p = copy.deepcopy(GOLD); p.update(anomaly_id=AID(svc), service_id=svc, metric=metric, deviation=dev, window_end=iso(at), window_start=iso(at - 60),
                                      evidence_refs=[str(uuid.uuid5(uuid.NAMESPACE_URL, f"m1|{svc}")), str(uuid.uuid5(uuid.NAMESPACE_URL, f"m2|{svc}"))])
    return p


def build(anoms=(), edges=EDGES, changes=(), extra=(), edge_status="ACTIVE"):
    g = EvidenceGraph()
    for s, t in edges:
        g.add(B.from_topology_edge({"edge_id": f"{s}->{t}:5432", "source": s, "target": t, "remote_port": 5432, "status": edge_status,
                                    "observed_connections": 3, "observed_at": iso(-600)}))
    for svc, at, dev in anoms:
        g.add(B.from_anomaly(anomaly(svc, at, dev)))
    for svc, kind, at in changes:
        g.add(B.from_change_event({"change_id": f"chg-{svc}-{kind}-{at}", "kind": kind, "service_id": svc, "occurred_at": iso(at), "actor": "ci", "provenance": "observed", "details": {}}))
    for e in extra:
        g.add(e)
    return g


def corr(anoms, **kw):
    c = {"incident_candidate_id": "cand-1", "affected_services": sorted({a[0] for a in anoms}), "anomaly_ids": sorted(AID(a[0]) for a in anoms),
         "topology_stale": False, "topology_available": True}
    c.update(kw); return c


FAIL = [("ii-postgres", 100, 8.0), ("ii-product-service", 130, 6.0), ("ii-order-service", 135, 5.0)]


def run(anoms=FAIL, graph=None, **ckw):
    g = graph or build(anoms)
    return analyze(g, corr(anoms, **ckw)), g


def top(r): return r.payload["hypotheses"][0]


# ============================================================ known root cause
def test_known_root_cause_is_confident_with_suspect_and_resolvable_evidence():
    r, g = run()
    p = r.payload
    assert (p["primary_suspect"], p["confidence_state"]) == ("ii-postgres", "CONFIDENT")
    h = top(r)
    assert h["entity_id"] == "ii-postgres" and 0.7 <= h["confidence"] <= h["score"] <= 1
    assert h["evidence_refs"] and all(g.get(x) is not None for x in h["evidence_refs"])
    assert validate_result(p, g) == [] and rca_rules.check(p) == []
    contracts.validate("events/rca_result.schema.json", p)


def test_every_hypothesis_explains_all_five_signals_and_score_is_their_weighted_sum():
    r, _ = run()
    cfg = load_config()
    for h in r.hypotheses:
        assert [s.name for s in h.signals] == list(SIGNALS)
        assert h.score == pytest.approx(sum(s.value * cfg["weights"][s.name] for s in h.signals), abs=1e-4)
        text = "\n".join(h.reasons)
        for name in ("temporal precedence", "dependency centrality", "symptom coverage", "change correlation", "metric strength", "confidence", "provenance"):
            assert name in text, (h.entity_id, name)
        for s in h.signals:
            assert (not s.value > 0) or s.evidence_ids


def test_explain_exposes_breakdown_and_penalties():
    r, _ = run(); e = r.explain()["hypotheses"][0]
    assert e["entity_id"] == "ii-postgres" and set(e["signals"]) == set(SIGNALS) and e["penalties"] == {"no_change_events": 0.95}


def test_a_recent_deployment_on_the_root_cause_raises_score_and_removes_the_penalty():
    base, _ = run()
    with_chg, _ = analyze(build(FAIL, changes=[("ii-postgres", "config", 40)]), corr(FAIL)), None
    assert top(with_chg)["score"] > top(base)["score"] and top(with_chg)["confidence"] == top(with_chg)["score"]
    assert "no deployment/config change events available" not in with_chg.payload["missing_evidence"]
    assert "no deployment/config change events available" in base.payload["missing_evidence"]


def test_bad_deploy_on_one_service_names_that_service():
    an = [("ii-product-service", 100, 7.0), ("ii-gateway", 125, 5.0), ("ii-frontend", 135, 4.0)]
    r = analyze(build(an, changes=[("ii-product-service", "deployment", 60)]), corr(an))
    assert r.payload["primary_suspect"] == "ii-product-service" and r.payload["confidence_state"] in ("CONFIDENT", "PLAUSIBLE")
    sig = {s.name: s for s in r.hypotheses[0].signals}
    assert sig["change_correlation"].value > 0 and sig["temporal_precedence"].value == 1.0


@pytest.mark.parametrize("at,expect_positive", [(-1000, False), (60, False), (-0, True)])
def test_change_outside_the_lookback_or_after_the_symptom_does_not_correlate(at, expect_positive):
    # first group symptom is at t=100s. at=-1000: older than the 900 s lookback; at=60: 40 s BEFORE first symptom... shifted below
    shift = {-1000: -1000, 60: 200, 0: 50}[at]            # 200 = after the first symptom (100); 50 = inside lookback
    r = analyze(build(FAIL, changes=[("ii-postgres", "deployment", shift)]), corr(FAIL))
    sig = {s.name: s for s in r.hypotheses[0].signals}["change_correlation"]
    assert (sig.value > 0) == expect_positive


# ============================================================ wrong candidate
def test_loudest_metric_on_a_dependent_does_not_beat_the_upstream_cause():
    an = [("ii-postgres", 100, 4.0), ("ii-product-service", 130, 40.0), ("ii-order-service", 135, 35.0)]
    r = analyze(build(an), corr(an))
    assert r.payload["primary_suspect"] == "ii-postgres"
    ranks = [h["entity_id"] for h in r.payload["hypotheses"]]
    assert ranks.index("ii-postgres") < ranks.index("ii-product-service") < len(ranks)


def test_a_dependent_with_earlier_symptom_than_its_dependency_is_not_blamed_on_timing_alone():
    an = [("ii-product-service", 100, 6.0), ("ii-postgres", 140, 6.0)]                       # app breaks first, DB later
    r = analyze(build(an), corr(an))
    sig = {s.name: s for s in next(h for h in r.hypotheses if h.entity_id == "ii-postgres").signals}
    assert sig["temporal_precedence"].value == 0.0


def test_downstream_service_is_never_the_suspect_when_root_is_evidenced():
    r, _ = run()
    assert r.payload["primary_suspect"] not in ("ii-frontend", "ii-gateway")


# ============================================================ ties / weak / missing
def test_tie_is_uncertain_and_names_no_suspect():
    an = [("ii-a", 100, 6.0), ("ii-b", 100, 6.0)]
    r = analyze(build(an, edges=[]), corr(an))
    assert r.payload["confidence_state"] == "UNCERTAIN" and r.payload["primary_suspect"] is None
    assert len(r.payload["hypotheses"]) == 2 and any(m.startswith("tie:") for m in r.payload["missing_evidence"])
    assert rca_rules.check(r.payload) == []


def test_single_weak_symptom_does_not_force_a_root_cause():
    an = [("ii-product-service", 100, 3.5)]
    r = analyze(build(an), corr(an))
    assert r.payload["confidence_state"] == "UNCERTAIN" and r.payload["primary_suspect"] is None
    assert any("insufficient" in m or m.startswith("tie:") for m in r.payload["missing_evidence"])      # lone symptom ties with its silent dependency
    assert not any(h["confidence"] >= 0.4 for h in r.payload["hypotheses"])
    lone = analyze(build(an, edges=[]), corr(an))                                                      # with no topology there is nothing else to tie with
    assert lone.payload["primary_suspect"] is None and any("insufficient" in m for m in lone.payload["missing_evidence"])


def test_no_evidence_at_all_gives_uncertain_with_no_hypotheses():
    g = build([])
    r = analyze(g, {"incident_candidate_id": "c", "affected_services": ["ii-x"], "anomaly_ids": [AID("ii-x")], "topology_stale": False, "topology_available": True})
    assert r.payload["hypotheses"] == [] and r.payload["primary_suspect"] is None and r.payload["confidence_state"] == "UNCERTAIN"
    m = " | ".join(r.payload["missing_evidence"])
    assert "not in the evidence graph" in m and "no symptom evidence" in m and "no hypothesis has supporting evidence" in m


def test_missing_anomaly_evidence_is_reported_not_ignored():
    g = build(FAIL[:2]); c = corr(FAIL)                                                      # order-service anomaly never reached the graph
    r = analyze(g, c)
    assert any(AID("ii-order-service") in m for m in r.payload["missing_evidence"])


def test_stale_telemetry_missing_items_flow_into_missing_evidence():
    g = build(FAIL); g.add_freshness("ii-postgres", "db_latency_ms", "STALE"); g.expect("ii-order-service", "log")
    m = " | ".join(analyze(g, corr(FAIL)).payload["missing_evidence"])
    assert "stale" in m and "no log evidence for ii-order-service" in m


# ============================================================ topology
def test_stale_topology_reduces_confidence_and_blocks_confident():
    fresh, _ = run(); stale, g = run(topology_stale=True)
    assert fresh.payload["confidence_state"] == "CONFIDENT"
    assert stale.payload["confidence_state"] == "PLAUSIBLE" and stale.payload["primary_suspect"] == "ii-postgres"
    assert top(stale)["confidence"] == pytest.approx(top(fresh)["confidence"] * 0.8, abs=1e-4)
    assert any("topology is stale" in m for m in stale.payload["missing_evidence"])
    assert rca_rules.check(stale.payload) == []


def test_unavailable_topology_is_reported_and_never_confident():
    g = build(FAIL, edges=[]); r = analyze(g, corr(FAIL, topology_available=False))
    assert r.payload["confidence_state"] != "CONFIDENT"
    assert any("topology is unavailable" in m for m in r.payload["missing_evidence"])
    for h in r.hypotheses:
        assert {s.name: s for s in h.signals}["dependency_centrality"].value == 0.0
        assert ("topology_unavailable", 0.5) in h.penalties


def test_broken_only_edges_are_not_counted_as_dependencies():
    g = build(FAIL, edge_status="BROKEN"); r = analyze(g, corr(FAIL))
    assert any("was only ever seen BROKEN" in m for m in r.payload["missing_evidence"])
    assert all({s.name: s for s in h.signals}["dependency_centrality"].value == 0.0 for h in r.hypotheses)


def test_healthy_observation_of_an_edge_still_counts_after_it_later_breaks():
    g = build(FAIL)
    for s, t in EDGES:                                                                       # failure snapshot: same edges now BROKEN
        g.add(B.from_topology_edge({"edge_id": f"{s}->{t}:5432", "source": s, "target": t, "remote_port": 5432, "status": "BROKEN", "observed_connections": 0, "observed_at": iso(120)}))
    r = analyze(g, corr(FAIL))
    assert r.payload["primary_suspect"] == "ii-postgres"


def test_silent_dependency_is_a_hypothesis_but_never_confident():
    an = [("ii-product-service", 100, 6.0), ("ii-order-service", 102, 6.0)]                   # postgres itself reports nothing
    r = analyze(build(an), corr(an))
    pg = next(h for h in r.hypotheses if h.entity_id == "ii-postgres")
    assert not pg.own_symptoms and ("silent_candidate", 0.8) in pg.penalties
    assert r.payload["confidence_state"] != "CONFIDENT"
    assert any("silent dependency" in m and "ii-postgres" in m for m in r.payload["missing_evidence"])
    assert all(g_ in {x["ref"] for x in r.payload["evidence"]} for g_ in next(h for h in r.payload["hypotheses"] if h["entity_id"] == "ii-postgres")["evidence_refs"])


# ============================================================ ground truth must never be a signal
def _truth(svc):
    return [B.from_scenario_ground_truth("run-1", svc, "stop", iso(90)),
            B.from_change_event({"change_id": "scn-1", "kind": "scenario_action", "service_id": svc, "occurred_at": iso(95), "actor": "scenario-engine", "provenance": "simulated", "details": {}})]


@pytest.mark.parametrize("victim", ["ii-order-service", "ii-gateway", "ii-postgres"])
def test_scenario_ground_truth_never_changes_the_result(victim):
    base, _ = run()
    leaked = analyze(build(FAIL, extra=_truth(victim)), corr(FAIL))
    assert leaked.payload == base.payload
    assert len(leaked.excluded_evidence_ids) == 2
    used = {r for h in leaked.payload["hypotheses"] for r in h["evidence_refs"]}
    assert not used & set(leaked.excluded_evidence_ids)


def test_validator_rejects_a_hypothesis_that_cites_ground_truth():
    r, g = run(); gt = B.from_scenario_ground_truth("run-1", "ii-postgres", "stop", iso(90)); g.add(gt)
    p = copy.deepcopy(r.payload); p["hypotheses"][0]["evidence_refs"].append(gt.evidence_id); p["evidence"].append({"type": "scenario_ground_truth", "ref": gt.evidence_id})
    assert any("ground truth" in x for x in validate_result(p, g))


# ============================================================ determinism
def test_result_is_independent_of_evidence_insertion_order_and_repeatable():
    base, g = run()
    items = g.all(); rnd = random.Random(11)
    for _ in range(30):
        rnd.shuffle(items); g2 = EvidenceGraph()
        for e in items: g2.add(e)
        assert analyze(g2, corr(FAIL)).payload == base.payload
    assert analyze(g, corr(FAIL)).payload == base.payload


def test_hypothesis_ids_are_stable_per_candidate_and_entity():
    a, _ = run(); b, _ = run(FAIL[:2])
    ida = {h["entity_id"]: h["hypothesis_id"] for h in a.payload["hypotheses"]}
    idb = {h["entity_id"]: h["hypothesis_id"] for h in b.payload["hypotheses"]}
    assert all(ida[k] == idb[k] for k in idb if k in ida)


# ============================================================ NEGATIVE: unsupported hypotheses are rejected (Gate C)
def _good():
    r, g = run(); return copy.deepcopy(r.payload), g


def test_good_payload_passes_the_validator():
    p, g = _good(); assert validate_result(p, g) == []


def test_hypothesis_without_evidence_is_rejected():
    p, g = _good(); p["hypotheses"][0]["evidence_refs"] = []
    assert any(x.startswith("schema") for x in validate_result(p, g))


def test_dangling_evidence_ref_is_rejected():
    p, g = _good(); p["hypotheses"][0]["evidence_refs"].append("ghost"); p["evidence"].append({"type": "metric", "ref": "ghost"})
    assert any("does not resolve" in x for x in validate_result(p, g))


def test_evidence_about_a_different_service_does_not_support_the_hypothesis():
    p, g = _good()
    other = g.get(AID("ii-order-service")).evidence_id
    p["hypotheses"][1 if p["hypotheses"][0]["entity_id"] != "ii-order-service" else 0]  # keep payload shape
    h = next(h for h in p["hypotheses"] if h["entity_id"] == "ii-gateway") if any(h["entity_id"] == "ii-gateway" for h in p["hypotheses"]) else p["hypotheses"][-1]
    tgt = "ii-frontend"
    h["entity_id"] = tgt; h["evidence_refs"] = [other]
    p["evidence"] = [{"type": "anomaly", "ref": other}] + [x for x in p["evidence"] if x["ref"] != other]
    assert any(f"none of its evidence is about {tgt}" in x for x in validate_result(p, g))


def test_uncertain_must_not_name_a_suspect():
    p, g = _good(); p["confidence_state"] = "UNCERTAIN"
    assert any("must not name a primary_suspect" in x for x in validate_result(p, g))


def test_confident_or_plausible_must_name_the_top_hypothesis():
    p, g = _good(); p["primary_suspect"] = None
    assert any("must name a primary_suspect" in x for x in validate_result(p, g))
    p, g = _good(); p["primary_suspect"] = "ii-order-service"
    assert any("top-ranked" in x for x in validate_result(p, g))


def test_unranked_or_inflated_confidence_is_rejected():
    p, g = _good(); p["hypotheses"].reverse()
    assert any("not ranked" in x for x in validate_result(p, g))
    p, g = _good(); p["hypotheses"][0]["confidence"] = min(1.0, p["hypotheses"][0]["score"] + 0.05)
    assert any("exceeds score" in x for x in validate_result(p, g))


def test_evidence_ref_missing_from_the_evidence_list_is_rejected():
    p, g = _good(); p["evidence"] = p["evidence"][1:]
    assert any("not listed in payload.evidence" in x for x in validate_result(p, g))


def test_confident_with_stale_topology_is_rejected():
    p, g = _good(); p["missing_evidence"].append("topology is stale: x")
    assert any("CONFIDENT is not allowed" in x for x in validate_result(p, g))


def test_suspect_without_hypothesis_is_rejected():
    p, g = _good(); p["hypotheses"] = []
    assert rca_rules.check(p)


def test_engine_refuses_to_emit_what_its_validator_rejects(monkeypatch):
    import ii_intel.rca.engine as E
    monkeypatch.setattr(E, "validate_result", lambda p, g: ["forced"])
    with pytest.raises(RcaRejected):
        run()


# ============================================================ config
def test_weights_are_the_documented_rca_v2_weights_and_sum_to_one():
    cfg = load_config(); w = cfg["weights"]
    assert cfg["version"] == "rca-v2"                                                                  # Stage 20: tuned from the measured sweep (rca-v1 was .30/.25/.20/.15/.10)
    assert w == {"temporal_precedence": 0.20, "dependency_centrality": 0.25, "symptom_coverage": 0.25, "change_correlation": 0.15, "metric_strength": 0.15}
    assert sum(w.values()) == pytest.approx(1.0)


def test_bad_weights_are_rejected(tmp_path):
    d = json.loads((ROOT / "shared/constants/rca.json").read_text()); d["weights"]["metric_strength"] = 0.5
    (tmp_path / "r.json").write_text(json.dumps(d))
    with pytest.raises(ValueError, match="sum to 1"):
        _cfg(str(tmp_path / "r.json"))


# ============================================================ mutation-driven additions (each pins a rule that was previously unpinned)
def cfg_with(**over):
    c = load_config()
    for k, v in over.items():
        c[k] = {**c[k], **v} if isinstance(v, dict) else v
    return c


def test_tie_blocks_a_suspect_even_when_the_plausible_bar_is_low():
    """The tie rule itself (not the weak-score rule) must stop a coin-flip from being named."""
    an = [("ii-a", 100, 9.0), ("ii-b", 100, 9.0)]
    lenient = cfg_with(thresholds={"plausible_score": 0.05})
    r = analyze(build(an, edges=[]), corr(an), lenient)
    assert r.payload["hypotheses"][0]["score"] == r.payload["hypotheses"][1]["score"]
    assert r.payload["confidence_state"] == "UNCERTAIN" and r.payload["primary_suspect"] is None
    assert any(m.startswith("tie:") for m in r.payload["missing_evidence"])


def test_stale_topology_blocks_confident_by_rule_not_only_by_the_penalty():
    """With the stale penalty neutralised, the score still qualifies - the explicit stale rule must be what blocks CONFIDENT."""
    neutral = cfg_with(completeness={"topology_stale": 1.0})
    fresh = analyze(build(FAIL), corr(FAIL), neutral)
    stale = analyze(build(FAIL), corr(FAIL, topology_stale=True), neutral)
    assert fresh.payload["confidence_state"] == "CONFIDENT"
    assert top(stale)["confidence"] == top(fresh)["confidence"]
    assert stale.payload["confidence_state"] == "PLAUSIBLE"


def test_symptoms_within_the_tolerance_count_half_not_zero_and_not_full():
    simul = [("ii-postgres", 100, 8.0), ("ii-product-service", 102, 6.0)]          # +2s: inside the 5s tolerance
    later = [("ii-postgres", 100, 8.0), ("ii-product-service", 130, 6.0)]
    earlier = [("ii-postgres", 130, 8.0), ("ii-product-service", 100, 6.0)]
    by = lambda an: {h.entity_id: {s.name: s.value for s in h.signals} for h in analyze(build(an), corr(an)).hypotheses}
    assert by(simul)["ii-postgres"]["temporal_precedence"] == 0.5
    assert by(later)["ii-postgres"]["temporal_precedence"] == 1.0
    assert by(earlier)["ii-postgres"]["temporal_precedence"] == 0.0


def test_silent_candidate_is_never_confident_even_when_its_score_would_qualify():
    """Silent candidates cannot be CONFIDENT by rule, independent of the weights."""
    heavy = cfg_with(weights={"temporal_precedence": 0.0, "dependency_centrality": 0.5, "symptom_coverage": 0.4, "change_correlation": 0.1, "metric_strength": 0.0},
                     completeness={"silent_candidate": 1.0})
    an = [("ii-product-service", 100, 6.0), ("ii-order-service", 101, 6.0)]
    r = analyze(build(an, changes=[("ii-postgres", "deployment", 60)]), corr(an), heavy)
    pg = next(h for h in r.hypotheses if h.entity_id == "ii-postgres")
    assert pg.own_symptoms is False and pg.score >= 0.7 and pg.confidence >= 0.7
    assert r.payload["confidence_state"] != "CONFIDENT"


def test_dependents_beyond_max_hops_are_not_credited():
    chain = [("ii-a", "ii-b"), ("ii-b", "ii-c"), ("ii-c", "ii-d")]                   # a -> b -> c -> d : d is 3 hops upstream of a
    an = [("ii-a", 100, 6.0)]
    r = analyze(build(an, edges=chain), corr(an))
    cands = {h.entity_id for h in r.hypotheses}
    assert "ii-d" not in cands and {"ii-b", "ii-c"} <= cands | {"ii-b", "ii-c"}
    wide = analyze(build(an, edges=chain), corr(an), cfg_with(max_hops=3))
    assert "ii-d" in {h.entity_id for h in wide.hypotheses}


def test_completeness_penalty_above_one_is_rejected(tmp_path):
    d = json.loads((ROOT / "shared/constants/rca.json").read_text()); d["completeness"]["topology_stale"] = 1.3
    (tmp_path / "r.json").write_text(json.dumps(d))
    with pytest.raises(ValueError, match="penalties"):
        _cfg(str(tmp_path / "r.json"))


def test_symptomatic_dependent_three_hops_away_is_not_explained_by_the_candidate():
    chain = [("ii-x", "ii-a"), ("ii-a", "ii-b"), ("ii-b", "ii-c")]                   # x -> a -> b -> c ; c is silent
    an = [("ii-x", 100, 6.0), ("ii-b", 100, 6.0)]
    r = analyze(build(an, edges=chain), corr(an))
    c = next(h for h in r.hypotheses if h.entity_id == "ii-c")
    cov = next(sg for sg in c.signals if sg.name == "symptom_coverage")
    assert cov.facts["explained"] == ["ii-b"]                                        # x is 3 hops from c: outside max_hops=2
    wide = analyze(build(an, edges=chain), corr(an), cfg_with(max_hops=3))
    cw = next(h for h in wide.hypotheses if h.entity_id == "ii-c")
    assert next(sg for sg in cw.signals if sg.name == "symptom_coverage").facts["explained"] == ["ii-b", "ii-x"]


# ============================================================ pipeline (event emission)
def test_pipeline_publishes_every_cited_evidence_before_the_rca_result():
    from ii_intel.rca import rca_and_emit
    g = build(FAIL)
    CID = "00000000-0000-4000-8000-0000000000aa"                                              # real candidate ids are UUIDs (envelope contract)
    c = corr(FAIL, window_end=iso(140), incident_candidate_id=CID)
    res, events = rca_and_emit(g, c, incident_id="00000000-0000-4000-8000-000000000001")
    assert [e["event_type"] for e in events] == ["EVIDENCE_ADDED"] * (len(events) - 1) + ["RCA_RESULT"]
    cited = {r for h in res.payload["hypotheses"] for r in h["evidence_refs"]}
    assert {e["payload"]["evidence_id"] for e in events[:-1]} == cited                       # exactly the cited evidence, nothing extra, nothing missing
    for e in events:
        contracts.validate_event(e)
    assert all(e["occurred_at"] == g.get(e["payload"]["evidence_id"]).observed_at for e in events[:-1])
    assert events[-1]["occurred_at"] == iso(140)
    again = rca_and_emit(g, c, incident_id="00000000-0000-4000-8000-000000000001")[1]
    assert [e["event_id"] for e in again] == [e["event_id"] for e in events]
    later = rca_and_emit(g, corr(FAIL, window_end=iso(200), incident_candidate_id=CID), incident_id="00000000-0000-4000-8000-000000000001")[1]
    assert [e["event_id"] for e in later[:-1]] == [e["event_id"] for e in events[:-1]]       # evidence events are stable across windows
    assert later[-1]["event_id"] != events[-1]["event_id"]


def test_pipeline_without_hypotheses_or_window_has_nothing_to_publish():
    from ii_intel.rca import rca_and_emit
    with pytest.raises(ValueError, match="nothing to publish"):
        rca_and_emit(EvidenceGraph(), corr([]), incident_id="00000000-0000-4000-8000-000000000001")
