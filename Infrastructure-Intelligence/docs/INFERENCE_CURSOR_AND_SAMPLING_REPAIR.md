# Composite inference cursor and fair sampling repair

## Changes

- Inference uses the lexicographic composite cursor `(observed_at, metric_id)` for each series. Timestamp equality is resolved by metric ID, so partial batches sharing one timestamp can advance.
- Training stores a per-series maximum training cursor in the model artifact. Observations at or before that tuple are treated as training history and are not emitted as fresh predictions.
- The prediction ledger is the idempotency authority. Inference sampling excludes observations already recorded for the active model version, so a bounded batch does not repeatedly return the same processed rows.
- A late-arriving observation newer than the training boundary can still be processed even when it is older than the current maximum watermark, because eligibility checks the durable prediction ledger rather than relying solely on `timestamp > watermark`.
- Watermark updates compare both timestamp and metric ID and advance only to a greater composite tuple.
- The bounded sampling query rotates the starting dimensional series every five-minute epoch. This prevents a fixed deterministic prefix from permanently starving series beyond the global limit. Within each series, rows are ordered by descending observation time and metric ID.

## Regression coverage

`tests/integration/test_isolation_forest_quality.py` adds tests for:
- Same-timestamp records split across cursor batches.
- Deterministic metric-ID tie-breaking.
- Training-boundary equality.
- Out-of-order post-boundary arrivals.
- More series than the global limit across repeated sampling windows.
- High-volume and low-volume series representation.
- New and disappearing series.
- Stable ordering within a sampling window.

## Validation

- Focused Isolation Forest suite: 20 passed.
- Full previously reported non-overlapping groups rerun: 494 passed total (42 + 60 + 210 + 182).
- Python compileall: passed.
- Incident Room JavaScript syntax checks: passed.
- PostgreSQL execution of the inference query and watermark transaction: BLOCKED because psycopg/PostgreSQL are unavailable in this environment.

## Remaining limitations

This repair does not complete durable healthy-baseline eligibility, full Fault Lab database lifecycle/concurrency/restart handling, mode-specific independent physical recovery verification, live discovered-topology integration into RCA, independent labelled ML evaluation, or full 34-stage behavioral verification. These remain explicitly outstanding rather than being marked complete.


## Independent follow-up repair (2026-11-20)

The production sampling SQL was subsequently corrected: the malformed duplicate `SELECT` in the `rotated` CTE was removed, and global ordering now ranks per-series observation position before the rotated dimensional-series position. This provides actual SQL-level round-robin allocation rather than grouping all selected rows from one series together. The SQL is centralized in `_observation_sampling_query()` and shared by training and inference. Structural regression tests cover the CTE shape and ordering; execution against PostgreSQL remains unverified in the offline environment.

The prediction ledger is explicitly the idempotency authority. Watermarks are monotonic high-water marks and do not suppress late arrivals. Late-arrival candidates and processed late arrivals are reported separately.

## Superseded by final closure pass

This document records the earlier cursor/sampling iteration only. Its listed remaining gaps are superseded by `docs/SELF_REPAIR_REPORT.md`: durable approved healthy-baseline windows, durable Fault Lab runs, startup reconciliation, mode-specific service recovery probes and live discovered-topology loading have since been implemented. Current tests and blockers are recorded in `docs/TEST_EXECUTION_REPORT.md`; the current selected total is 514, not the historical 494. PostgreSQL/Docker/browser end-to-end verification remains outstanding.
