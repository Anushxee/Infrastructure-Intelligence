"""Stage 29 tests: pure live-detector decisions and durable-worker wiring."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

from ii_intel.telemetry.models import Metric
from ii_platform.detection.live import evaluate_points, series_hash, DETECTABLE_METRICS, anomaly_to_evidence
from ii_intel.anomaly.zscore import ZScoreDetector

ROOT = Path(__file__).resolve().parents[2]
T0 = datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc)


def stamp(seconds: int) -> str:
    return (T0 + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")


def make_points(baseline=40, anomaly=(1.0, 1.0), recovery=()):
    rows = []
    for i in range(baseline):
        rows.append(Metric(f"base-{i}", "ii-product-service", "http_5xx_rate", 0.0, "ratio",
                           stamp(i * 15), {}, "application"))
    for i, value in enumerate(anomaly):
        rows.append(Metric(f"fault-{i}", "ii-product-service", "http_5xx_rate", value, "ratio",
                           stamp(615 + i * 15), {}, "application"))
    for i, value in enumerate(recovery):
        rows.append(Metric(f"clear-{i}", "ii-product-service", "http_5xx_rate", value, "ratio",
                           stamp(645 + i * 15), {}, "application"))
    return rows


def test_observed_series_with_confirmed_breach_produces_anomaly():
    points = make_points()
    status, baseline, anomaly, detail = evaluate_points(points, stamp(630))
    assert status == "ANOMALY", detail
    assert baseline is not None and baseline.sample_count == 38
    assert anomaly is not None
    assert anomaly.service_id == "ii-product-service"
    assert anomaly.metric == "http_5xx_rate"
    assert anomaly.provenance == "observed"
    assert set(anomaly.evidence_refs) == {"fault-0", "fault-1"}


def test_active_episode_uses_frozen_baseline_and_does_not_emit_another_anomaly():
    detector = ZScoreDetector()
    _status, baseline, anomaly, _ = evaluate_points(make_points(), stamp(630), detector=detector)
    assert anomaly is not None and baseline is not None
    status, same_baseline, next_anomaly, _ = evaluate_points(make_points(anomaly=(1.0, 1.0, 1.0)), stamp(645),
                                                               active_baseline={**baseline.to_dict(), "floored": baseline.floored}, detector=detector)
    assert status == "ONGOING"
    assert same_baseline == baseline
    assert next_anomaly is None


def test_no_data_during_active_episode_is_not_misreported_as_recovery():
    detector = ZScoreDetector()
    _status, baseline, anomaly, _ = evaluate_points(make_points(), stamp(630), detector=detector)
    assert anomaly is not None and baseline is not None
    status, frozen, _, detail = evaluate_points(make_points(anomaly=()), stamp(660),
                                                 active_baseline={**baseline.to_dict(), "floored": baseline.floored}, detector=detector)
    assert status == "NO_DATA"
    assert frozen == baseline
    assert "not recovery" in detail


def test_recovery_requires_configured_consecutive_normal_points():
    detector = ZScoreDetector()
    _status, baseline, anomaly, _ = evaluate_points(make_points(), stamp(630), detector=detector)
    assert anomaly is not None and baseline is not None
    status, cleared, _, _ = evaluate_points(make_points(recovery=(0.0, 0.0, 0.0)), stamp(690),
                                             active_baseline={**baseline.to_dict(), "floored": baseline.floored}, detector=detector)
    assert status == "RECOVERED"
    assert cleared is None


def test_series_hash_is_stable_and_label_sensitive():
    a = series_hash("svc", "http_5xx_rate", {"route": "/orders"}, "application")
    b = series_hash("svc", "http_5xx_rate", {"route": "/orders"}, "application")
    c = series_hash("svc", "http_5xx_rate", {"route": "/products"}, "application")
    assert a == b and a != c and len(a) == 64


def test_detector_scope_excludes_simulated_source_and_is_explicit():
    assert "http_5xx_rate" in DETECTABLE_METRICS
    assert "connection_error_rate" in DETECTABLE_METRICS
    source = (ROOT / "services/incident-platform/ii_platform/detection/live.py").read_text()
    assert "source IN ('application','infrastructure','probe','derived')" in source
    assert "simulation" not in source.split("source IN", 1)[1].split("ORDER BY", 1)[0]


def test_worker_is_started_by_api_and_status_endpoint_is_documented():
    app = (ROOT / "services/incident-platform/ii_platform/api/app.py").read_text()
    routes = (ROOT / "services/incident-platform/ii_platform/api/telemetry_routes.py").read_text()
    compose = (ROOT / "docker-compose.yml").read_text()
    migration = (ROOT / "database/migrations/0009_live_detection_state.sql").read_text()
    assert "detection_loop(app)" in app
    assert '"/api/detection/status"' in routes
    assert "II_LIVE_DETECTION_ENABLED" in compose
    assert "live_detection_state" in migration


def test_detector_never_treats_simulated_provenance_as_observed():
    # The worker SQL source allow-list is the trust boundary; this test locks the policy down.
    live = (ROOT / "services/incident-platform/ii_platform/detection/live.py").read_text()
    assert "source IN ('application','infrastructure','probe','derived')" in live
    assert "source IN ('application','infrastructure','probe','derived','simulation')" not in live


def test_live_anomaly_emits_existing_contract_with_observed_provenance():
    from ii_intel.anomaly.events import build_event
    from ii_intel import contracts
    status, _baseline, anomaly, _detail = evaluate_points(make_points(), stamp(630))
    assert status == "ANOMALY" and anomaly is not None
    envelope = build_event(anomaly)
    contracts.validate_event(envelope)
    assert envelope["event_type"] == "ANOMALY_DETECTED"
    assert envelope["payload"]["provenance"] == "observed"


def test_anomaly_evidence_contract_is_built_from_exact_metric_refs():
    from ii_intel.evidence.models import Evidence, make_evidence_id
    from ii_intel.telemetry.evidence import metric_to_evidence
    from ii_intel.rca.pipeline import build_evidence_event
    from ii_intel import contracts
    status, _baseline, anomaly, _detail = evaluate_points(make_points(), stamp(630))
    assert status == "ANOMALY" and anomaly is not None
    metric = next(p for p in make_points() if p.metric_id == anomaly.evidence_refs[0])
    metric_evidence = Evidence.from_dict(metric_to_evidence(metric))
    event = build_evidence_event(metric_evidence, incident_id="00000000-0000-0000-0000-000000000001",
                                 correlation_id="00000000-0000-0000-0000-000000000002", occurred_at=metric.timestamp)
    contracts.validate_event(event)
    assert event["payload"]["evidence_type"] == "metric"
    assert event["payload"]["provenance"] == "observed"
    assert event["payload"]["evidence_id"] == make_evidence_id("metric", metric.metric_id, metric.timestamp)


def test_anomaly_evidence_contract_cites_exact_metric_evidence():
    from ii_intel.rca.pipeline import build_evidence_event
    from ii_intel import contracts
    status, _baseline, anomaly, _detail = evaluate_points(make_points(), stamp(630))
    assert status == "ANOMALY" and anomaly is not None
    metric_refs = [f"metric-evidence-{i}" for i, _ in enumerate(anomaly.evidence_refs)]
    evidence = anomaly_to_evidence(anomaly, metric_refs)
    event = build_evidence_event(evidence, incident_id="00000000-0000-0000-0000-000000000001",
                                 correlation_id="00000000-0000-0000-0000-000000000002", occurred_at=anomaly.window_end)
    contracts.validate_event(event)
    assert event["payload"]["evidence_type"] == "anomaly"
    assert event["payload"]["payload"]["metric_evidence_refs"] == sorted(metric_refs)
