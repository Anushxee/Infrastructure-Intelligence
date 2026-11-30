"""Stage 1 - topology edge lifecycle (MVP finding F-3: 0-edge snapshots must not look like removals)."""
import glob, json, sys
from pathlib import Path
import pytest
from ii_intel import contracts
from ii_intel.topology import EdgeStatus, OutOfOrderSnapshot, TopologyGraph, normalize_file, normalize_snapshot

ROOT = Path(__file__).resolve().parents[2]
SNAP = ROOT / "tests" / "fixtures" / "recorded_mvp" / "snapshots"
sys.path.insert(0, str(ROOT / "agents" / "discovery-agent" / "agent"))
import compare_snapshots as mvp_compare  # noqa: E402

HEALTHY, FAILURE = SNAP / "topology_20260906_192430.json", SNAP / "topology_20260906_192653.json"
E_ORDER, E_PROD = "ii-order-service->ii-postgres:5432", "ii-product-service->ii-postgres:5432"


def raw(path=HEALTHY, ts=None, drop_edges=False):
    r = json.loads(Path(path).read_text())
    if ts: r["generated_at"] = ts
    if drop_edges: r["edges"] = []
    return r


def snap(path=HEALTHY, ts=None, drop_edges=False):
    return normalize_snapshot(raw(path, ts, drop_edges))


def status(g):
    return {k: v.status.value for k, v in g.edges.items()}


def test_first_snapshot_is_initial_and_discovers_everything():
    g = TopologyGraph(); up = g.update(snap())
    assert up.initial and {e.kind for e in up.events} == {"SERVICE_APPEARED", "EDGE_DISCOVERED"}
    assert status(g) == {E_ORDER: "ACTIVE", E_PROD: "ACTIVE"}


def test_zero_edge_healthy_snapshot_is_NOT_a_removal():
    """The core F-3 regression: all nodes up, zero edges sampled."""
    g = TopologyGraph(); g.update(snap())
    up = g.update(snap(ts="2026-09-06T19:25:30+00:00", drop_edges=True))          # +60 s, idle sample
    assert status(g) == {E_ORDER: "UNOBSERVED", E_PROD: "UNOBSERVED"}
    assert up.changes == [] and up.staleness == []                               # no topology-change evidence
    assert {e.kind for e in up.events} == {"EDGE_UNOBSERVED"} and all(e.reason == "endpoints_up_edge_not_sampled" for e in up.events)
    # ...whereas the MVP's compare logic reports 2 removed edges for exactly this pair:
    old, new = raw(), raw(ts="2026-09-06T19:25:30+00:00", drop_edges=True)
    ids = lambda r: {n["id"]: n["name"] for n in r["nodes"]}
    old_e = {mvp_compare.edge_key(e, ids(old)) for e in old["edges"]}; new_e = {mvp_compare.edge_key(e, ids(new)) for e in new["edges"]}
    assert len(old_e - new_e) == 2


def test_unobserved_edge_becomes_active_again_when_seen():
    g = TopologyGraph(); g.update(snap()); g.update(snap(ts="2026-09-06T19:25:30+00:00", drop_edges=True))
    up = g.update(snap(ts="2026-09-06T19:26:30+00:00"))
    assert status(g) == {E_ORDER: "ACTIVE", E_PROD: "ACTIVE"} and {e.kind for e in up.events} == {"EDGE_RESTORED"}


def test_real_failure_breaks_edges_with_hard_evidence():
    g = TopologyGraph(); g.update(snap(HEALTHY)); up = g.update(snap(FAILURE))
    assert status(g) == {E_ORDER: "BROKEN", E_PROD: "BROKEN"}
    assert {e.subject for e in up.changes if e.kind == "SERVICE_DISAPPEARED"} == {"ii-postgres", "ii-product-service"}
    reasons = {e.subject: e.reason for e in up.changes if e.kind == "EDGE_BROKEN"}
    assert reasons[E_ORDER] == "endpoint_missing:ii-postgres" and "ii-postgres" in reasons[E_PROD] and "ii-product-service" in reasons[E_PROD]


def test_recovery_is_not_confirmed_until_the_edge_is_observed_again():
    """Partial-recovery guard (F50 foundation): services back + no edge yet != healthy."""
    g = TopologyGraph(); g.update(snap(HEALTHY)); g.update(snap(FAILURE))
    up1 = g.update(snap(HEALTHY, ts="2026-09-06T19:28:00+00:00", drop_edges=True))   # services return, no edge sampled
    assert status(g) == {E_ORDER: "UNOBSERVED", E_PROD: "UNOBSERVED"}
    assert {e.reason for e in up1.events if e.kind == "EDGE_UNOBSERVED"} == {"endpoints_returned_edge_not_yet_observed"}
    assert {e.kind for e in up1.changes} == {"SERVICE_RETURNED"}
    up2 = g.update(snap(HEALTHY, ts="2026-09-06T19:29:00+00:00"))
    assert status(g) == {E_ORDER: "ACTIVE", E_PROD: "ACTIVE"} and {e.kind for e in up2.changes} == {"EDGE_RESTORED"}


