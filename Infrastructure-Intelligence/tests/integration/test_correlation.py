"""Stage 6 - correlation: grouping, dependency evidence, missing/stale topology, merges, invariants, MVP parity."""
import copy, itertools, json, random, uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
import pytest
from ii_intel import contracts
from ii_intel.correlation import Correlator, Link, build_correlation_event, from_graph_event, load_config
from ii_intel.correlation.models import iso
from ii_intel.topology import TopologyGraph, normalize_file, normalize_snapshot

ROOT = Path(__file__).resolve().parents[2]
SNAP = ROOT / "tests/fixtures/recorded_mvp/snapshots"
BASE = json.loads((ROOT / "shared/contracts/examples/golden/anomaly_detected.golden.json").read_text())["payload"]
T0 = datetime(2026, 10, 3, 8, 10, 0, tzinfo=timezone.utc)
CFG = load_config()
GW, PROD, ORD, PG, REDIS, W, Q, FE = (f"ii-{n}" for n in ("api-gateway", "product-service", "order-service", "postgres", "redis", "worker", "queue", "frontend"))
_n = iter(range(1, 10 ** 6))
aid = lambda: str(uuid.UUID(int=next(_n)))


def mk_graph(edges, extra=(), ts="2026-10-03T08:00:00Z", ttl=900):
    names = sorted({x for e in edges for x in e[:2]} | set(extra))
    nid = {n: f"container:{i:012x}" for i, n in enumerate(names, 1)}
    raw = {"generated_at": ts, "discovery_method": "test", "docker_enrichment_active": True,
           "nodes": [{"id": nid[n], "type": "container", "name": n, "state": "running", "observed_listening_ports": [], "identified_via": "test"} for n in names],
           "edges": [{"source": nid[s], "target": nid[t], "protocol": "tcp", "remote_port": p, "observed_states": ["01"], "observed_connections": 3} for s, t, p in edges]}
    g = TopologyGraph(ttl); g.update(normalize_snapshot(raw)); return g


NIMBUS = [(GW, PROD, 4001), (GW, ORD, 4002), (PROD, PG, 5432), (PROD, REDIS, 6379), (ORD, PG, 5432)]
BRANCHES = [(GW, PROD, 4001), (PROD, PG, 5432), (W, Q, 5672)]


def an(svc, off=0, metric="request_latency_ms", refs=None, a_id=None):
    p = copy.deepcopy(BASE)
    p.update(anomaly_id=a_id or aid(), service_id=svc, metric=metric, window_start=iso(T0 + timedelta(seconds=off - 60)), window_end=iso(T0 + timedelta(seconds=off)),
             evidence_refs=refs or [aid()])
    return p


def feed(c, *anoms):
    return [c.add_anomaly(a) for a in anoms]


def groups(c):
    return [c.result(g) for g in c.candidate_ids()]


def valid(c):
    for r in groups(c):
        contracts.validate_event(build_correlation_event(r))


# ======================================================================== basics
def test_single_anomaly_makes_no_grouping_claim():
    c = Correlator(mk_graph(NIMBUS)); u = c.add_anomaly(an(PROD))
    r = u.result
    assert u.is_new_group and (r["affected_services"], r["related_services"], r["links"], r["evidence_edges"]) == ([PROD], [], [], [])
    assert (r["alert_count_raw"], r["alert_count_grouped"], r["confidence"]) == (1, 1, 1.0); valid(c)


def test_same_service_different_metrics_group_with_anomaly_evidence():
    a1, a2 = an(PROD), an(PROD, 30, "error_rate")
    c = Correlator(mk_graph(NIMBUS)); feed(c, a1, a2)
    [r] = groups(c); [l] = r["links"]
    assert r["alert_count_raw"] == 2 and l["kind"] == "same_service" and set(l["evidence_refs"]) == {a1["anomaly_id"], a2["anomaly_id"]} and r["evidence_edges"] == []
    assert l["strength"] == pytest.approx(0.9 * (1 - 0.5 * 30 / 120))


