#!/usr/bin/env python3
"""Repeatable evaluation runner: runs the scenarios through the REAL HTTP API on a throw-away database, then reads the evaluation records BACK THROUGH THE API
(GET /api/evaluations, /api/evaluations/summary) and writes them to --out. Nothing is computed here: the platform's stored evaluation rows are the record.
  --override FILE   JSON {"rca": {...}, "impact": {...}} deep-merged into a COPY of shared/constants (used by the tuning study; the repo is never modified)
  --ids ID,ID       comma-separated scenario ids; subset (default: all 50)
Usage: PYTHONPATH=shared/python:services/intelligence-engine:services/incident-platform:tests python3 scripts/test/run_evaluation.py --out build/eval.json"""
import argparse, json, os, shutil, sys, tempfile, time
from pathlib import Path
ROOT = Path(__file__).resolve().parents[2]
ap = argparse.ArgumentParser()
ap.add_argument("--out", required=True); ap.add_argument("--override"); ap.add_argument("--ids")
a = ap.parse_args()
tmp = None
if a.override:
    tmp = Path(tempfile.mkdtemp()) / "shared"
    shutil.copytree(ROOT / "shared", tmp)
    for name, patch in json.loads(Path(a.override).read_text()).items():
        f = tmp / "constants" / f"{name}.json"; d = json.loads(f.read_text())
        for k, v in patch.items():
            d[k] = {**d[k], **v} if isinstance(v, dict) else v
        f.write_text(json.dumps(d, indent=1))
    os.environ["II_SHARED_DIR"] = str(tmp)
for p in ("shared/python", "services/intelligence-engine", "services/incident-platform", "tests"):
    sys.path.insert(0, str(ROOT / p))
from api_helpers import call, make_client              # noqa: E402
from conftest import temp_database                     # noqa: E402
from spec_names import SPEC_FLAT                       # noqa: E402
from sweep_driver import sweep                         # noqa: E402

t = time.time()
ids = a.ids.split(",") if a.ids else sorted(SPEC_FLAT)
with temp_database() as url, make_client(url) as c:
    sweep(c, call, ids)
    summ = call(c, "GET", "/api/evaluations/summary", "viewer").json()
    items = call(c, "GET", "/api/evaluations", "viewer").json()
out = {"override": json.loads(Path(a.override).read_text()) if a.override else None, "wall_seconds": round(time.time() - t), **summ, "items": items["items"]}
Path(a.out).parent.mkdir(parents=True, exist_ok=True)
Path(a.out).write_text(json.dumps(out, indent=1, sort_keys=True) + "\n")
s = out["summary"]
print(f"{s['verdicts']} rca={s['rca']['accuracy']['rate']} priority={s['priority']['accuracy']['rate']} wall={out['wall_seconds']}s -> {a.out}")
if tmp: shutil.rmtree(tmp.parent, ignore_errors=True)
