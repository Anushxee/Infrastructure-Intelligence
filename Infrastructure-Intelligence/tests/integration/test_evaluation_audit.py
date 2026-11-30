from __future__ import annotations
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    import sys
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module

splitter = load("ii_splitter", ROOT / "scripts/test/create_evaluation_split.py")
auditor = load("ii_auditor", ROOT / "scripts/test/audit_evaluation.py")


def test_split_is_deterministic_disjoint_complete_and_category_stratified():
    ids = [f"F{i:02d}" for i in range(1, 51)]
    a = splitter.make_split(ids, seed="audit-test")
    b = splitter.make_split(ids, seed="audit-test")
    assert a == b
    assert set(a["train_ids"]).isdisjoint(a["holdout_ids"])
    assert set(a["train_ids"]) | set(a["holdout_ids"]) == set(ids)
    assert all(v["train"] and v["holdout"] for v in a["categories"].values())
    assert a["independence"]["status"] == "PROSPECTIVE_ONLY"


def test_split_rejects_unknown_duplicate_and_invalid_fraction():
    for call in (lambda: splitter.make_split(["F01", "BAD"], seed="x"),
                 lambda: splitter.make_split(["F01", "F01"], seed="x"),
                 lambda: splitter.make_split(["F01"], seed="x", holdout_fraction=0.8)):
        try:
            call()
        except ValueError:
            pass
        else:
            raise AssertionError("invalid split input accepted")


def test_audit_flags_duplicate_rows_and_inconsistent_denominators():
    doc = {"summary": {"scope": {"evaluated": 2, "execution_mode": {"simulated": 2, "physical": 0}},
                       "verdicts": {"PASS": 1, "PARTIAL": 0, "FAIL": 0},
                       "rca": {"accuracy": {"numerator": 2, "denominator": 2, "rate": 0.5}}},
           "items": [{"scenario_id": "F01"}, {"scenario_id": "F01"}]}
    report = auditor.audit(doc)
    assert report["status"] == "FAIL"
    assert any("duplicate" in e for e in report["errors"])
    assert any("verdict counts" in e for e in report["errors"])
    assert any("does not match" in e for e in report["errors"])


def test_audit_warns_when_only_simulated_runs_exist_and_never_claims_generalisation():
    doc = {"summary": {"scope": {"evaluated": 1, "execution_mode": {"simulated": 1, "physical": 0}},
                       "verdicts": {"PASS": 1, "PARTIAL": 0, "FAIL": 0}},
           "items": [{"scenario_id": "F01"}]}
    report = auditor.audit(doc)
    assert report["status"] == "WARN"
    assert any("No physical" in w for w in report["warnings"])
    assert any("development-set" in w for w in report["warnings"])


def test_audit_warns_to_separate_mixed_execution_modes():
    doc = {"scope": {"execution_mode": {"simulated": 8, "physical": 2}}, "items": []}
    report = auditor.audit(doc)
    assert any("Mixed simulated and physical" in w for w in report["warnings"])
