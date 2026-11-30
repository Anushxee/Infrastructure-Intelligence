# Evaluation (Stage 20)

Every scenario run that finishes leaves ONE durable row in `evaluations` (judge verdict + metrics, written at recovery) and, since Stage 20, the **probe** fields measured from
the run's durable event log (`ii_platform/evaluation/probe.py`). `GET /api/evaluations` returns the latest row per scenario; `GET /api/evaluations/summary` aggregates them
(`ii_platform/evaluation/aggregate.py`). The UI's **Evaluation** view renders those two endpoints and nothing else. Nothing is estimated: an unmeasured metric is `null` / "n/a"
and every rate states its numerator and denominator. Ground truth is used by the judge only to *score* a run after the fact, never as an input to detection, RCA or impact,
and the evaluation code never reads it (a test pins that).

## Run it
```
make eval            # all 50 scenarios through the real HTTP API on a throw-away database -> build/eval.json
python3 scripts/test/run_evaluation.py --ids F01,F21 --out build/e.json          # subset
python3 scripts/test/run_evaluation.py --override my.json --out build/e.json     # try other weights/thresholds on a COPY of shared/constants (repo untouched)
```
The runner starts runs with the admin token, recovers them, then reads the results back through the API. `--override` takes `{"rca": {...}, "impact": {...}}`, deep-merged per top-level key.

## What is measured, and how
| Metric | Source | Caveat |
|---|---|---|
| verdict PASS/PARTIAL/FAIL, not executed | judge on the run | PARTIAL = detected + incident but a documented expectation missed (see failed checks per scenario) |
| detection latency | fault start -> first anomaly, simulated clock | not wall-clock |
| correlation / RCA latency | first ANOMALY_DETECTED -> CORRELATION_RESULT / RCA_RESULT event times | correlation is computed at the same simulated instant, so it is 0 s: **not informative** in simulation |
| RCA accuracy | primary suspect vs scenario's true cause; ABSTAINED counted separately; precision-when-asserting; true cause in top 3 | scored after the fact |
| priority accuracy + confusion matrix | assigned vs scenario's expected priority | expectations are the scenario author's, not an external truth |
| recovery verification | verified-as-expected (a correctly *not* verified partial recovery counts as success) and raw verified rate | |
| alert compression | raw anomalies / grouped | |
| false positives | anomalies before the fault started | only the injected window is observed |
| false negatives | runs with no detection; affected-service recall / precision | |
| durable stream reliability | gapless sequence, no duplicate event ids, catch-up (split read) == full read | properties of the log WebSocket clients catch up from |
| WebSocket push delivery | **not measured here** (`null`) | covered by the Stage 11/12 browser tests |

All 50 runs are **simulated / telemetry-driven** (the scenario's signal model feeds the real detector, correlator, RCA and impact engines); none is physically injected.

## Measured results (rca-v2, impact-v1, 50 scenarios, one run each, seed default)
| | |
|---|---|
| Verdicts | 38 PASS, 12 PARTIAL, 0 FAIL, 0 not executed |
| RCA | 37/50 correct (74%), 5 wrong (10%), 8 abstained (16%); precision when asserting 37/42 (88.1%); true cause in top 3: 49/50 |
| Priority | 23/50 (46%); every miss is an over-call: 22 MEDIUM-expected -> HIGH, 5 LOW-expected -> MEDIUM |
| Recovery verification | as expected 50/50; raw verified 47/50 (F50-style partials correctly not verified) |
| Detection latency (simulated s) | mean 27.3, median 30, p95 45, max 60 |
| Alert compression | 258 raw -> 50 grouped (mean x5.16, max x19) |
| False positives | 1 pre-fault anomaly in 1/50 runs; no run without detection; affected recall 0.99 / precision 0.98 |
| Durable stream | 50/50 gapless, duplicate-free and catch-up consistent |

## Tuning study (`tuning_study.json`) - read the limits
Baseline (rca-v1 = spec starting weights, impact-v1): 36/14/0, RCA 35/50, priority 23/50. Eight one-shot variants were run on the same 50 scenarios:

* RCA weights: three of four variants changed nothing; `temporal .20 / centrality .25 / coverage .25 / change .15 / metric .15` gave **37/50** (+2 correct: F04, F23; two wrong calls became abstentions: F27, F40; no scenario got worse). It is adopted as **rca-v2**.
* Priority thresholds (HIGH>=7..9, MEDIUM>=3..4) lift priority accuracy only to 24-28/50 and cost one genuine HIGH (one HIGH-expected scenario becomes MEDIUM at HIGH>=9). **Not adopted**: under-calling severity is the worse error, and +10 points does not repair the real problem, which is structural - the points model gives HIGH to nearly every incident that touches a customer-facing path. A better fix needs new factors, not new thresholds, and is left as a finding.
* **This is in-sample.** The same 50 scenarios chose and score the weights; with 50 cases a +2 gain is within what overfitting would produce. The number to quote is "37/50 on the development set", not a generalisation claim. A held-out set (new scenarios or seeds) is the missing validation.
* Confidence values remain heuristics, not calibrated probabilities.
