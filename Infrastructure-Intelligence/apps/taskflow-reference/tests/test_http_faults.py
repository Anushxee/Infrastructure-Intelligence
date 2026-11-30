from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.http_faults import HttpFaultController

TOKEN = "test-token-that-is-long-enough-123456"


def build_app(enabled=True):
    app = FastAPI()
    controller = HttpFaultController("test-service", {
        "II_HTTP_FAULTS_ENABLED": "1" if enabled else "0",
        "II_HTTP_FAULT_TOKEN": TOKEN if enabled else "",
    })
    controller.install(app)

    @app.get("/business")
    async def business():
        return {"ok": True}

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    return app, controller


def test_control_routes_hidden_when_disabled():
    app, _ = build_app(False)
    response = TestClient(app).post("/__faults/activate", json={"mode": "latency", "duration_seconds": 5})
    assert response.status_code == 404


def test_activation_requires_bearer_token_and_valid_bounds():
    app, _ = build_app()
    client = TestClient(app)
    payload = {"mode": "latency", "duration_seconds": 5, "delay_ms": 300}
    assert client.post("/__faults/activate", json=payload).status_code == 403
    headers = {"Authorization": f"Bearer {TOKEN}"}
    assert client.post("/__faults/activate", json={**payload, "duration_seconds": 30}, headers=headers).status_code == 400


def test_latency_fault_applies_to_business_path_but_not_health():
    app, controller = build_app()
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {TOKEN}"}
    response = client.post("/__faults/activate", json={"mode": "latency", "duration_seconds": 5, "delay_ms": 100}, headers=headers)
    assert response.status_code == 200
    assert controller.current()["mode"] == "latency"
    assert client.get("/health").status_code == 200
    assert client.get("/business").status_code == 200
    stopped = client.post("/__faults/deactivate", headers=headers)
    assert stopped.json()["was_active"] is True
    assert controller.current() is None


def test_http_5xx_fault_returns_service_unavailable():
    app, _ = build_app()
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {TOKEN}"}
    response = client.post("/__faults/activate", json={"mode": "http_5xx", "duration_seconds": 5, "error_rate": 1.0}, headers=headers)
    assert response.status_code == 200
    assert client.get("/business").status_code == 503


def test_metrics_observe_injected_503_response():
    from app.observability import install_metrics

    app = FastAPI()
    metrics = install_metrics(app, "test-service")
    controller = HttpFaultController("test-service", {
        "II_HTTP_FAULTS_ENABLED": "1",
        "II_HTTP_FAULT_TOKEN": TOKEN,
    })
    controller.install(app, metrics)

    @app.get("/business")
    async def business():
        return {"ok": True}

    client = TestClient(app)
    headers = {"Authorization": f"Bearer {TOKEN}"}
    client.post("/__faults/activate", json={"mode": "http_5xx", "duration_seconds": 5, "error_rate": 1.0}, headers=headers)
    assert client.get("/business").status_code == 503
    rendered = metrics.render()
    assert 'ii_app_error_rate_ratio{service_id="test-service"} 1.0' in rendered
    assert 'ii_app_requests_total{service_id="test-service"} 1' in rendered


def test_latency_fault_delays_business_response_and_records_latency():
    import time
    from app.observability import install_metrics

    app = FastAPI()
    metrics = install_metrics(app, "test-service")
    controller = HttpFaultController("test-service", {
        "II_HTTP_FAULTS_ENABLED": "1",
        "II_HTTP_FAULT_TOKEN": TOKEN,
    })
    controller.install(app, metrics)

    @app.get("/business")
    async def business():
        return {"ok": True}

    client = TestClient(app)
    headers = {"Authorization": f"Bearer {TOKEN}"}
    activated = client.post("/__faults/activate", json={
        "mode": "latency", "duration_seconds": 5, "delay_ms": 150,
    }, headers=headers)
    assert activated.status_code == 200

    started = time.perf_counter()
    response = client.get("/business")
    elapsed = time.perf_counter() - started

    assert response.status_code == 200
    assert elapsed >= 0.12
    assert 'ii_app_request_latency_ms{service_id="test-service"}' in metrics.render()
