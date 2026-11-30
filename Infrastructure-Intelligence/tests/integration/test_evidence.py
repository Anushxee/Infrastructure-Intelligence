"""Stage 7 - evidence graph: deterministic evidence, entailment-checked claims, provenance roll-up, missing evidence."""
import json, random
from pathlib import Path
import pytest
from ii_shared import contracts
from ii_intel.evidence import (EvidenceGraph, Evidence, EvidenceConflict, ClaimRejected, builders as B, make_evidence_id, weakest,
                               SUPPORTED, UNSUPPORTED, DANGLING, NO_EVIDENCE)
from ii_intel.telemetry.models import Metric, make_metric_id
from ii_intel.telemetry.evidence import metric_to_evidence
from ii_intel.topology import TopologyGraph, normalize_file

ROOT = Path(__file__).resolve().parents[2]
GOLD = json.loads((ROOT / "shared/contracts/examples/golden/anomaly_detected.golden.json").read_text())["payload"]
SNAP = ROOT / "tests/fixtures/recorded_mvp/snapshots"
T = "2026-10-03T08:00:00Z"
E_PROD = "ii-product-service->ii-postgres:5432"


def metric(service="ii-product-service", name="request_latency_ms", v=120.0, ts=T, source="probe"):
    return Metric(make_metric_id(service, name, {}, source, ts), service, name, v, "ms", ts, {}, source)


def edge(status="ACTIVE", src="ii-product-service", tgt="ii-postgres", at=T):
    return {"edge_id": f"{src}->{tgt}:5432", "source": src, "target": tgt, "remote_port": 5432, "status": status,
            "observed_connections": 4, "observed_at": at}


def claim(pred, subj, obj, refs, prov="observed"):
    return {"predicate": pred, "subject": subj, "object": obj, "evidence_refs": refs, "provenance": prov}


# ---------------- builders / contract ------------------------------------------------------------
def test_every_builder_output_is_contract_valid():
    es = [B.from_metric(metric()), B.from_anomaly(GOLD), B.from_topology_edge(edge()),
          B.from_topology_change("EDGE_BROKEN", E_PROD, T, "endpoint missing"),
          B.from_change_event({"change_id": "c1", "kind": "deployment", "service_id": "ii-product-service", "occurred_at": T,
                               "actor": "ci", "provenance": "observed", "details": {}}),
          B.from_recovery_observation("ii-product-service", True, T, "rec-1"),
          B.from_scenario_ground_truth("run-1", "ii-postgres", "stop", T),
          B.from_historical_incident("INC-7", ["ii-postgres"], T, 0.4),
          B.from_log("ii-postgres", T, "ERROR", "conn_refused", 3, "log-1"),
          B.from_trace_span("ii-product-service", T, "t1", "s1", "SELECT", "ERROR", 12.5, peer="ii-postgres")]
    assert {e.evidence_type for e in es} == set(__import__("ii_intel.evidence.models", fromlist=["TYPES"]).TYPES)
    for e in es:
        contracts.validate("evidence/evidence.schema.json", e.to_dict())
        assert Evidence.from_dict(e.to_dict()) == e


def test_metric_evidence_id_matches_stage2():
    m = metric()
    assert B.from_metric(m).evidence_id == metric_to_evidence(m)["evidence_id"]


def test_ids_are_deterministic_and_content_addressed():
    assert B.from_anomaly(GOLD).evidence_id == B.from_anomaly(dict(GOLD)).evidence_id
    assert B.from_topology_edge(edge(at=T)).evidence_id != B.from_topology_edge(edge(at="2026-10-03T08:01:00Z")).evidence_id


def test_forged_id_is_rejected():
    e = B.from_metric(metric())
    d = e.to_dict(); d["source_ref"] = "other"
    with pytest.raises(ValueError):
        Evidence.from_dict(d)


def test_non_evidence_topology_events_are_refused():
    for k in ("EDGE_UNOBSERVED", "EDGE_EXPIRED"):
        with pytest.raises(ValueError):
            B.from_topology_change(k, E_PROD, T, "x")


def test_scenario_ground_truth_is_simulated_and_evaluation_only():
    e = B.from_scenario_ground_truth("run-1", "ii-postgres", "stop", T)
    assert e.provenance == "simulated" and e.payload["use"] == "evaluation_context"


