# Recovery verification (Stage 15, Gate F)

Flow: scenario run ACTIVE -> `POST /api/scenario-runs/{id}/recover` (admin) -> mitigation is applied to the simulated world, the verifier keeps observing telemetry,
and its observations become a RECOVERY_EVIDENCE event (`ii_scenarios/recovery_evidence.py`) ingested onto the incident.

Rules (enforced in `incident/service.py::satisfied_guards`, data-driven state machine):
- RECOVERY_VERIFY -> RESOLVED needs the LATEST RECOVERY_EVIDENCE recorded after entering RECOVERY_VERIFY with `verified=true` and every check `passed`.
- RESOLVED -> REOPENED needs RECOVERY_EVIDENCE after resolution with `verified=false` and a failed check, plus a reason.
- A mitigation action's exit status / ACTION_EXECUTED is never evidence.
- F50 (partial recovery) ends NOT verified: the incident stays in RECOVERY_VERIFY and cannot be resolved by any role.

Checks emitted (all observed from telemetry): `telemetry` (series back to baseline), `dependency` (edge series per peer), `stability_window`, `regression`.
Not emitted (not observable in simulation): process, topology, synthetic, business_invariant.

Read model: `GET /api/incidents/{id}/recovery`. Tests: `make gate-f`.
