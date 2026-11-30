from __future__ import annotations

from datetime import datetime, timedelta, timezone
import importlib.util
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/demo/verify_recovery.py"
spec = importlib.util.spec_from_file_location("ii_live_recovery_verifier", SCRIPT)
verifier = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = verifier
spec.loader.exec_module(verifier)


class FakeHttp:
    def __init__(self, *, status="RECOVERY_VERIFY", service_ids=None, local_rate=0.0, persisted_rate=0.0):
        self.status = status
        self.service_ids = service_ids or ["ii-product-service"]
        self.local_rate = local_rate
        self.persisted_rate = persisted_rate
        self.telemetry_reads = 0
        self.events = []

    def __call__(self, url, *, token="", method="GET", payload=None, timeout=4.0):
        if url.endswith("/api/incidents/00000000-0000-4000-8000-000000000001"):
            return 200, {"incident": {"status": self.status, "affected_services": self.service_ids}}
        if url.endswith("/health"):
            return 200, {"status": "ok"}
        if url.endswith("/metrics"):
            return 200, f'ii_app_error_rate_ratio{{service_id="x"}} {self.local_rate}\n'
        if "/api/telemetry/metrics?" in url:
            self.telemetry_reads += 1
            ts = datetime(2026, 11, 19, 0, 0, self.telemetry_reads, tzinfo=timezone.utc).isoformat()
            return 200, {"items": [{"observed_at": ts, "value": self.persisted_rate}]}
        if url.endswith("/api/events") and method == "POST":
            self.events.append(payload)
            return 201, {"outcome": "ATTACHED", "event_id": payload["event_id"]}
        raise AssertionError((url, method))


def fixed_clock():
    base = datetime(2026, 11, 19, 0, 0, 0, tzinfo=timezone.utc)
    counter = iter([base, base + timedelta(seconds=1), base + timedelta(seconds=16), base + timedelta(seconds=31), base + timedelta(seconds=31)])
    return lambda: next(counter)


def run(fake):
    return verifier.verify_recovery(
        "00000000-0000-4000-8000-000000000001", api_url="http://platform", read_token="r" * 24,
        ingest_token="i" * 24, samples=3, interval_s=1, http=fake, sleep=lambda _s: None, now=fixed_clock())


def test_verified_recovery_requires_health_and_distinct_persisted_low_error_samples():
    fake = FakeHttp()
    result = run(fake)
    assert result["verified"] is True
    assert result["checks_total"] == result["checks_passed"]
    assert len(fake.events) == 1
    event = fake.events[0]
    assert event["event_type"] == "RECOVERY_EVIDENCE"
    assert event["payload"]["scenario_run_id"] is None
    assert event["payload"]["verified"] is True
    assert any(c["check"] == "stability_window" for c in event["payload"]["checks"])


def test_high_persisted_error_rate_records_failed_evidence_not_success():
    fake = FakeHttp(persisted_rate=0.8)
    result = run(fake)
    assert result["verified"] is False
    assert fake.events[0]["payload"]["verified"] is False
    assert any(not c["passed"] and "persisted http_5xx_rate" in c["detail"]
               for c in fake.events[0]["payload"]["checks"])


def test_non_recovery_verify_incident_is_rejected_without_posting_evidence():
    fake = FakeHttp(status="MITIGATING")
    try:
        run(fake)
    except RuntimeError as exc:
        assert "RECOVERY_VERIFY" in str(exc)
    else:
        raise AssertionError("verifier accepted an incident outside RECOVERY_VERIFY")
    assert fake.events == []


def test_unknown_service_is_rejected_instead_of_omitting_a_recovery_check():
    fake = FakeHttp(service_ids=["unmapped-service"])
    try:
        run(fake)
    except RuntimeError as exc:
        assert "no live recovery probe" in str(exc)
    else:
        raise AssertionError("unknown service was accepted")
    assert fake.events == []


def test_failed_local_health_or_metrics_cannot_be_overridden_by_persisted_samples():
    fake = FakeHttp(local_rate=0.9)
    result = run(fake)
    assert result["verified"] is False
    assert any(c["check"] == "telemetry" and not c["passed"] and "local 5xx" in c["detail"]
               for c in fake.events[0]["payload"]["checks"])


def test_prometheus_parser_ignores_help_and_rejects_non_finite_values():
    assert verifier.prometheus_gauge('# HELP x y\nii_app_error_rate_ratio 0.01\n', "ii_app_error_rate_ratio") == 0.01
    assert verifier.prometheus_gauge('ii_app_error_rate_ratio NaN\n', "ii_app_error_rate_ratio") is None


def test_emitted_event_matches_shared_recovery_contract():
    from ii_shared.contracts import validate_event
    fake = FakeHttp()
    run(fake)
    validate_event(fake.events[0])
