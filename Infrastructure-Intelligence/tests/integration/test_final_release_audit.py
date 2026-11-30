from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/demo/final_release_audit.py"
spec = importlib.util.spec_from_file_location("ii_final_release_audit", SCRIPT)
audit = importlib.util.module_from_spec(spec)
import sys
sys.modules[spec.name] = audit
spec.loader.exec_module(audit)


def test_static_release_contracts_pass_except_worktree_cleanliness_until_commit():
    checks = audit.static_checks()
    failures = [item for item in checks if item["status"] != "PASS" and item["name"] != "working_tree_clean"]
    assert failures == [], failures


def test_six_service_targets_are_present_in_bridge_and_campaign():
    checks = {item["name"]: item for item in audit.static_checks()}
    assert checks["six_service_telemetry_and_fault_coverage"]["status"] == "PASS"


def test_compose_explicitly_enables_both_live_workers():
    checks = {item["name"]: item for item in audit.static_checks()}
    assert checks["live_workers_wired_into_compose"]["status"] == "PASS"


def test_expected_migration_chain_is_complete():
    checks = {item["name"]: item for item in audit.static_checks()}
    assert checks["migration_chain_0001_to_0009"]["status"] == "PASS"
