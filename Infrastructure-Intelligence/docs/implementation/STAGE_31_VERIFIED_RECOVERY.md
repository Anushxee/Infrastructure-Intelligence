# Stage 31 — Live recovery verification

## Purpose

Stage 31 adds a read-only verifier for the real Nimbus Store and TaskFlow application services. It records a `RECOVERY_EVIDENCE` event only after checking the live health endpoint and the corresponding persisted `http_5xx_rate` observations across a bounded stability window.

## Command

After an authorized responder has moved an incident to `RECOVERY_VERIFY`:

```bash
make verify-recovery INCIDENT_ID=<incident-uuid>
```

The verifier uses `II_RECOVERY_TOKEN` (an admin token with both `incident:read` and `event:ingest`) or separate `II_RECOVERY_READ_TOKEN` and `II_RECOVERY_INGEST_TOKEN` values. The default window is three distinct telemetry samples, 15 seconds apart, with a maximum 5xx ratio of 0.05. These can be adjusted with `--samples`, `--interval`, and `--max-5xx-rate` when invoking the script directly.

## What is checked

For every `affected_services` entry on the incident:

1. The service's `/health` endpoint returns a 2xx response.
2. Its live `/metrics` endpoint exposes `ii_app_error_rate_ratio` at or below the configured threshold.
3. A new, distinct persisted `http_5xx_rate` observation is available from the Incident Platform and is at or below the threshold.
4. The stability-window check confirms the configured number of distinct persisted samples for every affected service.

The verifier supports the six instrumented application services only. An unknown affected service causes a hard refusal; it is not silently omitted.

## Safety and state-machine boundary

- This verifier performs read-only GET requests to application services and the platform.
- It does not restart containers, execute actions, deactivate faults, or mutate application data.
- It must only run after the incident enters `RECOVERY_VERIFY`.
- It appends a contract-validated `RECOVERY_EVIDENCE` event with `scenario_run_id: null`.
- A failed check is recorded as `verified: false`; it does not create a successful recovery path.
- It never changes incident status. A responder must separately perform the state-machine transition to `RESOLVED`, which remains guarded by the latest recovery evidence.
- A command exit code, action status, or a single health response is not considered sufficient recovery evidence.

## Validation scope

The automated tests use a fake HTTP transport to cover successful recovery, elevated persisted error rate, failed local metrics, wrong incident state, and unknown services. They do not prove live Docker or PostgreSQL behavior. Full-stack validation remains part of the final integrated verification.
