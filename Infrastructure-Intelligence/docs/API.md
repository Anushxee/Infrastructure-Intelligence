# API guide

Machine-readable: [contracts/openapi.json](contracts/openapi.json) (regenerate with `make openapi`); interactive: `/docs` on a running API. This page is the human map. A test fails if an endpoint exists in the OpenAPI file but is missing from the tables below.

## Conventions

* **Auth:** `Authorization: Bearer <token>`. The token determines the actor and role; the actor is never taken from a request body. Missing/unknown token: `401 UNAUTHENTICATED`; role not allowed: `403 FORBIDDEN`.
* **Roles:** `viewer` (read) < `responder` (+ transitions, comments, tasks, request/execute actions) < `admin` (+ approve actions, start/recover scenario runs, read security events). `service` is a machine role that can ingest events (`POST /api/events`) and validated OTLP/JSON telemetry (`POST /v1/metrics`), but cannot read incidents. Enforced server-side on every route.
* **Writes** need `Idempotency-Key: <8-128 chars of A-Za-z0-9_.:->`; repeating a key returns the original result instead of repeating the effect.
* **Concurrency:** status changes take `expected_version`; a stale value is `409 VERSION_CONFLICT`. Illegal transitions are `409 INVALID_TRANSITION`; a failed guard (e.g. resolving without verified recovery evidence) is `409 GUARD_FAILED`.
* **Errors:** always `{"error": {"code", "message", "details"}}`.
* **Limits:** per-actor rate limits (`429 RATE_LIMITED` + `Retry-After`; `X-RateLimit-*` headers on every response), 1 MiB body cap (413), JSON nesting depth 32. Details: [security/README.md](security/README.md).
* **Machine callers** may be required to sign requests (HMAC-SHA256); see the security guide. Browsers never sign.
* **Realtime:** WebSocket, token sent in the first message (never in the URL); the server streams the incident's events in order from PostgreSQL and a reconnecting client resumes from its last sequence with no gaps or duplicates.
* **Time:** all timestamps are ISO-8601 UTC. Scenario incidents run on a simulated clock (`execution_mode: simulated`).

## Endpoints

### telemetry

| Method | Path | What it does |
|---|---|---|
| POST | `/v1/metrics` | Ingest authenticated OTLP/JSON metrics from the service-role bridge; validated samples are stored idempotently. |
| GET | `/api/telemetry/metrics` | Read persisted telemetry samples (optional `service_id`, `metric`, `limit`). |
| GET | `/api/detection/status` | Inspect live detector configuration, active episodes, and last evaluation time. |

### actions

| Method | Path | What it does |
|---|---|---|
| GET | `/api/actions/catalog` | The action allowlist: types, risk, targets, parameter schema, approval rule, reversibility |
| GET | `/api/actions/{action_id}` | Get Action |
| POST | `/api/actions/{action_id}/approve` | Approve a risky action (admin, never the requester) |
| POST | `/api/actions/{action_id}/execute` | Execute an APPROVED, unexpired action (exactly once). Takes no input. |
| POST | `/api/actions/{action_id}/reject` | Reject a pending action (admin; reason required) |
| GET | `/api/incidents/{incident_id}/actions` | List Actions |
| POST | `/api/incidents/{incident_id}/actions` | Request an allowlisted action (parameters validated, bounded, time limited) |
| GET | `/api/incidents/{incident_id}/runbook` | Contextual runbook guidance derived from the incident's stored suspect and anomalies |

### comments

| Method | Path | What it does |
|---|---|---|
| GET | `/api/incidents/{incident_id}/comments` | List Comments |
| POST | `/api/incidents/{incident_id}/comments` | Add Comment |

### evaluation

| Method | Path | What it does |
|---|---|---|
| GET | `/api/evaluations` | Per-scenario evaluation records (latest per scenario), with every failed check |
| GET | `/api/evaluations/summary` | Aggregate metrics over the latest evaluation of every scenario (null = not measured; denominators always stated) |

### events

| Method | Path | What it does |
|---|---|---|
| POST | `/api/events` | Ingest an EventEnvelope (idempotent by event_id) |

### incidents

| Method | Path | What it does |
|---|---|---|
| GET | `/api/incidents` | List / filter incidents |
| POST | `/api/incidents` | Create an incident manually |
| GET | `/api/incidents/{incident_id}` | Get Incident |
| PATCH | `/api/incidents/{incident_id}/status` | State-machine transition |
| GET | `/api/incidents/{incident_id}/timeline` | Durable event timeline (catch-up via after_sequence) |

### investigation

