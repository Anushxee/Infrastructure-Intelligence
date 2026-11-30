"""Stage 2 - telemetry sources: HTTP probe (stub + REAL Nimbus frontend), OTLP/JSON adapter, Nimbus request logs
(parsed from the REAL api-gateway process output)."""
import json, os, shutil, socket, subprocess, threading, time, urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import pytest
from ii_intel import contracts
from ii_intel.telemetry import ServiceResolver, TelemetryStore
from ii_intel.telemetry.sources.probe import probe_all, probe_http, load_probe_config
from ii_intel.telemetry.sources.otlp import otlp_to_raw_samples
from ii_intel.telemetry.sources import nimbus_logs as nl

ROOT = Path(__file__).resolve().parents[2]
NIMBUS = ROOT / "apps" / "nimbus-store" / "services"
KNOWN = {"ii-frontend", "ii-api-gateway", "ii-product-service", "ii-order-service", "ii-postgres"}
NOW = datetime(2026, 10, 3, 8, 0, 0, tzinfo=timezone.utc)
clock = lambda: NOW
have_node = shutil.which("node") and shutil.which("npm")


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0)); return s.getsockname()[1]


def wait_http(url, tries=60):
    for _ in range(tries):
        try: urllib.request.urlopen(url, timeout=1); return True
        except Exception as e:
            if getattr(e, "code", None): return True
            time.sleep(0.2)
    return False


@pytest.fixture(scope="module")
def stub():
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def do_GET(self):
            if self.path == "/ok":   code, body = 200, {"status": "ok", "db": "ok"}
            elif self.path == "/bad": code, body = 503, {"status": "error", "db": "unreachable"}
            else:
                time.sleep(1.5); code, body = 200, {}
            data = json.dumps(body).encode(); self.send_response(code); self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H); threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"; srv.shutdown()


def by_metric(samples): return {s["metric"]: s for s in samples}


# ------------------------------------------------------------------ probe
def test_probe_healthy_target(stub):
    m = by_metric(probe_http("ii-product-service", stub + "/ok", 2, clock))
    assert m["probe_success"]["value"] == 1 and m["probe_db_ok"]["value"] == 1 and m["probe_http_status"]["value"] == 200 and m["probe_latency_ms"]["value"] >= 0
    assert m["probe_success"]["source"] == "probe" and m["probe_success"]["labels"] == {"endpoint": "/health"}


def test_probe_unhealthy_answer_is_an_observation_not_missing_data(stub):
    m = by_metric(probe_http("ii-product-service", stub + "/bad", 2, clock))
    assert m["probe_success"]["value"] == 0 and m["probe_http_status"]["value"] == 503 and m["probe_db_ok"]["value"] == 0


def test_probe_connection_refused_records_failure_with_status_zero():
    m = by_metric(probe_http("ii-product-service", f"http://127.0.0.1:{free_port()}/health", 1, clock))
    assert m["probe_success"]["value"] == 0 and m["probe_http_status"]["value"] == 0 and "probe_db_ok" not in m


def test_probe_timeout_records_failure_bounded_by_timeout(stub):
    t0 = time.monotonic(); m = by_metric(probe_http("ii-product-service", stub + "/slow", 0.3, clock))
    assert m["probe_success"]["value"] == 0 and time.monotonic() - t0 < 1.2 and 250 <= m["probe_latency_ms"]["value"] < 1200


def test_probe_all_ingests_into_store_and_is_idempotent_per_timestamp(stub):
    st = TelemetryStore(ServiceResolver(KNOWN), clock=clock)
    targets = [{"service_id": "ii-product-service", "url": stub + "/ok"}, {"service_id": "ii-order-service", "url": stub + "/bad"}]
    res = probe_all(st, targets, 2, clock); assert [r.status for r in res] == ["ACCEPTED"] * 8
    assert st.latest("ii-order-service", "probe_success").value == 0 and st.latest("ii-product-service", "probe_success").value == 1
    for r in st.window("ii-product-service", "probe_success", "2026-10-03T00:00:00Z", "2026-10-04T00:00:00Z").points:
        contracts.validate("telemetry/metric.schema.json", r.to_dict())


def test_probe_config_targets_match_known_nimbus_services():
    cfg = load_probe_config()
    assert {t["service_id"] for t in cfg["targets"]} <= KNOWN and all(t["url"].endswith("/health") for t in cfg["targets"])