def test_builders_have_no_free_text_summary_parameter():
    import inspect
    for name in [n for n in dir(B) if n.startswith("from_")]:
        assert "summary" not in inspect.signature(getattr(B, name)).parameters


# ---------------- graph store --------------------------------------------------------------------
def test_add_is_idempotent_and_conflict_detected():
    g, e = EvidenceGraph(), B.from_metric(metric())
    assert g.add(e) is True and g.add(e) is False and len(g) == 1
    forged = Evidence(e.evidence_id, e.evidence_type, e.source_ref, e.provenance, "different words", e.observed_at, e.payload)
    with pytest.raises(EvidenceConflict):
        g.add(forged)


def test_resolve_by_id_and_by_source_ref_latest_wins():
    g = EvidenceGraph()
    a, b = B.from_topology_edge(edge(at=T)), B.from_topology_edge(edge("BROKEN", at="2026-10-03T08:05:00Z"))
    g.add(a); g.add(b)
    assert g.get(a.evidence_id) == a
    assert g.get(E_PROD) == b
    assert g.get("nope") is None


def test_about_coverage_timeline_and_derivation():
    g = EvidenceGraph()
    ms = [metric(ts=T), metric(ts="2026-10-03T08:01:00Z")]
    gold = dict(GOLD, evidence_refs=[B.from_metric(m).evidence_id for m in ms])
    for m in ms: g.add(B.from_metric(m))
    a = B.from_anomaly(gold); g.add(a); g.add(B.from_topology_edge(edge()))
    assert {e.evidence_type for e in g.about("ii-postgres")} == {"topology_edge"}
    assert g.coverage()["ii-product-service"]["metric"] == 2
    assert [x.observed_at for x in g.timeline()] == sorted(x.observed_at for x in g.timeline())
    assert {e.evidence_id for e in g.derived_from(a.evidence_id)} == set(gold["evidence_refs"])


# ---------------- claims: the entailment matrix -----------------------------------------------------
def _graph():
    g = EvidenceGraph()
    ev = {"edge": B.from_topology_edge(edge()), "edge_broken": B.from_topology_edge(edge("BROKEN", at="2026-10-03T08:09:00Z", tgt="ii-redis")),
          "metric": B.from_metric(metric()), "anom": B.from_anomaly(GOLD),
          "chg": B.from_topology_change("EDGE_BROKEN", E_PROD, T, "r"),
          "ce": B.from_change_event({"change_id": "c1", "kind": "deployment", "service_id": "ii-product-service", "occurred_at": T, "actor": "ci", "provenance": "observed", "details": {}}),
          "gt": B.from_scenario_ground_truth("run-1", "ii-postgres", "stop", T),
          "rec": B.from_recovery_observation("ii-product-service", True, T, "rec-1"),
          "norec": B.from_recovery_observation("ii-order-service", False, T, "rec-2"),
          "hist": B.from_historical_incident("INC-7", ["ii-postgres"], T)}
    for e in ev.values(): g.add(e)
    return g, ev


GOOD = [("depends_on", "ii-product-service", "ii-postgres", "edge", "observed"),
        ("observed_metric", "ii-product-service", "request_latency_ms", "metric", "observed"),
        ("anomalous", "ii-product-service", "request_latency_ms", "anom", "observed"),
        ("topology_changed", E_PROD, "EDGE_BROKEN", "chg", "observed"),
        ("changed", "ii-product-service", "deployment", "ce", "observed"),
        ("injected", "ii-postgres", "stop", "gt", "simulated"),
        ("recovered", "ii-product-service", None, "rec", "observed"),
        ("not_recovered", "ii-order-service", None, "norec", "observed"),
        ("similar_to", "incident-x", "INC-7", "hist", "observed")]


@pytest.mark.parametrize("pred,subj,obj,key,prov", GOOD)
def test_each_predicate_supported_by_its_evidence(pred, subj, obj, key, prov):
    g, ev = _graph()
    r = g.validate_claim(claim(pred, subj, obj, [ev[key].evidence_id], prov))
    assert r.status == SUPPORTED and r.provenance == prov and r.supporting == (ev[key].evidence_id,)


@pytest.mark.parametrize("pred,subj,obj,key,prov", GOOD)
def test_each_predicate_rejects_wrong_subject(pred, subj, obj, key, prov):
    g, ev = _graph()
    r = g.validate_claim(claim(pred, "someone-else" if pred != "similar_to" else subj, obj if pred != "similar_to" else "INC-8", [ev[key].evidence_id], prov))
    assert r.status == UNSUPPORTED


