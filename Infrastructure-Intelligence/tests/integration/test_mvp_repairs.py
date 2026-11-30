"""Post-baseline repairs to MVP findings F-1 and F-5 (see docs/integration/gate0.md)."""
import json, sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "agents" / "discovery-agent" / "agent"))
import compare_snapshots as cs   # noqa: E402
import correlation as corr       # noqa: E402

FIX = ROOT / "tests" / "fixtures" / "recorded_mvp"
SNAP = FIX / "snapshots"
H, F = SNAP / "topology_20260906_192430.json", SNAP / "topology_20260906_192653.json"


def _event():
    return cs.create_event(cs.compare_snapshots(str(H), str(F)))


def _norm(graph):
    """Order-insensitive view of a correlations dict."""
    return {k: (sorted(v["related_services"]),
                sorted((r["direction"], r["related_service"], r["remote_port"]) for r in v["relationships"]))
            for k, v in graph.items()}


def test_f1_healthy_snapshot_still_byte_identical_to_recorded():
    out = corr.build_result(json.loads(H.read_text()), _event())
    recorded = json.loads((FIX / "correlation_graph.json").read_text())
    assert out == recorded                      # MVP behaviour preserved exactly


def test_f1_failure_snapshot_now_yields_same_relationships():
    """Previously: every related_services list was empty when given the failure snapshot."""
    out = corr.build_result(json.loads(F.read_text()), _event())
    recorded = json.loads((FIX / "correlation_graph.json").read_text())
    assert _norm(out["correlations"]) == _norm(recorded["correlations"])
    assert out["correlations"]["ii-postgres"]["related_services"] == ["ii-order-service", "ii-product-service"]


def test_f1_no_duplicate_relationships_when_edge_in_both_snapshot_and_event():
    ev = _event()
    ev["changes"]["added_edges"] = list(ev["changes"]["removed_edges"])      # same edges also "added"
    out = corr.build_result(json.loads(H.read_text()), ev)
    assert len(out["correlations"]["ii-postgres"]["relationships"]) == 2


def test_f5_event_paths_are_posix():
    ev = cs.create_event({"old_snapshot": "..\\output\\a.json", "new_snapshot": "..\\output\\b.json",
                          "added_nodes": [], "removed_nodes": [], "added_edges": [], "removed_edges": []})
    assert ev["source_snapshot"] == "../output/a.json" and ev["target_snapshot"] == "../output/b.json"
