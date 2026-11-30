"""Stage 1 - canonical topology normalization (stable identity, edge ids, edge cases)."""
import copy, glob, json
from pathlib import Path
import pytest
from ii_intel import contracts
from ii_intel.topology import FileSnapshotStore, NormalizationError, normalize_file, normalize_snapshot

ROOT = Path(__file__).resolve().parents[2]
SNAP = ROOT / "tests" / "fixtures" / "recorded_mvp" / "snapshots"
HEALTHY, FAILURE, LEGACY = (SNAP / f"topology_{x}.json" for x in ("20260906_192430", "20260906_192653", "20260905_230057"))
SNAPSCHEMA = "topology/topology_snapshot.schema.json"
raw_healthy = lambda: json.loads(HEALTHY.read_text())
codes = lambda s: sorted(w.code for w in s.warnings)


def test_golden_topology_example_matches_normalizer_output():
    committed = json.loads((ROOT / "shared/contracts/examples/topology_snapshot.valid.json").read_text())
    assert normalize_file(HEALTHY).to_dict() == committed


def test_edge_id_format_and_dependency_direction_match_the_spec():
    s = normalize_file(HEALTHY)
    assert s.edge_ids() == {"ii-order-service->ii-postgres:5432", "ii-product-service->ii-postgres:5432"}
    deps = {x.service_id: x.dependencies for x in s.services}
    assert deps["ii-product-service"] == ("ii-postgres",) and deps["ii-postgres"] == ()      # source depends on target


def test_service_model_fields():
    pg = next(x for x in normalize_file(HEALTHY).services if x.service_id == "ii-postgres")
    assert (pg.name, pg.type, pg.port, pg.environment, pg.status) == ("postgres", "database", 5432, "local", "unknown")
    assert next(x for x in normalize_file(HEALTHY).services if x.service_id == "ii-product-service").port == 4001


def test_repeated_discovery_is_idempotent():
    a, b = normalize_file(HEALTHY), normalize_file(HEALTHY)
    assert a.to_dict() == b.to_dict() and a.snapshot_id == b.snapshot_id


def test_service_restart_changes_container_ids_but_not_service_or_edge_ids():
    raw = raw_healthy(); restarted = json.loads(json.dumps(raw).replace("container:", "container:ff"))
    a, b = normalize_file(HEALTHY), normalize_snapshot(restarted)
    assert {n.id for n in a.nodes}.isdisjoint({n.id for n in b.nodes})         # runtime ids changed...
    assert a.service_ids() == b.service_ids() and a.edge_ids() == b.edge_ids()  # ...business identity did not


def test_missing_service_drops_dangling_edges_with_warning_not_crash():
    raw = raw_healthy(); raw["nodes"] = [n for n in raw["nodes"] if n["name"] != "ii-product-service"]
    s = normalize_snapshot(raw)
    assert "ii-product-service" not in s.service_ids()
    assert s.edge_ids() == {"ii-order-service->ii-postgres:5432"} and codes(s) == ["UNRESOLVED_ENDPOINT"]
    contracts.validate(SNAPSCHEMA, s.to_dict())


def test_duplicate_edge_is_merged_keeping_max_connections():
    raw = raw_healthy(); dup = copy.deepcopy(raw["edges"][0]); dup["observed_connections"] = 99; raw["edges"].append(dup)
    s = normalize_snapshot(raw)
    assert len(s.edges) == 2 and codes(s) == ["DUPLICATE_EDGE"]
    assert max(e.observed_connections for e in s.edges) == 99


@pytest.mark.parametrize("states,expected", [(["01"], "ESTABLISHED"), (["06"], "TIME_WAIT"), (["06", "01"], "ESTABLISHED"), (["ZZ"], "UNKNOWN"), ([], "UNKNOWN")])
def test_changed_edge_state_is_decoded(states, expected):
    raw = raw_healthy(); raw["edges"][0].pop("evidence", None); raw["edges"][0]["observed_states"] = states
    changed_target = raw["edges"][0]["source"]                       # runtime id of the edge we modified
    sid = next(n["name"] for n in raw["nodes"] if n["id"] == changed_target)
    s = normalize_snapshot(raw)
    assert {e.source: e.state for e in s.edges}[sid] == expected
    other = [e for e in s.edges if e.source != sid][0]
    assert other.state == "ESTABLISHED"                              # the untouched edge is unaffected


def test_duplicate_service_name_prefers_running_node():
    raw = raw_healthy(); ghost = copy.deepcopy(next(n for n in raw["nodes"] if n["name"] == "ii-postgres"))
    ghost.update(id="container:deadbeef0000", state="exited"); raw["nodes"].append(ghost)
    s = normalize_snapshot(raw)
    pg = [n for n in s.nodes if n.service_id == "ii-postgres"]
    assert len(pg) == 1 and pg[0].state == "running" and "DUPLICATE_SERVICE" in codes(s)


def test_legacy_inverted_ephemeral_edges_are_rejected_with_warning():
    s = normalize_file(LEGACY)
    assert s.edges == () and codes(s) == ["EPHEMERAL_REMOTE_PORT"]
    contracts.validate(SNAPSCHEMA, s.to_dict())


def test_self_edge_and_invalid_port_are_dropped():
    raw = raw_healthy(); e = copy.deepcopy(raw["edges"][0]); e["target"] = e["source"]; raw["edges"].append(e)
    bad = copy.deepcopy(raw["edges"][0]); bad["remote_port"] = 0; raw["edges"].append(bad)
    assert codes(normalize_snapshot(raw)) == ["INVALID_PORT", "SELF_EDGE"]


@pytest.mark.parametrize("ts", ["2026-09-06T19:24:30.460240+00:00", "2026-09-06T19:24:30.460240Z", "2026-09-06T19:24:30.460240"])
def test_timestamp_variants_normalize_to_same_utc_z(ts):
    raw = raw_healthy(); raw["generated_at"] = ts
    assert normalize_snapshot(raw).captured_at == "2026-09-06T19:24:30.460240Z"


def test_missing_timestamp_is_an_error():
    raw = raw_healthy(); raw.pop("generated_at")
    with pytest.raises(NormalizationError):
        normalize_snapshot(raw)


def test_node_without_name_gets_fallback_id_with_warning():
    raw = raw_healthy(); raw["nodes"][0].pop("name"); raw["nodes"][0]["observed_listening_ports"] = [3000]
    s = normalize_snapshot(raw)
    assert "unnamed-container-3000" in s.service_ids() and "NO_STABLE_NAME" in codes(s)


def test_all_23_recorded_snapshots_normalize_to_valid_contracts():
    files = sorted(glob.glob(str(SNAP / "topology_2*.json")))
    assert len(files) == 23
    for f in files:
        s = normalize_file(f)
        contracts.validate(SNAPSCHEMA, s.to_dict())
        assert all(w.code == "EPHEMERAL_REMOTE_PORT" for w in s.warnings), (f, s.warnings)   # only the known legacy defect


def test_store_roundtrip_is_idempotent_and_ordered(tmp_path):
    st = FileSnapshotStore(tmp_path)
    a, b = normalize_file(FAILURE), normalize_file(HEALTHY)
    st.save(a); p1 = st.save(b); p2 = st.save(b)
    assert p1 == p2 and len(list(tmp_path.glob("snapshot_*.json"))) == 2
    assert st.list_ids() == [b.snapshot_id, a.snapshot_id]                 # chronological, not insertion order
    assert st.latest()["snapshot_id"] == a.snapshot_id and st.get(b.snapshot_id)["captured_at"] == b.captured_at