def test_direct_dependency_chain_api_product_postgres():
    c = Correlator(mk_graph(BRANCHES)); feed(c, an(GW), an(PROD), an(PG))
    [r] = groups(c)
    assert r["affected_services"] == sorted([GW, PROD, PG]) and r["related_services"] == [] and r["alert_count_raw"] == 3 and r["alert_count_grouped"] == 1
    assert {e["edge_id"] for e in r["evidence_edges"]} >= {f"{GW}->{PROD}:4001", f"{PROD}->{PG}:5432"}
    assert all(e["reason"].startswith("direct_dependency") and e["evidence_ref"] == e["edge_id"] for e in r["evidence_edges"] if e["edge_id"].count("->") == 1 and e["reason"].startswith("direct")); valid(c)


def test_redis_db_checkout_cascade_compresses_five_alerts_into_one_incident():
    """The spec's example: Redis degradation -> DB load up -> DB latency up -> checkout latency up == ONE incident."""
    anoms = [an(REDIS, 0, "cache_hit_ratio"), an(PG, 10, "connection_count"), an(PG, 20), an(PROD, 25), an(ORD, 30)]
    c = Correlator(mk_graph(NIMBUS)); feed(c, *anoms)
    [r] = groups(c)
    assert (r["alert_count_raw"], r["alert_count_grouped"]) == (5, 1) and r["affected_services"] == sorted([REDIS, PG, PROD, ORD]) and len(r["anomaly_ids"]) == 5
    assert all(l["evidence_refs"] for l in r["links"]) and r["confidence"] > 0.5 and r["topology_available"] and not r["topology_stale"]; valid(c)


def test_common_dependency_groups_siblings_and_names_the_silent_dependency():
    c = Correlator(mk_graph(NIMBUS)); feed(c, an(PROD), an(ORD))                       # postgres itself raised nothing
    [r] = groups(c)
    assert r["affected_services"] == sorted([ORD, PROD]) and r["related_services"] == [PG]
    assert {l["kind"] for l in r["links"]} == {"common_dependency"} and {e["edge_id"] for e in r["evidence_edges"]} == {f"{PROD}->{PG}:5432", f"{ORD}->{PG}:5432"}
    assert r["links"][0]["strength"] == pytest.approx(0.65)


def test_transitive_dependency_names_the_silent_middle_service():
    c = Correlator(mk_graph(BRANCHES)); feed(c, an(GW), an(PG))
    [r] = groups(c)
    assert r["related_services"] == [PROD] and r["links"][0]["kind"] == "transitive_dependency" and {e["edge_id"] for e in r["evidence_edges"]} == {f"{GW}->{PROD}:4001", f"{PROD}->{PG}:5432"}


def test_common_DEPENDENTS_are_not_linked_two_independent_upstreams_dont_cause_each_other():
    g = mk_graph([("ii-app", "ii-x", 1111), ("ii-app", "ii-y", 2222)])                  # app depends on both x and y
    c = Correlator(g); feed(c, an("ii-x"), an("ii-y"))
    assert len(groups(c)) == 2


# ======================================================================== unrelated / simultaneous
def test_unrelated_branches_stay_separate():
    c = Correlator(mk_graph(BRANCHES, extra=[FE])); feed(c, an(PROD), an(W), an(FE))
    assert sorted(r["affected_services"] for r in groups(c)) == sorted([[FE], [PROD], [W]])


def test_simultaneous_independent_failures_do_not_merge_and_later_symptoms_join_the_right_one():
    c = Correlator(mk_graph(BRANCHES)); feed(c, an(PROD), an(W))
    ids_before = c.candidate_ids(); assert len(ids_before) == 2
    u = c.add_anomaly(an(PG, 5))
    assert not u.is_new_group and u.candidate_id in ids_before
    by = {tuple(r["affected_services"]): r for r in groups(c)}
    assert set(by) == {(PG, PROD), (W,)} and by[(W,)]["alert_count_raw"] == 1 and by[(PG, PROD)]["alert_count_raw"] == 2


