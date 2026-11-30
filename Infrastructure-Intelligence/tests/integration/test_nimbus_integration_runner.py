"""Offline safety tests for the disposable Nimbus integration runner."""
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RUNNER = ROOT / "scripts/nimbus/nimbus_integration.py"


def load_runner():
    spec = importlib.util.spec_from_file_location("nimbus_integration_runner", RUNNER)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


def test_disposable_override_uses_unique_container_names():
    runner = load_runner()
    ports = {"postgres": 15432, "product": 14001, "order": 14002,
             "gateway": 18080, "frontend": 13000}
    project = "nimbus-it-unit-test"
    rendered = runner.render_override(ports, project)
    for suffix in ("postgres", "product-service", "order-service", "api-gateway", "frontend"):
        assert f'container_name: "{project}-{suffix}"' in rendered
    assert "container_name: null" not in rendered


def test_disposable_override_disables_http_fault_injection():
    runner = load_runner()
    ports = {"postgres": 15432, "product": 14001, "order": 14002,
             "gateway": 18080, "frontend": 13000}
    rendered = runner.render_override(ports, "nimbus-it-unit-test")
    assert rendered.count('II_HTTP_FAULTS_ENABLED: "0"') == 3
    assert rendered.count('II_HTTP_FAULT_TOKEN: ""') == 3


def test_disposable_override_binds_test_ports_to_loopback_only():
    runner = load_runner()
    ports = {"postgres": 25432, "product": 24001, "order": 24002,
             "gateway": 28080, "frontend": 23000}
    rendered = runner.render_override(ports, "nimbus-it-unit-test")
    assert rendered.count('"127.0.0.1:') == 5
    # Compose must replace the base file's fixed host-port mappings (not merge them).
    assert rendered.count('ports: !override') == 5
