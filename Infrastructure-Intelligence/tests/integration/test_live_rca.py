"""Stage 30: live correlation and RCA remain grounded in stored observed evidence."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from ii_intel.anomaly.events import build_event
from ii_intel.evidence import EvidenceGraph
from ii_intel.evidence.builders import from_anomaly, from_metric
from ii_intel.rca.pipeline import rca_and_emit
from ii_intel.telemetry.models import Metric
from ii_platform.detection.live import evaluate_points
from ii_platform.detection.live_rca import build_live_correlation, build_live_evidence_graph

ROOT = Path(__file__).resolve().parents[2]
T0 = datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc)


def stamp(seconds: int) -> str:
    return (T0 + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")


def sample_anomaly():
    points = [Metric(f"m-{i}", "ii-product-service", "http_5xx_rate", 0.0, "ratio", stamp(i * 15), {}, "application")
              for i in range(40)]
    points += [Metric(f"f-{i}", "ii-product-service", "http_5xx_rate", 1.0, "ratio", stamp(615 + i * 15), {}, "application")
               for i in range(2)]
    status, _baseline, anomaly, detail = evaluate_points(points, stamp(630))
    assert status == "ANOMALY", detail
    return points, anomaly


def test_live_correlation_is_contract_valid_and_explicitly_marks_topology_unavailable():
    from ii_intel.correlation.events import build_correlation_event
    from ii_intel import contracts
    _points, anomaly = sample_anomaly()
    result = build_live_correlation([anomaly.to_payload()], "00000000-0000-0000-0000-000000000001")
    assert result["anomaly_ids"] == [anomaly.anomaly_id]
    assert result["affected_services"] == ["ii-product-service"]
    assert result["topology_available"] is False
    assert result["evidence_edges"] == []
    envelope = build_correlation_event(result)
    contracts.validate_event(envelope)
    assert envelope["event_type"] == "CORRELATION_RESULT"


def test_live_rca_uses_only_evidence_in_graph_and_emits_ordered_events():
    from ii_intel import contracts
    points, anomaly = sample_anomaly()
    graph = EvidenceGraph()
    for point in points:
        if point.metric_id in anomaly.evidence_refs:
            graph.add(from_metric(point))
    graph.add(from_anomaly(anomaly.to_payload()))
    correlation = build_live_correlation([anomaly.to_payload()], "00000000-0000-0000-0000-000000000001")
    result, events = rca_and_emit(graph, correlation, incident_id="00000000-0000-0000-0000-000000000002")
    assert events[-1]["event_type"] == "RCA_RESULT"
    assert all(event["event_type"] == "EVIDENCE_ADDED" for event in events[:-1])
    assert result.payload["confidence_state"] != "CONFIDENT"
    assert result.payload["primary_suspect"] is None or result.payload["primary_suspect"] == "ii-product-service"
    assert any("topology is unavailable" in item for item in result.payload["missing_evidence"])
    for event in events:
        contracts.validate_event(event)
    cited = {ref for hypothesis in result.payload["hypotheses"] for ref in hypothesis["evidence_refs"]}
    assert cited <= {e.evidence_id for e in graph.all()}


def test_live_evidence_graph_reconstructs_stored_rows_without_reserved_metadata():
    points, anomaly = sample_anomaly()
    metric = from_metric(next(p for p in points if p.metric_id in anomaly.evidence_refs))
    row = {"id": metric.evidence_id, "evidence_type": metric.evidence_type, "source_ref": metric.source_ref,
           "weight": metric.weight, "payload": {**metric.payload, "_summary": metric.summary,
           "_observed_at": metric.observed_at, "_confidence": metric.confidence}, "provenance": metric.provenance}
    graph = build_live_evidence_graph([row], [anomaly.to_payload()])
    assert graph.get(metric.evidence_id).payload == metric.payload
    assert graph.get(anomaly.anomaly_id) is not None


def test_worker_has_global_lock_and_skips_terminal_or_already_rca_incidents():
    source = (ROOT / "services/incident-platform/ii_platform/detection/live_rca.py").read_text()
    assert "pg_try_advisory_lock" in source
    assert "pg_advisory_unlock" in source
    assert "NOT EXISTS (SELECT 1 FROM incident_events r" in source
    assert "a.payload->>\'provenance\'=\'observed\'" in source
    assert "status NOT IN ('RESOLVED','FALSE_POSITIVE')" in source


def test_api_lifecycle_starts_and_cancels_rca_worker():
    source = (ROOT / "services/incident-platform/ii_platform/api/app.py").read_text()
    assert "II_LIVE_RCA_ENABLED" in source
    assert "live_rca_loop(app)" in source
    assert "rca_task.cancel()" in source


def test_catalog_is_not_promoted_to_observed_topology():
    source = (ROOT / "services/incident-platform/ii_platform/detection/live_rca.py").read_text()
    assert "Correlator(topology=topology)" in source
    assert "_latest_discovered_topology" in source
    assert "service_catalog.json" not in source


def test_live_evidence_graph_preserves_existing_stage29_anomaly_evidence_shape():
    from ii_platform.detection.live import anomaly_to_evidence
    _points, anomaly = sample_anomaly()
    stored = anomaly_to_evidence(anomaly, ["metric-evidence-a", "metric-evidence-b"])
    row = {"id": stored.evidence_id, "evidence_type": stored.evidence_type, "source_ref": stored.source_ref,
           "weight": stored.weight, "payload": {**stored.payload, "_summary": stored.summary,
           "_observed_at": stored.observed_at, "_confidence": stored.confidence}, "provenance": stored.provenance}
    graph = build_live_evidence_graph([row], [anomaly.to_payload()])
    assert len(graph.by_type("anomaly")) == 1
    assert graph.get(stored.evidence_id).payload["metric_evidence_refs"] == ["metric-evidence-a", "metric-evidence-b"]


def test_live_rca_ignores_legacy_noncanonical_topology_projection_rows():
    _points, anomaly = sample_anomaly()
    legacy = {"id": "not-a-deterministic-evidence-id", "evidence_type": "topology_edge",
              "source_ref": "ii-product-service->db:5432", "weight": None,
              "payload": {"_summary": "legacy topology projection", "_observed_at": stamp(620),
                          "_confidence": None, "source": "ii-product-service", "target": "db", "status": "ACTIVE"},
              "provenance": "observed"}
    graph = build_live_evidence_graph([legacy], [anomaly.to_payload()])
    assert graph.by_type("topology_edge") == []
    assert graph.get(anomaly.anomaly_id) is not None


def test_live_correlation_rejects_simulated_anomaly_payloads():
    _points, anomaly = sample_anomaly()
    payload = anomaly.to_payload()
    payload["provenance"] = "simulated"
    try:
        build_live_correlation([payload], "00000000-0000-0000-0000-000000000001")
    except ValueError as exc:
        assert "observed" in str(exc)
    else:
        raise AssertionError("simulated anomaly entered live RCA")
