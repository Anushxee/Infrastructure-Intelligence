# Stage 30 — Live correlation and evidence-backed RCA

## Current implementation

The API runs a bounded background worker that selects open incidents with observed `ANOMALY_DETECTED` events but no `RCA_RESULT`. It builds deterministic correlation groups, emits `CORRELATION_RESULT`, reconstructs canonical metric/anomaly evidence, invokes the deterministic RCA engine, and emits evidence/RCA events in contract order.

The worker now also loads the newest real discovery-agent `topology_*.json` snapshot from `II_DISCOVERY_OUTPUT_DIR`, normalizes it through the shared topology normalizer, builds a `TopologyGraph`, and passes that graph to `Correlator`. Active observed topology edges are added to the RCA evidence graph. The design-time service catalog and sample fixtures are never used as substitutes for observed topology.

Freshness is bounded by `II_TOPOLOGY_MAX_AGE_S` (default 300 seconds). If the directory is unavailable, no snapshot exists, the newest snapshot is malformed, or the snapshot is stale, the worker records topology unavailability/staleness and the RCA engine retains its conservative confidence behavior.

## Runtime wiring

The root Compose file mounts `agents/discovery-agent/agent/output` read-only into the API container at `/app/discovery-output`. An optional Compose profile runs the discovery agent and writes snapshots into that same host directory:

```bash
docker compose --profile discovery up -d discovery-agent
```

The agent requires host PID visibility for procfs discovery. Docker metadata enrichment is optional and the agent code uses the Docker socket for read-only discovery requests. Do not expose the Docker socket or enable this profile on untrusted hosts.

## Reliability

- A PostgreSQL session advisory lock serializes the RCA worker across API replicas.
- Deterministic event IDs make retries after partial failures idempotent.
- Closed incidents are excluded.
- One incident failure does not stop processing other incidents.
- Only observed anomaly provenance is accepted as a live diagnostic signal.
- Missing/stale topology is represented explicitly; no catalog or fixture fallback is permitted.

## Validation

`tests/integration/test_live_rca.py` and `tests/integration/test_final_closure_features.py` cover the conservative no-topology case, loading a fresh observed topology snapshot, dependency-aware correlation, staleness and evidence wiring. In this authoring environment, the shared-volume behavior, PostgreSQL worker and live Docker discovery process could not be executed because Docker and the PostgreSQL driver are unavailable. These tests do not replace local deployment verification.
