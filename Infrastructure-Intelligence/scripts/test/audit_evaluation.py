#!/usr/bin/env python3
"""Audit a persisted evaluation JSON for denominator integrity and claim limits."""
from __future__ import annotations
import argparse
import json
from pathlib import Path


def audit(document: dict) -> dict:
    errors: list[str] = []
    warnings: list[str] = []
    summary = document.get("summary", document)
    scope = summary.get("scope", {})
    items = document.get("items", [])
    ids = [item.get("scenario_id") for item in items]
    if len(ids) != len(set(ids)):
        errors.append("items contain duplicate scenario_id values")
    evaluated = scope.get("evaluated")
    if evaluated is not None and evaluated != len(items):
        errors.append(f"scope.evaluated={evaluated} but items contains {len(items)} rows")
    verdicts = summary.get("verdicts", {})
    if evaluated is not None:
        total = sum(int(verdicts.get(k, 0)) for k in ("PASS", "PARTIAL", "FAIL"))
        if total != evaluated:
            errors.append(f"verdict counts sum to {total}, expected evaluated={evaluated}")
    for path, obj in (("rca.accuracy", summary.get("rca", {}).get("accuracy", {})),
                      ("priority.accuracy", summary.get("priority", {}).get("accuracy", {})),
                      ("recovery_verification.as_expected", summary.get("recovery_verification", {}).get("as_expected", {}))):
        num, den, rate = obj.get("numerator"), obj.get("denominator"), obj.get("rate")
        if num is None or den is None:
            continue
        if num < 0 or den < 0 or num > den:
            errors.append(f"{path} has invalid numerator/denominator {num}/{den}")
        expected = round(num / den, 4) if den else None
        if rate != expected:
            errors.append(f"{path} rate {rate!r} does not match {num}/{den} ({expected!r})")
    modes = scope.get("execution_mode", {})
    simulated, physical = int(modes.get("simulated", 0)), int(modes.get("physical", 0))
    if simulated + physical and physical == 0:
        warnings.append("No physical fault-injection runs are present; results are simulated/telemetry-driven, not a live deployment benchmark.")
    if simulated and physical:
        warnings.append("Mixed simulated and physical runs: report results separately by execution mode; do not pool their scores.")
    warnings.append("The existing 50-scenario RCA tuning used the same scenario set for selection and scoring. Its 37/50 result is development-set performance, not independent generalisation evidence.")
    warnings.append("A scenario split generated after outcomes were inspected is retrospective. Use a frozen configuration and genuinely new scenarios for a prospective holdout.")
    return {"status": "FAIL" if errors else ("WARN" if warnings else "PASS"),
            "errors": errors, "warnings": warnings,
            "scope": {"evaluated_items": len(items), "simulated_runs": simulated, "physical_runs": physical}}


def render(report: dict) -> str:
    lines = ["# Evaluation integrity audit", "", f"**Status:** {report['status']}", "",
             f"- Evaluation rows: {report['scope']['evaluated_items']}",
             f"- Simulated runs: {report['scope']['simulated_runs']}",
             f"- Physical runs: {report['scope']['physical_runs']}", ""]
    if report["errors"]:
        lines += ["## Errors", *[f"- {x}" for x in report["errors"]], ""]
    if report["warnings"]:
        lines += ["## Interpretation limits", *[f"- {x}" for x in report["warnings"]], ""]
    lines += ["## Reporting rule", "Do not describe simulated scenario-sweep metrics as physical fault-injection results or independent generalisation. State denominators, execution mode, configuration versions, and whether the evaluation set influenced tuning.", ""]
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("input")
    ap.add_argument("--out", default="build/evaluation-audit.md")
    args = ap.parse_args()
    doc = json.loads(Path(args.input).read_text(encoding="utf-8"))
    result = audit(doc)
    out = Path(args.out); out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render(result), encoding="utf-8")
    print(json.dumps(result, indent=2))
    return 1 if result["status"] == "FAIL" else 0

if __name__ == "__main__":
    raise SystemExit(main())