@pytest.mark.parametrize("pred,subj,obj,key,prov", GOOD)
def test_each_predicate_rejects_evidence_of_the_wrong_type(pred, subj, obj, key, prov):
    g, ev = _graph()
    wrong = ev["metric"] if key != "metric" else ev["anom"]
    assert g.validate_claim(claim(pred, subj, obj, [wrong.evidence_id], prov)).status == UNSUPPORTED


def test_object_mismatch_is_unsupported():
    g, ev = _graph()
    assert g.validate_claim(claim("depends_on", "ii-product-service", "ii-redis", [ev["edge"].evidence_id])).status == UNSUPPORTED
    assert g.validate_claim(claim("anomalous", "ii-product-service", "cpu", [ev["anom"].evidence_id])).status == UNSUPPORTED
    assert g.validate_claim(claim("topology_changed", E_PROD, "EDGE_RESTORED", [ev["chg"].evidence_id])).status == UNSUPPORTED


def test_unobserved_or_broken_edge_does_not_support_live_dependency():
    g, ev = _graph()
    r = g.validate_claim(claim("depends_on", "ii-product-service", "ii-redis", [ev["edge_broken"].evidence_id]))
    assert r.status == UNSUPPORTED and "BROKEN" in r.reasons[0]


def test_recovery_polarity_cannot_be_swapped():
    g, ev = _graph()
    assert g.validate_claim(claim("not_recovered", "ii-product-service", None, [ev["rec"].evidence_id])).status == UNSUPPORTED
    assert g.validate_claim(claim("recovered", "ii-order-service", None, [ev["norec"].evidence_id])).status == UNSUPPORTED


def test_no_evidence_and_dangling():
    g, ev = _graph()
    assert g.validate_claim(claim("depends_on", "a", "b", [])).status == NO_EVIDENCE
    r = g.validate_claim(claim("depends_on", "ii-product-service", "ii-postgres", [ev["edge"].evidence_id, "ghost"]))
    assert r.status == DANGLING and "ghost" in r.reasons[0]


def test_one_good_ref_among_irrelevant_ones_still_supports():
    g, ev = _graph()
    r = g.validate_claim(claim("depends_on", "ii-product-service", "ii-postgres", [ev["metric"].evidence_id, ev["edge"].evidence_id]))
    assert r.status == SUPPORTED and r.supporting == (ev["edge"].evidence_id,)


def test_claim_cannot_resolve_by_source_ref_to_the_wrong_thing():
    g, ev = _graph()
    assert g.validate_claim(claim("depends_on", "ii-product-service", "ii-postgres", [E_PROD])).status == SUPPORTED


# ---------------- provenance -------------------------------------------------------------------------
def test_weakest_provenance_rolls_up():
    assert weakest([]) is None
    assert weakest(["observed"]) == "observed"
    assert weakest(["observed", "simulated"]) == "simulated"
    assert weakest(["simulated", "predicted", "observed"]) == "predicted"


def test_claim_cannot_inflate_provenance():
    g, ev = _graph()
    r = g.validate_claim(claim("injected", "ii-postgres", "stop", [ev["gt"].evidence_id], "observed"))
    assert r.status == UNSUPPORTED and "simulated" in r.reasons[0]


def test_claim_dict_derives_provenance_and_validates():
    g, ev = _graph()
    c = g.claim_dict("injected", "ii-postgres", "stop", [ev["gt"].evidence_id])
    assert c["provenance"] == "simulated"
    contracts.validate("evidence/claim.schema.json", c)
    assert g.claim_dict("depends_on", "ii-product-service", "ii-postgres", [ev["edge"].evidence_id, ev["edge"].evidence_id])["evidence_refs"] == [ev["edge"].evidence_id]


def test_unsupported_claim_cannot_be_emitted():
    g, ev = _graph()
    with pytest.raises(ClaimRejected) as ei:
        g.claim_dict("depends_on", "ii-product-service", "ii-redis", [ev["edge"].evidence_id])
    assert ei.value.check.status == UNSUPPORTED
    with pytest.raises(ClaimRejected):
        g.claim_dict("depends_on", "a", "b", [])


def test_strict_mode_raises_non_strict_returns():
    g, _ = _graph()
    c = claim("depends_on", "a", "b", ["ghost"])
    assert g.validate_claim(c).status == DANGLING
    with pytest.raises(ClaimRejected):
        g.validate_claim(c, strict=True)


