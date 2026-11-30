# Stage 32 — independent evaluation and reliability audit

## What this stage adds

- `scripts/test/create_evaluation_split.py` creates a deterministic, category-stratified train/holdout manifest.
- `scripts/test/audit_evaluation.py` validates the evaluation artifact's row counts, verdict denominators, selected rate calculations, duplicate scenario IDs, and execution-mode disclosure.
- `tests/integration/test_evaluation_audit.py` pins split reproducibility, disjointness, coverage, invalid-input rejection, denominator checks, and disclosure warnings.

## Commands

```bash
make test-stage32
make split-eval
make eval
make audit-eval
```

The split manifest is written to `build/evaluation-split.json`. The audit reads `build/eval.json` and writes `build/evaluation-audit.md`.

## Critical interpretation boundary

The existing 50-scenario tuning study used the same 50 scenarios to select and score RCA weights. Therefore the reported 37/50 (74%) is development-set performance, not independent generalisation. Generating a split now cannot erase that prior exposure. The split generator marks its output `PROSPECTIVE_ONLY` and warns that any scenarios whose outcomes have already been inspected are not a blind holdout.

To produce genuine held-out evidence, freeze the RCA, impact, and detector configuration first; add genuinely new scenarios or newly collected independent failure runs; then evaluate those IDs without using their outcomes to alter configuration. Do not pool physical and simulated execution modes into one headline score. The audit flags simulated-only and mixed-mode artifacts accordingly.

## Existing limitations retained

- The existing scenario sweep is simulated/telemetry-driven; it is not equivalent to physical fault injection.
- Correlation/RCA latency measured on the simulated clock is not a wall-clock operational latency benchmark.
- WebSocket push delivery is not measured by the durable-stream probe.
- RCA confidence is heuristic, not a calibrated probability.
- Priority accuracy remains a known weakness and must be reported with its confusion matrix and denominator.

This stage adds reporting safeguards; it does not manufacture a new independent benchmark result.
