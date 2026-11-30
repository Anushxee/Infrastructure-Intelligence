from pathlib import Path
import importlib.util
import json
import sys

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/otel/prometheus_bridge.py"
spec = importlib.util.spec_from_file_location("ii_prometheus_bridge", SCRIPT)
bridge = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = bridge
spec.loader.exec_module(bridge)


def test_prometheus_parser_maps_only_supported_application_metrics():
    text = '''# HELP ii_app_request_latency_ms latency
# TYPE ii_app_request_latency_ms gauge
ii_app_request_latency_ms{service_id="product-service"} 41.5
ii_app_error_rate_ratio{service_id="product-service"} 0.25
ii_app_request_failure_rate_ratio{service_id="product-service"} 0.35
ii_app_connection_error_rate_ratio{service_id="product-service"} 0.10
ii_app_requests_total{service_id="product-service"} 12
unrelated_metric{foo="bar"} 999
'''
    samples = bridge.parse_prometheus(text)
    assert [(x["metric"], x["unit"], x["value"]) for x in samples] == [
        ("request_latency_ms", "ms", 41.5), ("http_5xx_rate", "ratio", 0.25),
        ("error_rate", "ratio", 0.35), ("connection_error_rate", "ratio", 0.10), ("request_count", "count", 12.0)
    ]
    assert samples[0]["labels"] == {}


def test_parser_preserves_safe_labels_and_ignores_non_finite_values():
    samples = bridge.parse_prometheus('ii_app_request_latency_ms{route="/items\\nnew",method="GET"} 2.5\nii_app_cpu_percent  NaN\n')
    assert len(samples) == 1
    assert samples[0]["labels"] == {"route": "/items\nnew", "method": "GET"}


def test_otlp_document_uses_stable_service_resource_and_timestamp():
    doc = bridge.build_otlp_document("ii-product-service", [{
        "metric": "request_latency_ms", "unit": "ms", "value": 15.0, "labels": {"method": "GET"}
    }], timestamp_ns=123456789)
    resource = doc["resourceMetrics"][0]
    assert resource["resource"]["attributes"][0]["value"]["stringValue"] == "ii-product-service"
    point = resource["scopeMetrics"][0]["metrics"][0]["gauge"]["dataPoints"][0]
    assert point["timeUnixNano"] == "123456789"
    assert point["asDouble"] == 15.0
    assert point["attributes"][0]["key"] == "method"


def test_empty_samples_produce_valid_empty_otlp_document():
    assert bridge.build_otlp_document("ii-product-service", []) == {"resourceMetrics": []}


def test_all_six_targets_use_explicit_known_topology_ids():
    assert len(bridge.TARGETS) == 6
    assert len({service for service, _ in bridge.TARGETS}) == 6
    assert {service for service, _ in bridge.TARGETS} == {
        "ii-product-service", "ii-order-service", "ii-api-gateway",
        "taskflow-auth-service", "taskflow-task-service", "taskflow-api-gateway",
    }


def test_metric_mapping_uses_registered_canonical_names():
    registry = json.loads((ROOT / "shared/constants/metrics.json").read_text())
    for metric, _unit in bridge.METRIC_MAP.values():
        assert metric in registry["metrics"]


def test_scrape_cycle_posts_otlp_json_to_platform_for_each_target(monkeypatch):
    monkeypatch.setattr(bridge, "TOKEN", "unit-test-service-token")
    monkeypatch.setattr(bridge, "TARGETS", (("ii-product-service", "http://product/metrics"), ("ii-order-service", "http://order/metrics")))
    calls = []

    def fake_request(url, *, token="", body=None):
        if body is None:
            return b'ii_app_request_latency_ms 12.5\n'
        calls.append((url, token, json.loads(body.decode())))
        return b'{"accepted":1,"duplicates":0,"rejected":0}'

    monkeypatch.setattr(bridge, "_request", fake_request)
    result = bridge.scrape_once()
    assert result["targets"] == 2 and result["samples"] == 2 and result["accepted"] == 2
    assert len(calls) == 2
    assert all(url == bridge.API_URL and token == "unit-test-service-token" for url, token, _ in calls)
    assert {doc["resourceMetrics"][0]["resource"]["attributes"][0]["value"]["stringValue"] for _, _, doc in calls} == {"ii-product-service", "ii-order-service"}


def test_bridge_payload_round_trips_through_existing_otlp_adapter_and_normalizer():
    from ii_intel.telemetry.models import ServiceResolver, normalize_sample
    from ii_intel.telemetry.sources.otlp import otlp_to_raw_samples

    document = bridge.build_otlp_document("ii-product-service", [{
        "metric": "request_latency_ms", "unit": "ms", "value": 22.0, "labels": {"method": "GET"}
    }], timestamp_ns=1795060800000000000)
    raw, problems = otlp_to_raw_samples(document)
    assert problems == [] and len(raw) == 1
    metric, warnings = normalize_sample(raw[0], resolver=ServiceResolver(known_service_ids={"ii-product-service"}))
    assert metric.service_id == "ii-product-service"
    assert metric.metric == "request_latency_ms" and metric.value == 22.0 and metric.unit == "ms"
    assert metric.labels == {"method": "GET"} and warnings == []


def test_otlp_adapter_reports_malformed_shapes_without_raising():
    from ii_intel.telemetry.sources.otlp import otlp_to_raw_samples

    samples, problems = otlp_to_raw_samples({"resourceMetrics": [None, {"resource": [], "scopeMetrics": "bad"}]})
    assert samples == []
    assert len(problems) == 2


def test_optional_hmac_signature_matches_platform_canonical_format():
    import hashlib
    import hmac
    body = b'{"resourceMetrics":[]}'
    headers = bridge.signing_headers("POST", "http://api:8000/v1/metrics?z=2&a=1", body,
                                     key_id="bridge-k1", secret="s" * 32,
                                     timestamp=1700000000, nonce="abcdefghijklmnop")
    canonical = "\n".join(("II-HMAC-SHA256-V1", "POST", "/v1/metrics", "a=1&z=2", "1700000000",
                           "abcdefghijklmnop", hashlib.sha256(body).hexdigest()))
    expected = hmac.new(("s" * 32).encode(), canonical.encode(), hashlib.sha256).hexdigest()
    assert headers == {"X-II-Key-Id": "bridge-k1", "X-II-Timestamp": "1700000000",
                       "X-II-Nonce": "abcdefghijklmnop", "X-II-Signature": expected}


def test_nimbus_scrape_targets_resolve_to_actual_compose_container_names():
    targets = dict(bridge.TARGETS)
    assert targets["ii-product-service"].startswith("http://nimbus-store-product-service:")
    assert targets["ii-order-service"].startswith("http://nimbus-store-order-service:")
    assert targets["ii-api-gateway"].startswith("http://nimbus-store-api-gateway:")
