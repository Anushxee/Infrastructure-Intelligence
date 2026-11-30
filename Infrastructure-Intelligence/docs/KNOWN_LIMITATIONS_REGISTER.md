# Known limitations register — final closure pass

## Implemented, pending infrastructure verification

1. Healthy-baseline eligibility is implemented through `ml_healthy_baselines`, admin-only approval/revocation APIs, provenance fields, and training-only approved-window filtering. PostgreSQL migration/API execution is not verified in this offline environment.
2. Fault Lab durable run records, transaction-scoped advisory locking, single-active-run uniqueness, traffic counters, startup reconciliation and independent service-level recovery probes are implemented. PostgreSQL concurrency/restart and physical target behavior remain unverified.
3. Live RCA now loads and normalizes the newest real discovery-agent topology snapshot and passes a fresh observed graph to the correlator. Shared-volume and full local end-to-end behavior remain unverified until Docker is run.

## Still unavailable or incomplete

4. No verified independent ground-truth dataset is supplied; supervised ML precision, recall, F1 and confusion-matrix claims are unavailable.
5. PostgreSQL migration execution, real sampling-query behavior, concurrent-worker behavior and durable restart tests are blocked because `psycopg` cannot be installed in the offline environment and no PostgreSQL service is available.
6. Docker CLI/daemon is unavailable; Compose deployment, real physical fault injection and target-level recovery checks were not run.
7. Recovery probes are mode-specific service-level checks. They do not measure every underlying host/kernel resource returning to baseline.
8. Full test collection discovered 741 tests, but 31 modules fail import because `psycopg` is missing. The full suite was not completed.
9. Full 34-stage behavioral verification and browser end-to-end validation remain incomplete.
10. The source archive has no `.git` metadata, so repository tracking checks cannot be fully reproduced from the ZIP alone.

## Acceptance status

- ML baseline policy: **IMPLEMENTED; PostgreSQL validation BLOCKED**.
- ML identity, leakage-safe evaluation, inference ledger and sampling: **SOURCE/SELECTED-TEST VERIFIED; PostgreSQL execution BLOCKED**.
- Fault Lab durability and concurrency: **IMPLEMENTED; PostgreSQL/physical validation BLOCKED**.
- Mode-specific service recovery probes: **IMPLEMENTED; physical validation BLOCKED**.
- Live topology-to-RCA: **IMPLEMENTED; shared-volume/end-to-end validation BLOCKED**.
- Independent labelled ML evaluation: **UNAVAILABLE**.
- Full 34-stage behavior: **INCOMPLETE**.
- Full test suite: **BLOCKED / NOT COMPLETED**.
- Docker and browser E2E: **NOT RUN / BLOCKED**.

No unavailable or unverified item is represented as passed.