# ======================================================================== time
def test_window_boundaries():
    for off, linked in ((CFG["window_s"], True), (CFG["window_s"] + 1, False)):
        c = Correlator(mk_graph(BRANCHES)); feed(c, an(PROD), an(PG, off))
        assert (len(groups(c)) == 1) is linked, off
    c = Correlator(mk_graph(BRANCHES)); feed(c, an(PROD), an(PG, CFG["window_s"]))
    assert groups(c)[0]["links"][0]["strength"] == pytest.approx(0.85 * CFG["temporal_floor"])       # at the edge of the window strength is floored, never zero


def test_a_group_keeps_growing_through_a_chain_of_close_symptoms():
    a, b, d = an(PROD, 0), an(PROD, 100, "error_rate"), an(PROD, 200, "http_5xx_rate")           # a-d are 200s apart: > window, but both link to b
    c = Correlator(mk_graph(BRANCHES)); feed(c, a, b, d)
    [r] = groups(c)
    assert r["alert_count_raw"] == 3 and {(l["from_symptom_id"], l["to_symptom_id"]) for l in r["links"]} == {tuple(sorted((a["anomaly_id"], b["anomaly_id"]))), tuple(sorted((b["anomaly_id"], d["anomaly_id"])))}


# ======================================================================== topology: missing / stale / broken
def test_missing_topology_falls_back_to_same_service_only_and_is_flagged():
    c = Correlator(None); feed(c, an(PROD), an(PROD, 10, "error_rate"), an(PG, 5))
    rs = {tuple(r["affected_services"]): r for r in groups(c)}
    assert set(rs) == {(PROD,), (PG,)} and rs[(PROD,)]["alert_count_raw"] == 2                       # dependent services NOT guessed to be related
    assert all(r["topology_available"] is False and r["topology_stale"] is False and r["evidence_edges"] == [] for r in rs.values()); valid(c)


def test_service_unknown_to_topology_is_flagged_not_crashed():
    c = Correlator(mk_graph(BRANCHES)); feed(c, an(PROD), an("ii-brand-new-service", 5))
    rs = {tuple(r["affected_services"]): r for r in groups(c)}
    assert set(rs) == {(PROD,), ("ii-brand-new-service",)} and rs[("ii-brand-new-service",)]["topology_available"] is False


def test_empty_topology_graph_is_treated_as_unavailable():
    c = Correlator(TopologyGraph()); feed(c, an(PROD))
    assert groups(c)[0]["topology_available"] is False


def test_stale_topology_is_flagged_and_lowers_confidence():
    fresh, old = mk_graph(BRANCHES), mk_graph(BRANCHES, ts="2026-10-03T06:00:00Z")                  # 2h older than the anomalies, ttl 15 min
    rf, rs = [(lambda c: (feed(c, an(PROD), an(PG)), groups(c)[0])[1])(Correlator(g)) for g in (fresh, old)]
    assert rf["topology_stale"] is False and rs["topology_stale"] is True
    assert rs["confidence"] == pytest.approx(rf["confidence"] * CFG["stale_topology_factor"]) and rs["evidence_edges"]      # still explains, but says it may be outdated


def test_expired_edge_marks_result_stale_and_weakens_the_link():
    g = mk_graph(BRANCHES, ttl=60)
    raw = {"generated_at": "2026-10-03T08:09:00Z", "nodes": [{"id": f"container:{i:012x}", "type": "container", "name": n, "state": "running", "observed_listening_ports": [], "identified_via": "t"} for i, n in enumerate(sorted({x for e in BRANCHES for x in e[:2]}), 1)], "edges": []}
    g.update(normalize_snapshot(raw))                                                              # all endpoints up, no edge sampled for > ttl
    assert {e.status.value for e in g.edges.values()} == {"EXPIRED"}
    c = Correlator(g); feed(c, an(PROD), an(PG)); [r] = groups(c)
    assert r["topology_stale"] and "edge EXPIRED" in r["evidence_edges"][0]["reason"] and r["links"][0]["strength"] == pytest.approx(0.85 * 0.7)


