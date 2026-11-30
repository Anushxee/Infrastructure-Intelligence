# ML healthy-baseline, Fault Lab and live topology integration

## Healthy baseline workflow

Isolation Forest training now uses only telemetry inside an explicitly approved healthy window. Merely having telemetry does not make it healthy.

1. Inspect the service/metric dimensions and select a period independently known to be healthy.
2. As an administrator, approve the window through `POST /api/ml/baselines`.
3. Supply `service_id`, `metric`, `unit`, canonical `labels`, `source`, timezone-aware `healthy_from` and `healthy_until`, a rationale, and provenance describing how the period was verified.
4. Approval is rejected unless at least 12 non-simulation observations match the exact dimensions and time window.
5. `GET /api/ml/baselines` lists the auditable approvals. `POST /api/ml/baselines/{baseline_id}/revoke` revokes one approval.
6. Training applies the same approved-window predicate in the production SQL query and rechecks the canonical five-dimensional identity in Python. Unapproved observations are excluded.

The endpoint is restricted to the `admin` role by `ml:baseline`. The administrator is responsible for the factual claim that the period was healthy; the system records actor, rationale, timestamps and provenance but cannot independently know business health without ground truth.

## Fault Lab lifecycle

Real fault experiment records are stored in `fault_injection_runs`, not process memory. A transaction-scoped PostgreSQL advisory lock plus a partial unique index enforce the one-active-experiment invariant across API workers. Traffic counters and controller activation details are durable.

On API startup, active runs are reconciled with the allowlisted service fault controller. A still-active, unexpired run has its bounded read-only traffic worker resumed. Expired or unreachable runs are closed with an explicit recovery-unverified state rather than silently marked recovered.

After stop/expiry, recovery verification first confirms the controller reports inactive and then performs five independent read-only probes. Latency mode additionally requires median probe latency below 1000ms; HTTP 5xx and connection-error modes require five consecutive successful requests; CPU stress requires five successful requests after controller deactivation. These checks are evidence of service-level recovery, not proof of every internal resource returning to baseline. Physical target execution and database concurrency still require validation in the actual Docker/PostgreSQL environment.

## Live topology-to-RCA

The API reads only real `topology_*.json` snapshots from `II_DISCOVERY_OUTPUT_DIR` (default local path: `agents/discovery-agent/agent/output`). It normalizes the newest snapshot using the shared topology normalizer, builds a `TopologyGraph`, and supplies that observed graph to the live correlator. Freshness is bounded by `II_TOPOLOGY_MAX_AGE_S` (default 300 seconds). A malformed newest snapshot is not silently replaced by a sample fixture. When no valid fresh snapshot exists, RCA explicitly retains `topology_available=false` and lowers confidence through the existing evidence rules.

The root Compose file mounts the discovery-agent output directory read-only into the API at `/app/discovery-output`. The optional `discovery-agent` Compose service (profile `discovery`) runs the actual agent with host PID visibility and writes into that shared output directory; start it with `docker compose --profile discovery up -d discovery-agent`. The Nimbus Store frontend uses the same corrected repository path. If the profile is not enabled, live RCA correctly remains in topology-unavailable mode rather than using fixture data.

## Remaining verification

The new migrations `0011_ml_healthy_baselines.sql` and `0012_fault_lab_durable_runs.sql` must be applied before using the new workflows. This execution environment cannot run PostgreSQL or Docker, so migration execution, real multi-worker locking, restart recovery, and physical fault behavior remain unverified here. The absence of an independently labelled ML ground-truth dataset also means supervised precision/recall/F1 remain unavailable.
