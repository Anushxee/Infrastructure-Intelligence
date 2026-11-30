from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import sys
import yaml

ROOT = Path(__file__).resolve().parents[2]


def load_compose(path: str) -> dict:
    return yaml.safe_load((ROOT / path).read_text(encoding="utf-8"))


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def test_all_compose_host_ports_are_loopback_bound_and_configurable():
    for path in ("docker-compose.yml", "apps/nimbus-store/docker-compose.yml", "apps/taskflow-reference/docker-compose.yml"):
        compose = load_compose(path)
        for service in compose["services"].values():
            for port in service.get("ports", []):
                assert "${II_BIND_ADDRESS:-127.0.0.1}" in port, (path, port)
                assert "${" in port, (path, port)


def test_common_conflicting_ports_are_not_default_host_ports():
    env = (ROOT / ".env.example").read_text(encoding="utf-8")
    forbidden = {"8000", "8001", "8002", "5432", "5433", "6379"}
    configured = {}
    for line in env.splitlines():
        if "=" not in line or line.lstrip().startswith("#"):
            continue
        key, value = line.split("=", 1)
        if key.endswith("_PORT"):
            configured[key] = value.strip()
    assert forbidden.isdisjoint(configured.values())
    assert configured["II_API_PORT"] == "18000"
    assert configured["II_POSTGRES_PORT"] == "15434"
    assert configured["II_REDIS_PORT"] == "16380"
    assert configured["NIMBUS_POSTGRES_PORT"] == "15432"
    assert configured["TASKFLOW_POSTGRES_PORT"] == "15433"


def test_live_check_resolves_overridden_application_ports(monkeypatch):
    checker = load_module("port_test_live_stack_check", ROOT / "scripts/demo/live_stack_check.py")
    monkeypatch.setenv("NIMBUS_PRODUCT_PORT", "24001")
    monkeypatch.setenv("TASKFLOW_AUTH_PORT", "28001")
    targets = dict(checker.app_targets())
    assert targets["ii-product-service"].endswith(":24001")
    assert targets["taskflow-auth-service"].endswith(":28001")


def test_fault_campaign_resolves_overridden_ports(monkeypatch):
    campaign = load_module("port_test_fault_campaign", ROOT / "scripts/demo/fault_campaign.py")
    monkeypatch.setenv("NIMBUS_GATEWAY_PORT", "28080")
    targets = {target.service_id: target.base_url for target in campaign.build_targets()}
    assert targets["ii-api-gateway"].endswith(":28080")


def test_port_checker_detects_duplicate_configured_ports(monkeypatch):
    checker = load_module("port_test_check_host_ports", ROOT / "scripts/demo/check_host_ports.py")
    for key, value in checker.DEFAULTS.items():
        monkeypatch.setenv(key, str(value))
    monkeypatch.setenv("TASKFLOW_FRONTEND_PORT", os.getenv("II_API_PORT"))
    failures = checker.check_ports()
    assert any(key == "TASKFLOW_FRONTEND_PORT" and "duplicates" in reason for key, _port, reason in failures)


def test_port_checker_reports_a_port_already_in_use(monkeypatch):
    import socket
    checker = load_module("port_test_busy_check_host_ports", ROOT / "scripts/demo/check_host_ports.py")
    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    blocker.bind(("127.0.0.1", 0))
    blocker.listen(1)
    busy_port = blocker.getsockname()[1]
    try:
        for key, value in checker.DEFAULTS.items():
            monkeypatch.setenv(key, str(value))
        monkeypatch.setenv("II_API_PORT", str(busy_port))
        failures = checker.check_ports()
        assert any(key == "II_API_PORT" and port == busy_port and "busy/unavailable" in reason
                   for key, port, reason in failures)
    finally:
        blocker.close()


def test_recovery_verifier_resolves_overridden_service_ports(monkeypatch):
    recovery = load_module("port_test_verify_recovery", ROOT / "scripts/demo/verify_recovery.py")
    monkeypatch.setenv("TASKFLOW_TASK_PORT", "29002")
    targets = recovery.build_targets()
    assert targets["taskflow-task-service"].base_url.endswith(":29002")