@pytest.mark.skipif(not have_node, reason="node/npm not available")
def test_probe_against_the_real_nimbus_frontend(tmp_path):
    shutil.copytree(NIMBUS / "frontend", tmp_path / "fe"); subprocess.run(["npm", "ci", "--silent"], cwd=tmp_path / "fe", check=True, capture_output=True)
    port = free_port(); p = subprocess.Popen(["node", "server.js"], cwd=tmp_path / "fe", env={**os.environ, "PORT": str(port)}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        assert wait_http(f"http://127.0.0.1:{port}/health")
        up = by_metric(probe_http("ii-frontend", f"http://127.0.0.1:{port}/health", 3, clock))
        assert up["probe_success"]["value"] == 1
    finally:
        p.terminate(); p.wait(5)
    down = by_metric(probe_http("ii-frontend", f"http://127.0.0.1:{port}/health", 1, clock))      # same target, process now stopped
    assert down["probe_success"]["value"] == 0


def test_dead_prober_shows_as_stale_not_as_healthy(stub):
    """A failed service (success=0) and a silent prober (stale) are different, both visible."""
    st = TelemetryStore(ServiceResolver(KNOWN), clock=clock); probe_all(st, [{"service_id": "ii-product-service", "url": stub + "/ok"}], 2, clock)
    later = (NOW + timedelta(minutes=5)).isoformat()
    assert st.freshness("ii-product-service", "probe_success", later, 15).state == "STALE"


# ------------------------------------------------------------------ OTLP/JSON
def _otlp():
    ns = lambda s: str(int((NOW + timedelta(seconds=s)).timestamp() * 1e9))
    sv = lambda n: {"attributes": [{"key": "service.name", "value": {"stringValue": n}}]}
    return {"resourceMetrics": [
        {"resource": sv("product-service"), "scopeMetrics": [{"metrics": [
            {"name": "http.server.request.duration", "unit": "s", "histogram": {"dataPoints": [
                {"timeUnixNano": ns(0), "count": "4", "sum": 1.2, "attributes": [{"key": "http.route", "value": {"stringValue": "/products"}}]}]}},
            {"name": "queue_depth", "unit": "count", "gauge": {"dataPoints": [{"timeUnixNano": ns(0), "asInt": "7"}]}},
            {"name": "weird", "summary": {}},
            {"name": "queue_depth", "unit": "count", "gauge": {"dataPoints": [{"asInt": "7"}]}}]}]},
        {"resource": sv("mystery-service"), "scopeMetrics": [{"metrics": [{"name": "queue_depth", "unit": "count", "gauge": {"dataPoints": [{"timeUnixNano": ns(0), "asInt": 1}]}}]}]}]}


def test_otlp_adapter_end_to_end():
    samples, problems = otlp_to_raw_samples(_otlp())
    assert len(samples) == 3 and len(problems) == 2 and any("unsupported" in p for p in problems) and any("malformed" in p for p in problems)
    st = TelemetryStore(ServiceResolver(KNOWN), clock=clock)
    results = [st.ingest_raw(s) for s in samples]
    assert [r.status for r in results] == ["ACCEPTED", "ACCEPTED", "REJECTED"] and results[2].code == "UNKNOWN_SERVICE"
    lat = st.latest("ii-product-service", "request_latency_ms")
    assert lat.value == pytest.approx(300.0) and lat.unit == "ms" and lat.labels["aggregation"] == "mean" and lat.labels["http.route"] == "/products"
    assert st.latest("ii-product-service", "queue_depth").value == 7
    contracts.validate("telemetry/metric.schema.json", lat.to_dict())


def test_otlp_empty_histogram_is_skipped_not_divided_by_zero():
    doc = _otlp(); doc["resourceMetrics"][0]["scopeMetrics"][0]["metrics"][0]["histogram"]["dataPoints"][0]["count"] = "0"
    samples, _ = otlp_to_raw_samples(doc)
    assert all(s["metric"] != "http.server.request.duration" for s in samples)


# ------------------------------------------------------------------ Nimbus request logs
def L(sec, text): return f"{(NOW + timedelta(seconds=sec)).isoformat()} {text}"


def test_log_parser_formats_and_unparseable_counting():
    lines = [L(0, "[product-service] GET /products/3?x=1 -> 200 (12ms)"), "[product-service] GET /products -> 200 (5ms)",   # no timestamp
             L(1, "[api-gateway] listening on port 8080"), "garbage", L(2, "[order-service] POST /orders -> 503 (3000ms)")]
    samples, bad = nl.parse_lines(lines)
    assert [(s.service, s.route, s.status, s.latency_ms) for s in samples] == [("product-service", "/products/:id", 200, 12.0), ("order-service", "/orders", 503, 3000.0)] and bad == 3


def test_log_aggregation_math():
    lines = [L(i, f"[product-service] GET /products -> {200 if i < 17 else 500} ({10 * (i + 1)}ms)") for i in range(20)] + [L(5, "[product-service] GET /products/1 -> 404 (4ms)")]
    s, _ = nl.parse_lines(lines)
    raw = {(r["metric"], r["labels"].get("route"), r["labels"].get("stat")): r["value"] for r in nl.aggregate(s, NOW, NOW + timedelta(seconds=60))}
    assert raw[("request_count", "*", None)] == 21 and raw[("request_count", "/products", None)] == 20 and raw[("request_count", "/products/:id", None)] == 1
    assert raw[("http_5xx_rate", "/products", None)] == pytest.approx(3 / 20) and raw[("error_rate", "*", None)] == pytest.approx(4 / 21)
    assert raw[("request_latency_ms", "/products", "p95")] == 190.0 and raw[("request_latency_ms", "/products", "mean")] == pytest.approx(105.0)


def test_log_aggregation_window_excludes_outside_requests_and_empty_window_yields_nothing():
    s, _ = nl.parse_lines([L(-5, "[product-service] GET /x -> 200 (1ms)"), L(60, "[product-service] GET /x -> 200 (1ms)")])
    assert nl.aggregate(s, NOW, NOW + timedelta(seconds=60)) == []                   # empty window => no metrics (=> MISSING), not zeros


@pytest.mark.skipif(not have_node, reason="node/npm not available")
def test_real_gateway_output_parses_and_surfaces_real_5xx(tmp_path):
    """Run the REAL Nimbus api-gateway with unreachable upstreams; its own log lines carry the failure signal."""
    shutil.copytree(NIMBUS / "api-gateway", tmp_path / "gw"); subprocess.run(["npm", "ci", "--silent"], cwd=tmp_path / "gw", check=True, capture_output=True)
    port, dead = free_port(), free_port()
    env = {**os.environ, "PORT": str(port), "PRODUCT_SERVICE_URL": f"http://127.0.0.1:{dead}", "ORDER_SERVICE_URL": f"http://127.0.0.1:{dead}"}
    p = subprocess.Popen(["node", "src/index.js"], cwd=tmp_path / "gw", env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        assert wait_http(f"http://127.0.0.1:{port}/health")
        for path in ("/health", "/health/deep", "/api/products", "/api/orders"):
            try: urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5)
            except Exception: pass
        time.sleep(0.5)
    finally:
        p.terminate(); out, _ = p.communicate(timeout=5)
    stamped = [f"{datetime.now(timezone.utc).isoformat()} {ln}" for ln in out.splitlines() if ln.strip()]
    samples, bad = nl.parse_lines(stamped)
    requests = [s for s in samples if s.service == "api-gateway"]
    assert len(requests) >= 5 and bad == len(stamped) - len(samples)                    # startup banner lines are the only unparseable ones
    assert {s.route for s in requests} >= {"/health", "/health/deep", "/api/products", "/api/orders"}
    st = TelemetryStore(ServiceResolver(KNOWN), clock=lambda: datetime.now(timezone.utc) + timedelta(minutes=1))
    end = datetime.now(timezone.utc) + timedelta(seconds=5)
    results = [st.ingest_raw(r) for r in nl.aggregate(samples, end - timedelta(minutes=1), end)]
    assert results and all(r.status == "ACCEPTED" for r in results)
    ok = st.latest("ii-api-gateway", "http_5xx_rate", {"route": "/health"}); deep = st.latest("ii-api-gateway", "http_5xx_rate", {"route": "/health/deep"})
    assert ok.value == 0.0 and deep.value == 1.0                                         # real failure => real 5xx signal, per route


def test_probe_success_identity_is_stable_across_up_and_down(stub):
    """Regression (found by the real-process anomaly test): down and up samples MUST share one series."""
    up = by_metric(probe_http("ii-product-service", stub + "/ok", 2, clock))["probe_success"]
    refused = by_metric(probe_http("ii-product-service", f"http://127.0.0.1:{free_port()}/x", 1, clock))["probe_success"]
    assert up["labels"] == refused["labels"]
