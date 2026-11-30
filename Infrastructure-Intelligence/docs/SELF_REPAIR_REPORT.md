# Independent self-repair report — final closure pass

## Source

Repairs were applied directly to the supplied self-repaired release `Infrastructure-Intelligence-Self-Repaired-Release.zip` (source SHA-256: `a6efd459b5fb88e258743435df961bf4a088bff67b0516d4af457dde2bc7bb90`). Existing 34-stage structure and application surfaces were retained.

## Implemented in this pass

### 1. Explicit healthy-baseline eligibility

- Added migration `0011_ml_healthy_baselines.sql` with approved/revoked windows, exact five-dimensional series identity, rationale, actor, timestamps and provenance.
- Added admin-only APIs to list, approve and revoke healthy windows.
- Approval requires at least 12 matching non-simulation telemetry observations.
- Isolation Forest training now restricts its production sampling query to approved baseline windows and independently rechecks the exact series identity and time bounds.
- Training with no approved baseline returns `insufficient_data`; it no longer treats all observed telemetry as healthy by default.

### 2. Durable Fault Lab lifecycle

- Added migration `0012_fault_lab_durable_runs.sql`.
- Replaced process-local `app.state.fault_runs` and its lock with durable `fault_injection_runs` records.
- Added transaction-scoped global PostgreSQL advisory locking and a partial unique index for the single-active-run invariant.
- Persisted controller response, experiment details, traffic counters and recovery evidence.
- Added startup reconciliation to resume unexpired active traffic workers or close expired/unreachable runs explicitly.
- Added independent post-deactivation probes. Recovery remains `RECOVERY_UNVERIFIED` if the controller cannot be checked or the mode-specific criteria fail.

### 3. Live discovered topology-to-RCA

- Live RCA now loads the newest real `topology_*.json` snapshot from `II_DISCOVERY_OUTPUT_DIR`, normalizes it with the shared topology normalizer and builds an observed `TopologyGraph`.
- The graph is passed into `Correlator`, so observed direct/transitive/common dependencies can affect correlation.
- Freshness is bounded by `II_TOPOLOGY_MAX_AGE_S`; missing, malformed or stale snapshots are not replaced by catalog or sample topology.
- Active discovered edges are added to the live RCA evidence graph.
- Root Compose mounts the discovery-agent output directory read-only into the API and now includes an optional `discovery` profile service that runs the actual agent with host PID visibility and writes into the shared output directory; the Nimbus frontend mount path was corrected to the repository's actual `agents/discovery-agent` directory.

## Verification performed

| Test group | Result |
|---|---:|
| ML, live detection, OTEL | 44 passed |
| Contract | 60 passed |
| Scenarios | 210 passed |
| Additional integration | 182 passed |
| Live RCA + final closure regressions | 18 passed |
| **Total executed in these non-overlapping groups** | **514 passed** |
| Python compileall | PASS |
| Incident Room JavaScript syntax | PASS |

The 514 tests are selected test groups, not a full-suite pass. Full collection discovers 745 tests but 31 modules fail import because `psycopg` is unavailable in this offline environment.

## Remaining blockers and limitations

- PostgreSQL migrations 0011/0012, the baseline API, production sampling SQL, durable Fault Lab transactions, advisory locks and restart reconciliation have not been executed against a live PostgreSQL server here.
- Docker deployment, real physical fault injection and target recovery probes have not been run because Docker is unavailable.
- Live topology-to-RCA code is connected to the real discovery snapshot path, but the shared-volume behavior and end-to-end dependency evidence must be exercised in the local Compose deployment.
- Recovery probes verify service-level behavior after controller deactivation; they do not independently prove all internal CPU/network/kernel resource counters have returned to baseline.
- No independently verified ground-truth ML labels are supplied, so supervised precision/recall/F1 cannot be reported.
- Full 34-stage behavioral verification and browser-based end-to-end testing remain incomplete.

This release materially implements the previous gaps but is not certified as fully deployed or professor-grade validated until the PostgreSQL/Docker/browser checks are run in the target environment.