def test_broken_edges_still_explain_the_dependency_after_a_failure():
    g = TopologyGraph(); g.update(normalize_file(SNAP / "topology_20260906_192430.json")); g.update(normalize_file(SNAP / "topology_20260906_192653.json"))
    assert {e.status.value for e in g.edges.values()} == {"BROKEN"}
    c = Correlator(g); feed(c, an(PROD), an(PG)); [r] = groups(c)
    assert r["links"][0]["kind"] == "direct_dependency" and "edge BROKEN" in r["evidence_edges"][0]["reason"] and r["links"][0]["strength"] == pytest.approx(0.85 * 0.9)


# ======================================================================== idempotency / order / ids
def test_duplicate_symptom_is_a_noop():
    a = an(PROD); c = Correlator(mk_graph(NIMBUS)); u1 = c.add_anomaly(a); u2 = c.add_anomaly(a)
    assert u2.duplicate and u2.candidate_id == u1.candidate_id and u2.result == u1.result and groups(c)[0]["alert_count_raw"] == 1


def test_partition_is_independent_of_arrival_order():
    rng = random.Random(5); svcs = [GW, PROD, ORD, PG, REDIS]
    anoms = [an(rng.choice(svcs), rng.randint(0, 400), rng.choice(["request_latency_ms", "error_rate"])) for _ in range(14)]
    ref = (lambda c: (feed(c, *sorted(anoms, key=lambda a: a["window_end"])), c.partition())[1])(Correlator(mk_graph(NIMBUS)))
    for seed in range(30):
        sh = anoms[:]; random.Random(seed).shuffle(sh)
        c = Correlator(mk_graph(NIMBUS)); feed(c, *sh)
        assert c.partition() == ref, seed


def test_candidate_id_is_stable_while_the_group_grows_and_deterministic():
    a1, a2 = an(PROD, a_id=aid()), an(PG, 5, a_id=aid())
    ids = []
    for _ in range(2):
        c = Correlator(mk_graph(BRANCHES)); u1 = c.add_anomaly(a1); u2 = c.add_anomaly(a2); ids.append((u1.candidate_id, u2.candidate_id))
    assert ids[0][0] == ids[0][1] and ids[0] == ids[1]


def test_bridging_symptom_merges_groups_into_the_oldest_candidate():
    chain = [("ii-a", "ii-b", 1), ("ii-b", "ii-c", 2), ("ii-c", "ii-d", 3)]
    c = Correlator(mk_graph(chain)); u_a = c.add_anomaly(an("ii-a")); u_d = c.add_anomaly(an("ii-d", 1))
    assert len(c.candidate_ids()) == 2 and u_a.candidate_id != u_d.candidate_id                     # a and d are 3 hops apart: not linked
    u_c = c.add_anomaly(an("ii-c", 2))                                                              # c links d directly and a transitively
    assert u_c.candidate_id == u_a.candidate_id and u_c.merged_candidates == [u_d.candidate_id] and c.candidate_ids() == [u_a.candidate_id]
    r = c.result(u_a.candidate_id); assert r["alert_count_raw"] == 3 and r["merged_candidates"] == [u_d.candidate_id]; valid(c)


# ======================================================================== other link kinds
def test_scenario_context_links_only_when_provided_and_never_beats_a_stronger_topology_link():
    a, b = an(PROD), an(W)
    c = Correlator(mk_graph(BRANCHES)); feed(c, a, b); assert len(groups(c)) == 2
    c = Correlator(mk_graph(BRANCHES)); c.add_anomaly(a, "run-1"); c.add_anomaly(b, "run-1")
    [r] = groups(c); assert r["links"][0]["kind"] == "scenario_context" and r["links"][0]["strength"] == pytest.approx(0.5) and r["links"][0]["evidence_refs"] == ["run-1"]
    c = Correlator(mk_graph(BRANCHES)); c.add_anomaly(an(PROD), "run-1"); c.add_anomaly(an(PG), "run-1")
    assert groups(c)[0]["links"][0]["kind"] == "direct_dependency"
    c = Correlator(mk_graph(BRANCHES)); c.add_anomaly(a, "run-1"); c.add_anomaly(b, "run-2"); assert len(groups(c)) == 2


