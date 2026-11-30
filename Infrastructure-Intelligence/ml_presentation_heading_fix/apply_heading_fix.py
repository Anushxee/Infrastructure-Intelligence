#!/usr/bin/env python3
from pathlib import Path
from datetime import datetime, timezone
import shutil, sys

root = Path(sys.argv[1]).expanduser().resolve() if len(sys.argv) > 1 else Path.cwd().resolve()
target = root / "frontend/incident-room/js/views/ml.js"
replacement = Path(__file__).resolve().parent / "frontend/incident-room/js/views/ml.js"

if not target.is_file():
    raise SystemExit(f"Frontend source not found: {target}")
if not replacement.is_file():
    raise SystemExit(f"Corrected frontend file not found: {replacement}")

current = target.read_text(encoding="utf-8")
if 'const contentCard=(title,...content)=>card(title,null,h("div",{},...content));' in current:
    print("Heading/card rendering fix is already applied.")
    raise SystemExit(0)

stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
backup = target.with_name(target.name + f".backup-heading-fix-{stamp}")
shutil.copy2(target, backup)
shutil.copy2(replacement, target)
print(f"Backup: {backup}")
print("Applied heading/card rendering fix.")
print("This changes frontend rendering only; it does not alter model artifacts, backend logic, or database data.")
