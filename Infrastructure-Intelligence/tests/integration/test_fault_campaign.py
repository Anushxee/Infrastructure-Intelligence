from __future__ import annotations
from pathlib import Path
import importlib.util
import sys

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/demo/fault_campaign.py"
spec = importlib.util.spec_from_file_location("ii_fault_campaign", SCRIPT)
campaign = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = campaign
spec.loader.exec_module(campaign)


class FakeHttp:
    def __init__(self):
        self.active = set()
        self.deactivated = []

    def __call__(self, url, *, method="GET", token="", payload=None, timeout=4.0):
        for target in campaign.TARGETS:
            if url == f"{target.base_url}/__faults/activate":
                self.active.add(target.service_id)
                return 200, {"ok": True, "service": target.service_id}
            if url == f"{target.base_url}/__faults/deactivate":
                self.active.discard(target.service_id)
                self.deactivated.append(target.service_id)
                return 200, {"ok": True}
            if url == f"{target.base_url}/metrics":
                return 200, 'ii_app_error_rate_ratio{service_id="x"} 1.0\n'
            if url == f"{target.base_url}/":
                return (503 if target.service_id in self.active else 404), {"ok": False}
        if "/api/telemetry/metrics?" in url:
            target = next(t for t in campaign.TARGETS if t.service_id in url)
            from datetime import datetime, timezone
            return 200, {"items": [{"service_id": target.service_id, "value": 1.0,
                                    "observed_at": datetime.now(timezone.utc).isoformat()}]}
        raise AssertionError(url)


def test_all_six_services_are_activated_exercised_deactivated_and_persisted():
    fake = FakeHttp()
    results = campaign.run_campaign(campaign.TARGETS, fault_token="f" * 32, viewer="v" * 24,
                                    http=fake, sleep=lambda _seconds: None)
    assert len(results) == 6
    assert len(fake.deactivated) == 6
    assert not fake.active
    assert all(item["local_error_rate"] > 0 for item in results)
    assert all(item["persisted_sample"]["value"] > 0 for item in results)


def test_rejects_short_fault_token_before_any_http_calls():
    calls = []
    try:
        campaign.run_campaign((campaign.TARGETS[0],), fault_token="short", viewer="v" * 24,
                              http=lambda *a, **k: calls.append((a, k)))
    except RuntimeError as exc:
        assert "24 characters" in str(exc)
    else:
        raise AssertionError("short token was accepted")
    assert calls == []


def test_metric_parser_reads_labelled_prometheus_gauge():
    assert campaign.metric_value('# TYPE x gauge\nii_app_error_rate_ratio{service_id="x"} 0.75\n',
                                 "ii_app_error_rate_ratio") == 0.75
    assert campaign.metric_value("# HELP x y\n", "ii_app_error_rate_ratio") is None


def test_env_loader_does_not_override_existing_environment(monkeypatch, tmp_path):
    path = tmp_path / ".env"
    path.write_text("II_CAMPAIGN_TEST=from-file\n", encoding="utf-8")
    monkeypatch.setenv("II_CAMPAIGN_TEST", "already-set")
    campaign.load_env(path)
    import os
    assert os.environ["II_CAMPAIGN_TEST"] == "already-set"


def test_partial_activation_failure_deactivates_previously_activated_services():
    fake = FakeHttp()
    failed_target = campaign.TARGETS[1]

    def fail_second_activation(url, **kwargs):
        if url == f"{failed_target.base_url}/__faults/activate":
            return 403, {"error": "forbidden"}
        return fake(url, **kwargs)

    try:
        campaign.run_campaign(campaign.TARGETS[:2], fault_token="f" * 32, viewer="v" * 24,
                              http=fail_second_activation)
    except RuntimeError as exc:
        assert "could not activate" in str(exc)
    else:
        raise AssertionError("activation failure was not propagated")
    assert fake.active == set()
    assert fake.deactivated == [campaign.TARGETS[0].service_id]


def test_campaign_targets_are_exactly_the_six_deployed_demo_services():
    assert {target.service_id for target in campaign.TARGETS} == {
        "ii-product-service", "ii-order-service", "ii-api-gateway",
        "taskflow-auth-service", "taskflow-task-service", "taskflow-api-gateway",
    }
    assert len({target.base_url for target in campaign.TARGETS}) == 6
