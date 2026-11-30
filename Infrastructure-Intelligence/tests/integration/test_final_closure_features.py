from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ii_platform.detection import live_rca

ROOT = Path(__file__).resolve().parents[2]


def test_discovered_topology_is_loaded_and_used_by_live_correlator(tmp_path, monkeypatch):
    now = datetime.now(timezone.utc)
    raw = {
        "generated_at": now.isoformat(),
        "discovery_method": "procfs_sockets",
        "nodes": [
            {"id": "process:1", "type": "process", "name": "service-a", "state": "running", "observed_listening_ports": [8080]},
            {"id": "process:2", "type": "process", "name": "service-b", "state": "running", "observed_listening_ports": [5432]},
        ],
        "edges": [{"source": "process:1", "target": "process:2", "remote_port": 5432,
                   "observed_connections": 3, "protocol": "tcp", "state": "ESTABLISHED"}],
    }
    (tmp_path / "topology_latest.json").write_text(json.dumps(raw))
    monkeypatch.setenv("II_DISCOVERY_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setenv("II_TOPOLOGY_MAX_AGE_S", "300")
    topology, meta = live_rca._latest_discovered_topology(now)
    assert topology is not None
    assert meta["available"] is True
    assert meta["service_count"] == 2
    assert meta["edge_count"] == 1

    stamp = now.isoformat().replace("+00:00", "Z")
    symptoms = [
        {"anomaly_id": "anomaly-a", "service_id": "service-a", "window_end": stamp,
         "provenance": "observed", "evidence_refs": ["metric-a"]},
        {"anomaly_id": "anomaly-b", "service_id": "service-b", "window_end": stamp,
         "provenance": "observed", "evidence_refs": ["metric-b"]},
    ]
    result = live_rca.build_live_correlation(symptoms, "candidate-1", topology)
    assert result["topology_available"] is True
    assert any(link["kind"] == "direct_dependency" for link in result["links"])
    assert result["evidence_edges"][0]["source"] == "service-a"


def test_discovery_topology_stale_snapshot_is_not_reported_available(tmp_path, monkeypatch):
    stale = datetime.now(timezone.utc) - timedelta(hours=2)
    raw = {"generated_at": stale.isoformat(), "nodes": [
        {"id": "process:1", "type": "process", "name": "service-a", "state": "running", "observed_listening_ports": [8080]}
    ], "edges": []}
    (tmp_path / "topology_old.json").write_text(json.dumps(raw))
    monkeypatch.setenv("II_DISCOVERY_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setenv("II_TOPOLOGY_MAX_AGE_S", "60")
    topology, meta = live_rca._latest_discovered_topology()
    assert topology is not None
    assert meta["stale"] is True
    assert meta["available"] is False


def test_fault_lab_no_longer_uses_process_local_experiment_state():
    source = (ROOT / "services/incident-platform/ii_platform/api/fault_routes.py").read_text()
    app_source = (ROOT / "services/incident-platform/ii_platform/api/app.py").read_text()
    migration = (ROOT / "database/migrations/0012_fault_lab_durable_runs.sql").read_text().lower()
    assert "app.state.fault_runs" not in source
    assert "fault_runs_lock" not in source
    assert "fault_injection_runs" in source
    assert "pg_advisory_xact_lock" in source
    assert "pg_try_advisory_lock(hashtextextended(%s,0))" in source
    assert "pg_advisory_unlock(hashtextextended(%s,0))" in source
    assert "fault_injection_runs" in migration
    assert "uq_fault_runs_one_active" in migration
    assert "reconcile_fault_runs_on_startup" in app_source
    assert "recovery_verification" in source
    assert "recovery_verifying" in migration
    assert "recovery_verification_already_claimed_or_terminal" in source


def test_healthy_baseline_migration_and_admin_routes_are_wired():
    migration = (ROOT / "database/migrations/0011_ml_healthy_baselines.sql").read_text().lower()
    routes = (ROOT / "services/incident-platform/ii_platform/api/ml_baseline_routes.py").read_text()
    app = (ROOT / "services/incident-platform/ii_platform/api/app.py").read_text()
    ml = (ROOT / "services/incident-platform/ii_platform/detection/isolation_forest.py").read_text()
    assert "create table ml_healthy_baselines" in migration
    assert "approve_baseline" in routes and "revoke_baseline" in routes
    assert "ml_baseline_router" in app
    assert "baseline_only=True" in ml
    assert "status='approved'" in ml.lower()
    assert "approved durable windows only" in ml.lower()


def test_discovery_output_is_mounted_into_api_and_shared_path_is_corrected():
    compose = (ROOT / "docker-compose.yml").read_text()
    nimbus_compose = (ROOT / "apps/nimbus-store/docker-compose.yml").read_text()
    assert "II_DISCOVERY_OUTPUT_DIR: /app/discovery-output" in compose
    assert "./agents/discovery-agent/agent/output:/app/discovery-output:ro" in compose
    assert "discovery-agent:" in compose and "profiles: [\"discovery\"]" in compose
    assert "./agents/discovery-agent/agent/output:/app/output" in compose
    assert "../../agents/discovery-agent/agent/output:/app/data:ro" in nimbus_compose


def test_fault_recovery_verifier_requires_controller_inactive_and_mode_specific_probes(monkeypatch):
    from ii_platform.fault_verification import verify_recovery
    targets = {"ii-product-service": {"base_url": "http://unit.test", "traffic_path": "/health"}}

    class Response:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *_): return False
        def read(self, *_): return b"ok"

    for mode in ("latency", "http_5xx", "connection_error", "cpu_stress"):
        result = verify_recovery("ii-product-service", "x" * 32, mode, targets=targets,
                                 target_request=lambda *args, **kwargs: {"active": False}, opener=lambda *args, **kwargs: Response())
        assert result["verified"] is True
        assert result["successful_probes"] == 5
        assert result["mode"] == mode


def test_fault_recovery_verifier_does_not_probe_while_controller_reports_active(monkeypatch):
    from ii_platform.fault_verification import verify_recovery
    targets = {"ii-product-service": {"base_url": "http://unit.test", "traffic_path": "/health"}}
    def unexpected_probe(*args, **kwargs):
        raise AssertionError("target should not be probed while fault remains active")
    result = verify_recovery("ii-product-service", "x" * 32, "latency", targets=targets,
                             target_request=lambda *args, **kwargs: {"active": True}, opener=unexpected_probe)
    assert result["verified"] is False
    assert result["reason"] == "fault_controller_still_reports_active"


def test_baseline_approval_requires_timezone_aware_ordered_window_and_rationale():
    import pytest
    from pydantic import ValidationError
    from ii_platform.ml_baseline_models import BaselineApproval
    now = datetime.now(timezone.utc)
    valid = BaselineApproval(service_id="svc", metric="cpu", unit="percent", labels={"host": "a"},
                             source="application", healthy_from=now - timedelta(hours=1),
                             healthy_until=now, rationale="Verified stable healthy operating window")
    assert valid.healthy_until > valid.healthy_from
    with pytest.raises(ValidationError):
        BaselineApproval(service_id="svc", metric="cpu", healthy_from=now,
                         healthy_until=now - timedelta(minutes=1), rationale="Window is not valid")
    with pytest.raises(ValidationError):
        BaselineApproval(service_id="svc", metric="cpu", healthy_from=now.replace(tzinfo=None),
                         healthy_until=now + timedelta(hours=1), rationale="Window is not valid")


def test_malformed_newest_discovery_snapshot_is_not_replaced_by_older_fixture(tmp_path, monkeypatch):
    import os
    now = datetime.now(timezone.utc)
    older = {"generated_at": now.isoformat(), "nodes": [
        {"id": "process:1", "type": "process", "name": "service-a", "state": "running", "observed_listening_ports": [8080]}
    ], "edges": []}
    older_path = tmp_path / "topology_older.json"
    newer_path = tmp_path / "topology_newer.json"
    older_path.write_text(json.dumps(older))
    newer_path.write_text("{ malformed json")
    os.utime(older_path, (now.timestamp() - 10, now.timestamp() - 10))
    os.utime(newer_path, (now.timestamp(), now.timestamp()))
    monkeypatch.setenv("II_DISCOVERY_OUTPUT_DIR", str(tmp_path))
    topology, meta = live_rca._latest_discovered_topology(now)
    assert topology is None
    assert meta["available"] is False
    assert meta["reason"].startswith("latest_snapshot_invalid:")
