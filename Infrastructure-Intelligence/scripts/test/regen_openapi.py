#!/usr/bin/env python3
"""Regenerate docs/contracts/openapi.json from the app. Review the diff: it IS the public API contract."""
import json, sys
from pathlib import Path
ROOT = Path(__file__).resolve().parents[2]
for p in ("shared/python", "services/incident-platform", "services/intelligence-engine"):
    sys.path.insert(0, str(ROOT / p))
from ii_platform.api.app import Settings, create_app
from ii_platform.api.auth import Principal
app = create_app(Settings(tokens={"x" * 16: Principal("a", "admin")}))
(ROOT / "docs/contracts/openapi.json").write_text(json.dumps(app.openapi(), indent=2, sort_keys=True) + "\n", encoding="utf-8")
print("wrote docs/contracts/openapi.json")