def test_shared_underlying_observation_links_even_unrelated_services():
    m = aid(); c = Correlator(mk_graph(BRANCHES)); feed(c, an(PROD, refs=[m, aid()]), an(W, 10, refs=[m]))
    [r] = groups(c); assert r["links"][0]["kind"] == "shared_evidence" and r["links"][0]["evidence_refs"] == [m]


def test_a_link_without_evidence_cannot_exist():
    with pytest.raises(ValueError, match="evidence"):
        Link("a", "b", "same_service", 0.9, ())


# ======================================================================== confidence arithmetic
def test_confidence_is_the_weakest_link_of_the_strongest_spanning_tree():
    c = Correlator(mk_graph(BRANCHES)); feed(c, an(GW, 0), an(PROD, 60), an(PG, 60))
    [r] = groups(c)
    assert r["confidence"] == pytest.approx(0.85 * 0.75, abs=1e-4)                                # gw-prod 0.6375 is the weakest edge of the best tree (prod-pg 0.85)
    by = {(l["from_symptom_id"], l["to_symptom_id"]): l for l in r["links"]}
    assert min(l["strength"] for l in r["links"]) < r["confidence"] + 0.2 and len(by) == 3


# ======================================================================== config / events
def test_max_hops_above_two_is_rejected():
    with pytest.raises(ValueError, match="max_hops"):
        Correlator(mk_graph(NIMBUS), config={**CFG, "max_hops": 3})


def test_correlation_event_is_idempotent_for_an_unchanged_group_and_new_when_it_grows():
    c = Correlator(mk_graph(BRANCHES)); c.add_anomaly(an(PROD)); u = c.add_anomaly(an(PG, 5))
    e1, e2 = build_correlation_event(u.result), build_correlation_event(c.result(u.candidate_id))
    assert e1 == e2 and e1["correlation_id"] == e1["payload"]["incident_candidate_id"] and e1["incident_id"] is None
    u3 = c.add_anomaly(an(GW, 8)); assert build_correlation_event(u3.result)["event_id"] != e1["event_id"]


# ======================================================================== topology changes as symptoms (MVP evolution)
def _failure_updates():
    g = TopologyGraph(); g.update(normalize_file(SNAP / "topology_20260906_192430.json")); up = g.update(normalize_file(SNAP / "topology_20260906_192653.json"))
    return g, up


def test_mvp_parity_topology_change_correlation_reproduces_the_shipped_correlation_graph():
    shipped = json.loads((ROOT / "tests/fixtures/recorded_mvp/correlation_graph.json").read_text())
    g, up = _failure_updates()
    c = Correlator(g); updates = c.add_topology_changes(up.events)
    assert len({u.candidate_id for u in updates}) == 1                                              # the 4 raw topology changes are ONE correlated group
    [r] = groups(c)
    mvp_services = set(shipped["changed_nodes"]) | {s for v in shipped["correlations"].values() for s in v["related_services"]}
    assert set(r["affected_services"]) == mvp_services == {PG, PROD, ORD}
    assert {e["edge_id"] for e in r["evidence_edges"]} == {f"{e['source']}->{e['target']}:{e['remote_port']}" for e in shipped["removed_edges"]}
    assert (r["alert_count_raw"], r["alert_count_grouped"]) == (4, 1) and sorted(r["topology_changes"]) == sorted([PG, PROD, f"{ORD}->{PG}:5432", f"{PROD}->{PG}:5432"]); valid(c)


def test_only_negative_topology_changes_are_symptoms():
    g, up = _failure_updates()
    assert {e.kind for e in up.events if from_graph_event(e)} == {"SERVICE_DISAPPEARED", "EDGE_BROKEN"}
    later = lambda ts, edges=True: normalize_snapshot({**json.loads((SNAP / "topology_20260906_192430.json").read_text()), "generated_at": ts, **({} if edges else {"edges": []})})
    steps = [("services return, edge not yet sampled", g.update(later("2026-09-06T19:28:00+00:00", edges=False))),    # SERVICE_RETURNED + EDGE_UNOBSERVED
             ("edge observed again", g.update(later("2026-09-06T19:29:00+00:00"))),                                    # EDGE_RESTORED
             ("idle sample", g.update(later("2026-09-06T19:30:00+00:00", edges=False))),                                # EDGE_UNOBSERVED
             ("ttl expiry", g.update(later("2026-09-06T19:50:00+00:00", edges=False)))]                                 # EDGE_EXPIRED
    kinds = {e.kind for _, u in steps for e in u.events}
    assert {"SERVICE_RETURNED", "EDGE_UNOBSERVED", "EDGE_RESTORED", "EDGE_EXPIRED"} <= kinds
    assert all(from_graph_event(e) is None for _, u in steps for e in u.events)                                      # recovery, idle, expiry: never symptoms


