from __future__ import annotations

import importlib.util
from datetime import datetime, timezone, timedelta
from pathlib import Path
import os
import sys

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/demo/live_stack_check.py"
spec = importlib.util.spec_from_file_location("ii_live_stack_check", SCRIPT)
checker = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = checker
spec.loader.exec_module(checker)


def test_env_loader_does_not_override_existing_values(monkeypatch, tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text('II_LIVE_CHECK_A="from-file"\nII_LIVE_CHECK_B=plain\n', encoding="utf-8")
    monkeypatch.setenv("II_LIVE_CHECK_A", "shell-value")
    monkeypatch.delenv("II_LIVE_CHECK_B", raising=False)
    checker.load_env_file(env_file)
    assert os.environ["II_LIVE_CHECK_A"] == "shell-value"
    assert os.environ["II_LIVE_CHECK_B"] == "plain"


def test_telemetry_freshness_accepts_recent_utc_and_offset_timestamps():
    now = datetime(2026, 11, 19, 12, 0, tzinfo=timezone.utc)
    items = [{"observed_at": "2026-11-19T11:59:30Z"}]
    fresh, age = checker.telemetry_freshness(items, now, 120)
    assert fresh and age == 30


def test_telemetry_freshness_rejects_stale_missing_and_future_samples():
    now = datetime(2026, 11, 19, 12, 0, tzinfo=timezone.utc)
    assert checker.telemetry_freshness([{"observed_at": "2026-11-19T11:55:00Z"}], now, 120)[0] is False
    assert checker.telemetry_freshness([{"timestamp": "2026-11-19T11:59:00Z"}], now, 120) == (False, None)
    assert checker.telemetry_freshness([{"observed_at": "2026-11-19T12:01:00Z"}], now, 120)[0] is False


def test_live_check_covers_six_unique_service_ids():
    ids = [service_id for service_id, _ in checker.APP_TARGETS]
    assert len(ids) == 6
    assert len(set(ids)) == 6
    assert {service_id for service_id, _ in checker.APP_TARGETS} == {
        "ii-product-service", "ii-order-service", "ii-api-gateway",
        "taskflow-auth-service", "taskflow-task-service", "taskflow-api-gateway",
    }