def test_partial_recovery_only_one_edge_restored():
    g = TopologyGraph(); g.update(snap(HEALTHY)); g.update(snap(FAILURE))
    r = raw(HEALTHY, ts="2026-09-06T19:28:00+00:00"); r["edges"] = [e for e in r["edges"] if e["source"] == next(n["id"] for n in r["nodes"] if n["name"] == "ii-order-service")]
    g.update(normalize_snapshot(r))
    assert status(g) == {E_ORDER: "ACTIVE", E_PROD: "UNOBSERVED"}


def test_ttl_expiry_flags_stale_topology_without_claiming_removal():
    g = TopologyGraph(edge_ttl_seconds=900); g.update(snap())
    up = g.update(snap(ts="2026-09-06T19:45:00+00:00", drop_edges=True))               # +20 min, endpoints up
    assert status(g) == {E_ORDER: "EXPIRED", E_PROD: "EXPIRED"} and up.changes == [] and len(up.staleness) == 2
    assert g.is_stale("2026-09-06T20:30:00Z") and not g.is_stale("2026-09-06T19:46:00Z")


def test_expired_edge_with_endpoint_gone_becomes_broken():
    g = TopologyGraph(edge_ttl_seconds=900); g.update(snap()); g.update(snap(ts="2026-09-06T19:45:00+00:00", drop_edges=True))
    g.update(snap(FAILURE, ts="2026-09-06T19:46:00+00:00"))
    assert status(g) == {E_ORDER: "BROKEN", E_PROD: "BROKEN"}


def test_duplicate_snapshot_delivery_is_a_noop():
    g = TopologyGraph(); s = snap(); g.update(s); before = g.to_dict()
    up = g.update(s)
    assert up.duplicate and up.events == [] and g.to_dict() == before


def test_out_of_order_snapshot_is_rejected():
    g = TopologyGraph(); g.update(snap(ts="2026-09-06T19:30:00+00:00"))
    with pytest.raises(OutOfOrderSnapshot):
        g.update(snap(ts="2026-09-06T19:24:30+00:00"))


def test_service_events_appear_disappear_return():
    g = TopologyGraph(); g.update(snap(FAILURE)); up = g.update(snap(HEALTHY, ts="2026-09-06T19:40:00+00:00"))
    assert {(e.kind, e.subject) for e in up.events if e.kind.startswith("SERVICE")} == {("SERVICE_APPEARED", "ii-postgres"), ("SERVICE_APPEARED", "ii-product-service")}
    g.update(snap(FAILURE, ts="2026-09-06T19:41:00+00:00")); up = g.update(snap(HEALTHY, ts="2026-09-06T19:42:00+00:00"))
    assert {e.kind for e in up.events if e.kind.startswith("SERVICE")} == {"SERVICE_RETURNED"}


def test_graph_serialization_validates_and_roundtrips(tmp_path):
    g = TopologyGraph(); g.update(snap()); g.update(snap(FAILURE))
    contracts.validate("topology/topology_graph.schema.json", g.to_dict())
    g.save(tmp_path / "graph.json"); g2 = TopologyGraph.load(tmp_path / "graph.json")
    assert g2.to_dict() == g.to_dict()
    assert g2.update(snap(FAILURE)).duplicate                                         # persisted dedupe state survives restart


def test_replay_of_all_23_recorded_snapshots_never_breaks_an_edge_whose_endpoints_are_present():
    """Property over real recorded data, compared against the MVP's naive 'absent edge == removed' logic."""
    files = sorted(glob.glob(str(SNAP / "topology_2*.json")), key=lambda p: json.load(open(p))["generated_at"])
    g, false_broken, naive_false_removals, hard_broken = TopologyGraph(), 0, 0, 0
    prev_raw = None
    for f in files:
        r = json.load(open(f)); g.update(normalize_snapshot(r))
        present = {s.service_id for s in g.services.values() if s.present}
        for e in g.edges.values():
            if e.status is EdgeStatus.BROKEN:
                if e.source in present and e.target in present: false_broken += 1
                else: hard_broken += 1
        if prev_raw:                                   # MVP-style comparison on consecutive raw snapshots
            ids = lambda x: {n["id"]: n["name"] for n in x["nodes"]}
            old_e = {mvp_compare.edge_key(e, ids(prev_raw)) for e in prev_raw["edges"]}; new_e = {mvp_compare.edge_key(e, ids(r)) for e in r["edges"]}
            new_names = set(ids(r).values())
            naive_false_removals += sum(1 for (s, t, _) in old_e - new_e if s in new_names and t in new_names)
        prev_raw = r
    print(f"\nREPLAY 23 snapshots: naive MVP false edge-removals={naive_false_removals}  tracker false BROKEN={false_broken}  (BROKEN with endpoint missing={hard_broken})")
    assert false_broken == 0
    assert naive_false_removals > 0           # proves the problem existed in the real recorded data
