# Shared contracts (schema_version 1)

Source of truth: `shared/contracts/**/*.schema.json` (JSON Schema 2020-12) + `shared/schemas/common.schema.json`.
Golden valid/invalid examples: `shared/contracts/examples/`. Validate in code with `ii_intel.contracts.validate()` /
`validate_event()`. A renamed or extra field is a contract violation (`additionalProperties: false`).
Breaking change => bump `schema_version`, document migration, update every consumer, run `make test-contract`.

| Contract | File | Notes |
|---|---|---|
| EventEnvelope | events/event_envelope | 11 event types |
| ANOMALY_DETECTED / CORRELATION_RESULT / RCA_RESULT / IMPACT_RESULT / RECOVERY_EVIDENCE | events/*.schema.json | payload schemas |
| Service, TopologyEdge, TopologySnapshot, TopologyGraph | topology/ | `edge_id = <source>-><target>:<port>`, source depends on target |
| Metric | telemetry/metric | `source` includes `simulation` so simulated != observed |
| Evidence | evidence/evidence | `provenance`: observed / simulated / predicted |
| Incident, IncidentStatus | incidents/ | 9 statuses incl. FALSE_POSITIVE, REOPENED |
| Scenario, ScenarioRun | scenarios/ | |

## Extensions beyond the shared-schema document (all additive, documented here)
* RCA_RESULT: `confidence_state` (CONFIDENT/PLAUSIBLE/UNCERTAIN), `missing_evidence`, per-hypothesis `evidence_refs`;
  `primary_suspect` may be null; a non-null suspect requires >=1 evidence item.
* IMPACT_RESULT: `priority_rationale` (required, >=1), `observed_impact` vs `predicted_impact` kept separate.
* ANOMALY_DETECTED: `reason`, `evidence_refs`, `provenance`.
* Snapshot: `snapshot_id`, `captured_at`, `warnings`, node `service_id`.

## Identity
`service_id` = stable container NAME (never `container:<id>`; the schema pattern rejects runtime ids).
Graph edge lifecycle: ACTIVE / UNOBSERVED / BROKEN / EXPIRED (see `ii_intel/topology/graph.py`).