def test_anomaly_and_topology_change_for_the_same_failure_become_one_group():
    g, up = _failure_updates(); c = Correlator(g)
    probe = {**an(PROD, 0, "probe_success"), "window_end": iso(parse := datetime(2026, 9, 6, 19, 26, 55, tzinfo=timezone.utc))}
    c.add_anomaly(probe); c.add_topology_changes(up.events)
    [r] = groups(c); assert r["alert_count_raw"] == 5 and r["anomaly_ids"] == [probe["anomaly_id"]] and len(r["topology_changes"]) == 4


# ======================================================================== invariants over random topologies and anomaly sets
@pytest.mark.parametrize("seed", range(40))
def test_invariants_hold_for_random_topologies_and_anomaly_sets(seed):
    rng = random.Random(seed); names = [f"ii-s{i}" for i in range(7)]
    edges = sorted({(a, b, 1000 + i) for i, (a, b) in enumerate(rng.sample(list(itertools.permutations(names, 2)), rng.randint(0, 10)))})
    g = mk_graph(edges, extra=names) if edges else mk_graph([(names[0], names[1], 1000)], extra=names)
    anoms = [an(rng.choice(names), rng.randint(0, 500), rng.choice(["request_latency_ms", "error_rate", "http_5xx_rate"])) for _ in range(rng.randint(1, 12))]
    c = Correlator(g); feed(c, *anoms)
    rs = groups(c); ids = [i for r in rs for i in r["anomaly_ids"]]
    assert sorted(ids) == sorted(a["anomaly_id"] for a in anoms) and len(ids) == len(set(ids))      # a partition: every anomaly in exactly one group
    for r in rs:
        valid_edges = {e: (te.source, te.target) for e, te in g.edges.items()}
        assert r["alert_count_raw"] == len(r["anomaly_ids"]) and r["alert_count_grouped"] == 1 and 0 < r["confidence"] <= 1
        assert set(r["related_services"]).isdisjoint(r["affected_services"])
        assert all(e["edge_id"] in valid_edges and valid_edges[e["edge_id"]] == (e["source"], e["target"]) and e["evidence_ref"] == e["edge_id"] for e in r["evidence_edges"])   # every edge claim is a REAL edge
        assert all(l["evidence_refs"] for l in r["links"])
        adj = {i: set() for i in r["anomaly_ids"]}
        for l in r["links"]: adj[l["from_symptom_id"]].add(l["to_symptom_id"]); adj[l["to_symptom_id"]].add(l["from_symptom_id"])
        seen, st = set(), [r["anomaly_ids"][0]]
        while st:
            x = st.pop()
            if x not in seen: seen.add(x); st += adj[x]
        assert seen == set(r["anomaly_ids"])                                                        # every group is genuinely connected by its links
        contracts.validate_event(build_correlation_event(r))


def test_result_payload_and_event_id_do_not_depend_on_arrival_order():
    """Regression: link endpoints used to follow arrival order, so a shuffled replay produced a different event."""
    anoms = [an(PROD, 0, a_id=aid()), an(PG, 10, a_id=aid()), an(ORD, 20, a_id=aid()), an(GW, 30, a_id=aid())]
    outs = set()
    for order in itertools.permutations(anoms):
        c = Correlator(mk_graph(NIMBUS)); feed(c, *order)
        [r] = groups(c); r = {k: v for k, v in r.items() if k != "incident_candidate_id"}        # candidate id legitimately follows the first-RECEIVED symptom
        outs.add(json.dumps(r, sort_keys=True))
    assert len(outs) == 1
