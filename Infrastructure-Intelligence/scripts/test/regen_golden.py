#!/usr/bin/env python3
"""Regenerate golden artifacts from the real pipeline. Review the diff before committing - golden files are frozen contracts."""
import json, sys
from pathlib import Path
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services" / "intelligence-engine"))
from ii_intel.anomaly.golden import build_golden_event

out = ROOT / "shared" / "contracts" / "examples" / "golden" / "anomaly_detected.golden.json"
out.write_text(json.dumps(build_golden_event(), indent=2) + "\n", encoding="utf-8")
print("wrote", out)
