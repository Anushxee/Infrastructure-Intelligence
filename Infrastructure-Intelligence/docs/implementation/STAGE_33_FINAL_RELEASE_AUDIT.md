# Stage 33 — Final release audit and deployment handoff

## Purpose

Stage 33 consolidates the deployment and integration contracts added in Stages 26–32.
It also fixes a deployment wiring omission: the root API Compose service now receives
both live-worker enable flags and polling intervals (`II_LIVE_DETECTION_*` and
`II_LIVE_RCA_*`). The `.env.example` and setup/completion documentation describe
migration `0009_live_detection_state.sql`.

## One-command non-destructive audit

From the repository root, with the project virtual environment active:

```bash
make release-audit
```

The audit:

- Parses the root, Nimbus Store, and TaskFlow Compose YAML.
- Checks that the shared `ii-platform` network is owned by the root project and
  consumed as an external network by both application projects.
- Checks that all six stable service IDs are present in both the telemetry bridge
  and the real fault-campaign target list.
- Checks the `0001`–`0009` migration chain and the required worker, recovery,
  evaluation, setup, and demo files.
- Runs the Stage 26–33 no-database regression gates.
- Writes `build/final-release-audit.json`.

The audit is read-only with respect to Docker and PostgreSQL. It does not start or
stop containers, run migrations, inject faults, or change application data.

## What a PASS means

A PASS means the checked repository contracts and listed no-database tests passed.
It is **not** a live deployment certificate. The JSON report separately records
whether the Docker CLI and `psycopg` driver are available, and explicitly marks
live Docker, PostgreSQL-backed migration/worker tests, and browser end-to-end tests
as `NOT_RUN_BY_THIS_AUDIT`.

## Final machine verification still required

On the user's WSL2 machine, after Docker Desktop is running and the full setup is
complete, the remaining verification should be performed against the actual stack:

1. Run `scripts/setup/bootstrap.sh --no-db`, then `source .venv/bin/activate`. This prepares Python dependencies and `.env` without requiring a separate host PostgreSQL instance; the Compose platform supplies PostgreSQL.
2. Run `make release-audit`, then `make stack-up`; after the services start, run `make stack-status` and `make live-stack-check`.
3. Confirm persisted telemetry for all six service IDs.
4. Before fault injection, explicitly enable the lab-only faults in `.env`:
   set `II_HTTP_FAULTS_ENABLED=1` and set `II_HTTP_FAULT_TOKEN` to a fresh
   `python3 -c 'import secrets; print(secrets.token_urlsafe(32))'` value. Then
   rerun `make stack-up` so the application containers receive the setting.
5. Run `make fault-campaign` and inspect that each service reports real 503s,
   local metrics rise, and matching observations persist in PostgreSQL.
6. Confirm live detection creates an incident, the live RCA worker attaches
   evidence and hypotheses, and the Incident Room displays the same incident.
7. Run the authorized recovery workflow and `make verify-recovery INCIDENT_ID=...`.
8. Run the database-backed test gates and browser tests.

Fault injection is disabled by default and should only be enabled in this isolated local lab. Do not leave it enabled on a shared or internet-exposed host. Do not report physical fault-to-incident-to-recovery success until these checks
have actually run on the live stack.

## Validation performed for this stage

- `make test-stage33`: **8 passed** (four release-audit tests and four live-stack-check tests).
- `make release-audit`: **PASS**; all 13 static repository/deployment checks passed,
  the Git working tree was clean, and all eight Stage 26–33 no-database test gates
  passed.
- Gate counts: Stage 26 **9 passed**; Stage 27 **71 passed, 2 deselected**; Stage 28
  **16 passed**; Stage 29 **11 passed**; Stage 30 **69 passed**; Stage 31 **7 passed**;
  Stage 32 **5 passed**; Stage 33 **8 passed**. These are gate executions and some underlying tests are
  intentionally repeated across gates; do not sum them as unique test cases.
- Python source compilation: **211 files compiled, 0 failures**.
- `git diff --check`: passed.
- Environment limitation: Docker CLI and `psycopg` were unavailable. Live Docker,
  PostgreSQL-backed and browser acceptance gates were therefore not executed.