| Method | Path | What it does |
|---|---|---|
| GET | `/api/handoff` | Morning handoff: active incidents needing attention + recently closed (stored data only) |
| GET | `/api/incidents/{incident_id}/anomalies` | Anomalies |
| GET | `/api/incidents/{incident_id}/audit` | Audit Trail |
| GET | `/api/incidents/{incident_id}/evidence` | Evidence |
| GET | `/api/incidents/{incident_id}/hypotheses` | Hypotheses |
| GET | `/api/incidents/{incident_id}/impact` | Latest impact analysis (observed vs predicted impact, priority rationale) |
| GET | `/api/incidents/{incident_id}/postmortem` | Factual postmortem built only from stored incident data (DRAFT while open) |
| GET | `/api/incidents/{incident_id}/recovery` | Recovery state derived from durable RECOVERY_EVIDENCE (can it be resolved? why not?) |
| GET | `/api/incidents/{incident_id}/replay` | Replay: the incident reconstructed from durable events, with state after every event |
| GET | `/api/incidents/{incident_id}/similar` | Similar past incidents, with a per-component score and the reasons they are considered similar |

### investigator

| Method | Path | What it does |
|---|---|---|
| POST | `/api/incidents/{incident_id}/investigate` | Ask the investigator (read-only; every claim cites evidence; never executes anything) |
| GET | `/api/investigator/questions` | The questions the evidence-grounded investigator answers |

### overview

| Method | Path | What it does |
|---|---|---|
| GET | `/api/dashboard` | Operational summary: active incidents by priority/status, overdue, per-service incident heat, recent incidents, scenario activity |
| GET | `/api/topology` | Catalog dependency graph (source depends on target) with service kinds, criticality and customer-facing capabilities |

### scenarios

| Method | Path | What it does |
|---|---|---|
| GET | `/api/scenario-runs` | List Runs |
| GET | `/api/scenario-runs/{run_id}` | Get Run |
| POST | `/api/scenario-runs/{run_id}/recover` | Apply the scenario's mitigation to an ACTIVE run and VERIFY recovery from observed telemetry (admin). Records RECOVERY_EVIDENCE on the incident (MITIGATING -> RECOVERY_VERIFY); never resolves it. |
| GET | `/api/scenarios` | The scenario catalog (all 50): contract summary, tunable bounds, execution mode |
| GET | `/api/scenarios/{scenario_id}` | One full scenario contract (including ground truth and evaluation rules, labelled as such) |
| POST | `/api/scenarios/{scenario_id}/runs` | Start a controlled, bounded, SIMULATED scenario run (admin). Returns 202; the run executes in a worker and its incident appears through the normal pipeline |

### security

| Method | Path | What it does |
|---|---|---|
| GET | `/api/security/events` | Recent security events (rate limits, signature failures, replays, lockouts, authorization denials). Never contains credentials or bodies. |

### system

| Method | Path | What it does |
|---|---|---|
| GET | `/api/meta/me` | The authenticated actor and role (UI hints only; the server enforces every permission) |
| GET | `/api/meta/realtime` | Realtime fan-out status (Redis wake-ups; PostgreSQL is the source of truth) |
| GET | `/api/meta/state-machine` | The enforced incident state machine (data-driven clients) |
| GET | `/health` | Health |

### tasks

| Method | Path | What it does |
|---|---|---|
| GET | `/api/incidents/{incident_id}/tasks` | List Tasks |
| POST | `/api/incidents/{incident_id}/tasks` | Create Task |
| PATCH | `/api/tasks/{task_id}` | Update Task |

## A typical sequence

```text
POST  /api/scenarios/{id}/runs         admin      -> 202, a run; poll GET /api/scenario-runs/{run}
GET   /api/incidents/{incident}         viewer+    -> status, priority, deadline, affected services, suspect
GET   /api/incidents/{id}/hypotheses   viewer+    -> ranked root causes, each with evidence refs
GET   /api/incidents/{id}/impact       viewer+    -> observed_impact[] and predicted_impact[] (separate)
POST  /api/incidents/{id}/investigate  viewer+    -> grounded answer, claims, missing_evidence, executes_anything=false
PATCH /api/incidents/{id}/status       responder+ -> one legal step at a time, with expected_version
POST  /api/scenario-runs/{run}/recover admin      -> recovery evidence; incident moves to RECOVERY_VERIFY
PATCH /api/incidents/{id}/status       responder+ -> RESOLVED (allowed only with verified recovery evidence)
GET   /api/incidents/{id}/replay | /postmortem ; GET /api/handoff
```


## ML healthy-baseline administration

The admin-only `ml:baseline` permission exposes:

- `GET /api/ml/baselines` — list approved and revoked windows.
- `POST /api/ml/baselines` — approve a healthy window for one exact five-dimensional telemetry series. Required fields: `service_id`, `metric`, `unit`, `labels`, `source`, timezone-aware `healthy_from`, timezone-aware `healthy_until`, `rationale`, and optional `provenance`. At least 12 matching non-simulation samples must exist.
- `POST /api/ml/baselines/{baseline_id}/revoke` — revoke an approval.

Isolation Forest training excludes telemetry outside approved windows. An approval is an auditable human attestation, not an automatic assertion of health.
