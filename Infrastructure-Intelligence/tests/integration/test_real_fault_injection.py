import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from ii_platform.api import fault_routes


def test_fault_targets_are_fixed_to_three_nimbus_app_services():
    assert set(fault_routes.TARGETS) == {"ii-product-service", "ii-order-service", "ii-api-gateway"}
    assert all(target["base_url"].startswith("http://nimbus-store-") for target in fault_routes.TARGETS.values())
    assert all(set(target["modes"]) == {"latency", "http_5xx", "connection_error", "cpu_stress"} for target in fault_routes.TARGETS.values())


def test_fault_request_enforces_allowlist_duration_reason_and_explicit_acknowledgement():
    good = {"target_id": "ii-product-service", "mode": "latency", "duration_seconds": 30,
            "delay_ms": 750, "reason": "Validate observed latency detection", "acknowledge_real_impact": True}
    assert fault_routes.FaultStart(**good).duration_seconds == 30
    with pytest.raises(ValidationError):
        fault_routes.FaultStart(**{**good, "target_id": "arbitrary-container"})
    with pytest.raises(ValidationError):
        fault_routes.FaultStart(**{**good, "duration_seconds": 61})
    with pytest.raises(ValidationError):
        fault_routes.FaultStart(**{**good, "reason": "short"})


def test_fault_injection_is_blocked_in_production_even_if_switch_is_true(monkeypatch):
    monkeypatch.setenv("II_FAULT_INJECTION_ENABLED", "true")
    monkeypatch.setenv("II_FAULT_INJECTION_ENV", "production")
    monkeypatch.setenv("II_HTTP_FAULT_TOKEN", "x" * 48)
    assert fault_routes._enabled() is False
    with pytest.raises(HTTPException) as exc:
        fault_routes._require_enabled()
    assert exc.value.status_code == 403


def test_fault_injection_requires_explicit_opt_in_and_shared_secret(monkeypatch):
    monkeypatch.setenv("II_FAULT_INJECTION_ENV", "development")
    monkeypatch.setenv("II_FAULT_INJECTION_ENABLED", "false")
    monkeypatch.setenv("II_HTTP_FAULT_TOKEN", "x" * 48)
    assert fault_routes._enabled() is False
    monkeypatch.setenv("II_FAULT_INJECTION_ENABLED", "true")
    monkeypatch.setenv("II_HTTP_FAULT_TOKEN", "short")
    assert fault_routes._enabled() is True
    with pytest.raises(HTTPException) as exc:
        fault_routes._require_enabled()
    assert exc.value.status_code == 503
