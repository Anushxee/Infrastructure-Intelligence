#!/usr/bin/env python3
"""Run all 50 scenarios through the real API on a throw-away database, then write
   docs/scenarios/STATUS.md (measured status of every scenario) and, with --update-golden, tests/scenarios/golden_verdicts.json.
Usage: PYTHONPATH=shared/python:services/intelligence-engine:services/incident-platform:tests python3 scripts/test/scenario_sweep.py [--update-golden]"""
import json, sys, time
from pathlib import Path
ROOT = Path(__file__).resolve().parents[2]
for p in ("shared/python", "services/intelligence-engine", "services/incident-platform", "tests"):
    sys.path.insert(0, str(ROOT / p))
from api_helpers import call, make_client              # noqa: E402
from conftest import temp_database                     # noqa: E402
from spec_names import SPEC_FLAT                       # noqa: E402
from sweep_driver import digest, sweep                 # noqa: E402


def main():
    t = time.time()
    with temp_database() as url, make_client(url) as c:
        runs = sweep(c, call, sorted(SPEC_FLAT))
    rows = {sid: digest(r) for sid, r in runs.items()}
    if "--update-golden" in sys.argv:
        (ROOT / "tests/scenarios/golden_verdicts.json").write_text(json.dumps(rows, indent=1, sort_keys=True) + "\n")
    count = lambda k, v: sum(1 for r in rows.values() if r[k] == v)
    lat = [r["detection_latency_s"] for r in rows.values() if r["detection_latency_s"] is not None]
    md = ["# Scenario status (measured)", "",
          "Produced by `scripts/test/scenario_sweep.py`: every scenario was started, observed, recovered and judged **through the real HTTP API** on a throw-away database.",
          "**Every run is a controlled SIMULATION** (the scenario's signal model produces telemetry that goes through the real detector, correlator, RCA and impact engines). "
          "No fault was physically injected into Nimbus Store in this environment; `classification: nimbus-real` only means the faulted services are real Nimbus services.",
          "Times are *simulated* time. Verdicts are judged against each scenario's own `evaluation_rules`; priority is measured but not part of PASS/FAIL (Stage 20 tunes it).", "",
          f"**{len(rows)} scenarios** | PASS {count('verdict','PASS')} | PARTIAL {count('verdict','PARTIAL')} | FAIL {count('verdict','FAIL')} | "
          f"RCA correct {count('rca_outcome','CORRECT')}, wrong {count('rca_outcome','WRONG')}, abstained {count('rca_outcome','ABSTAINED')} | "
          f"recovery verified {count('verification_state','VERIFIED')} | priority matched {count('priority_match', True)}/{len(rows)} | mean detection latency {sum(lat)/len(lat):.0f}s | sweep took {time.time()-t:.0f}s", "",
          "| ID | Scenario | Class | Verdict | RCA | Verification | Priority = expected | Detect (s) | Compression |", "|---|---|---|---|---|---|---|---|---|"]
    for sid in sorted(rows):
        r, run = rows[sid], runs[sid]
        cls = json.loads(next((ROOT / "scenarios" / "registry.json").read_text() for _ in [0]))
        classification = next(x["classification"] for x in cls["scenarios"] if x["scenario_id"] == sid)
        md.append(f"| {sid} | {SPEC_FLAT[sid][0]} | {classification} | {r['verdict']} | {r['rca_outcome']} ({r['rca_state']}) | {r['verification_state']} | {'yes' if r['priority_match'] else 'no'} | {r['detection_latency_s']:g} | x{r['alert_compression']} |")
    (ROOT / "docs/scenarios").mkdir(parents=True, exist_ok=True)
    (ROOT / "docs/scenarios/STATUS.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    print("\n".join(md[:9]))


if __name__ == "__main__":
    main()