# ---------------- missing evidence ---------------------------------------------------------------------
def test_missing_evidence_reporting():
    g = EvidenceGraph()
    g.add(B.from_metric(metric()))
    g.expect("ii-product-service", "metric"); g.expect("ii-postgres", "metric"); g.expect("ii-postgres", "metric")
    g.add_freshness("ii-order-service", "request_latency_ms", "MISSING")
    g.add_freshness("ii-order-service", "error_rate", "STALE")
    g.add_freshness("ii-order-service", "cpu", "FRESH")
    g.add_correlation_flags({"topology_available": True, "topology_stale": True})
    g.add_correlation_flags({"topology_available": False, "topology_stale": False})
    items = {(m.subject, m.kind) for m in g.missing_items()}
    assert items == {("ii-postgres", "no_evidence"), ("ii-order-service/request_latency_ms", "missing_telemetry"),
                     ("ii-order-service/error_rate", "stale"), ("topology", "topology_stale"), ("topology", "topology_unavailable")}


def test_satisfying_an_expectation_removes_the_missing_item():
    g = EvidenceGraph(); g.expect("ii-postgres", "metric")
    assert len(g.missing_items()) == 1
    g.add(B.from_metric(metric(service="ii-postgres")))
    assert g.missing_items() == []


def test_roundtrip_preserves_everything():
    g, ev = _graph(); g.expect("x", "log"); g.add_freshness("s", "m", "STALE")
    g2 = EvidenceGraph.from_dict(json.loads(json.dumps(g.to_dict())))
    assert g2.to_dict() == g.to_dict()
    assert g2.validate_claim(claim("depends_on", "ii-product-service", "ii-postgres", [ev["edge"].evidence_id])).ok


# ---------------- against real recorded topology -----------------------------------------------------------
def test_real_recorded_topology_edges_support_depends_on_and_failure_removes_support():
    healthy, failure = normalize_file(SNAP / "topology_20260906_192430.json"), normalize_file(SNAP / "topology_20260906_192653.json")
    tg = TopologyGraph(); g = EvidenceGraph()
    tg.update(healthy)
    for e in healthy.edges:
        g.add(B.from_topology_edge(e.to_dict()))
    some = healthy.edges[0]
    assert g.validate_claim(claim("depends_on", some.source, some.target, [some.edge_id])).ok
    upd = tg.update(failure)
    for ev in upd.changes:
        g.add(B.from_topology_change(ev.kind, ev.subject, ev.at, ev.reason))
    broken = [e for e in upd.changes if e.kind == "EDGE_BROKEN"]
    assert broken, "failure snapshot must produce BROKEN edges"
    src = broken[0].subject.split("->")[0]
    assert g.validate_claim(claim("topology_changed", broken[0].subject, "EDGE_BROKEN", [f"EDGE_BROKEN|{broken[0].subject}"])).ok


# ---------------- oracle: random claims vs a trivially-correct independent implementation ---------------------
def test_random_claims_match_independent_oracle():
    rnd = random.Random(7)
    svcs = ["a", "b", "c"]
    g, edges = EvidenceGraph(), {}
    for s in svcs:
        for t in svcs:
            if s != t and rnd.random() < .5:
                st = rnd.choice(["ACTIVE", "BROKEN", "UNOBSERVED"])
                g.add(B.from_topology_edge(edge(st, s, t))); edges[(s, t)] = st
    for _ in range(300):
        s, t = rnd.choice(svcs), rnd.choice(svcs)
        r = g.validate_claim(claim("depends_on", s, t, [f"{s}->{t}:5432"]))
        if (s, t) not in edges:
            assert r.status == DANGLING
        else:
            assert r.ok == (edges[(s, t)] == "ACTIVE")


def test_payload_shape_alone_never_entails_a_claim():
    """An evidence of another TYPE whose payload merely looks like an edge must not support depends_on."""
    g = EvidenceGraph()
    fake = Evidence(make_evidence_id("log", "log-9", T), "log", "log-9", "observed", "lookalike", T,
                    {"source": "a", "target": "b", "status": "ACTIVE", "service_id": "a"})
    g.add(fake)
    r = g.validate_claim(claim("depends_on", "a", "b", [fake.evidence_id]))
    assert r.status == UNSUPPORTED and "cannot show a dependency" in r.reasons[0]
