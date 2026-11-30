#!/usr/bin/env python3
"""Safely apply the ML validation-status and presentation fix to the project root."""
from pathlib import Path
from datetime import datetime, timezone
import re, shutil, sys

root = Path(sys.argv[1]).expanduser().resolve() if len(sys.argv) > 1 else Path.cwd().resolve()
backend = root / "services/incident-platform/ii_platform/detection/isolation_forest.py"
frontend = root / "frontend/incident-room/js/views/ml.js"
replacement_frontend = Path(__file__).resolve().parent / "frontend/incident-room/js/views/ml.js"
if not backend.is_file():
    raise SystemExit(f"Backend source not found: {backend}\nRun this script from the project root or pass the project root path.")
if not frontend.is_file():
    raise SystemExit(f"Frontend source not found: {frontend}")
if not replacement_frontend.is_file():
    raise SystemExit(f"Patch frontend file missing: {replacement_frontend}")

src = backend.read_text(encoding="utf-8")
pattern = re.compile(
    r'"validation_status"\s*:\s*\(\s*'
    r'"warning"\s+if\s+any\(v\.get\("status"\)\s*==\s*"diagnostic_only"\s*for\s+v\s+in\s+evaluations\.values\(\)\)\s*'
    r'else\s+"not_evaluated"\s*\)',
    re.S,
)
new_status = '"validation_status": (\n            "diagnostic_only" if any(v.get("status") == "diagnostic_only" for v in evaluations.values())\n            else "not_evaluated"\n        )'
updated, count = pattern.subn(new_status, src, count=1)
if count != 1:
    if '"validation_status": "diagnostic_only"' in src or '"diagnostic_only" if any(v.get("status")' in src:
        print("Backend validation status already uses diagnostic_only; no backend status change needed.")
        updated = src
    else:
        raise SystemExit("Expected validation_status warning block was not found. No files changed; inspect the current source before patching.")

# Replace the stale rationale only if it is present. This is descriptive metadata, not a model parameter.
updated = updated.replace(
    '"rationale": "Per-dimensional-series models isolate service, metric, unit, labels and source; auto contamination avoids asserting a known anomaly prevalence."',
    '"rationale": "Per-dimensional-series models isolate service, metric, unit, labels and source; contamination=0.01 sets the Isolation Forest training decision threshold and is not a measured anomaly prevalence."'
)

stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
for target in (backend, frontend):
    backup = target.with_name(target.name + f".backup-ml-presentation-{stamp}")
    shutil.copy2(target, backup)
    print(f"Backup: {backup}")
backend.write_text(updated, encoding="utf-8")
shutil.copy2(replacement_frontend, frontend)

# Syntax-check the Python backend before declaring completion.
import py_compile
py_compile.compile(str(backend), doraise=True)
print("\nApplied ML presentation fix.")
print("- Backend reports diagnostic_only instead of a false warning when only unsupervised diagnostics exist.")
print("- Dashboard displays that state neutrally and keeps real drift / data-quality warnings visible.")
print("- Dashboard shows seed agreement and holdout flagged-rate diagnostics, clearly not labelled accuracy.")
print("- Existing independent accuracy/precision/recall/F1 tiles remain available only when verified labels produce them.")
print("- Existing model artifacts and database volumes were not changed; retraining is not required for this UI fix.")
