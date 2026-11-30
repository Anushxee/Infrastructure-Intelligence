# Architecture overview

The per-component design notes in this folder go deep; this page is the map. Decisions and their reasons are in [DECISIONS.md](DECISIONS.md) (D-1 ... D-154).

## The path of one incident

```mermaid
sequenceDiagram
  participant S as Telemetry (live samples or scenario model)
  participant D as Detector
  participant C as Correlator
  participant E as Evidence graph
  participant R as RCA (rca-v2)
  participant I as Impact (impact-v1)
  participant A as Platform API
  participant P as PostgreSQL
  participant U as Incident Room
  S->>D: samples
  D->>C: anomalies (z-score vs baseline, severity)
  C->>E: one incident candidate; topology edges as evidence
  E->>R: observed + simulated evidence
  R->>I: ranked hypotheses, confidence state
  I->>A: EventEnvelope(s): ANOMALY, CORRELATION, RCA, IMPACT
  A->>P: append events (idempotent, ordered), project incident state
  P-->>U: WebSocket: ordered events (Redis only wakes the reader)
  U->>A: read incident, evidence, replay, postmortem
  U->>A: responder status changes (state machine + guards)
```

1. **Detect** ([anomaly.md](anomaly.md)): per-metric baselines, z-score deviation, severity. Missing data is not "healthy".
2. **Correlate** ([correlation.md](correlation.md)): many anomalies on dependent services become **one** incident, using the topology; stale topology is flagged.
3. **Evidence** ([evidence.md](evidence.md)): every fact used later is a stored row with provenance (`observed` or `simulated`) and a weight.
4. **RCA** ([rca.md](rca.md)): ranked hypotheses; score = weighted sum of documented signals (temporal precedence, dependency centrality, ...). Confidence is *capped* when evidence is thin and the result can be `ABSTAINED`. Weights live in `shared/constants/rca.json` (rca-v2).
5. **Impact and priority** ([impact.md](impact.md)): **observed** impact (cites evidence) and **predicted** impact (inferred, tagged) are separate. Priority is a points total with a written rationale; each point is tagged observed or predicted.
6. **Incident platform** ([incident-platform.md](incident-platform.md)): the state machine (DETECTED → ACKNOWLEDGED → TRIAGED → INVESTIGATING → MITIGATING → RECOVERY_VERIFY → RESOLVED, plus REOPENED / FALSE_POSITIVE), optimistic concurrency, idempotency, audit.
7. **Recovery** ([recovery.md](recovery.md)): RESOLVED requires RECOVERY_EVIDENCE recorded *after* entering RECOVERY_VERIFY with every check passed. A command's exit code is never evidence.
8. **Actions** ([actions.md](actions.md)): an allow-list; risky ones need a different admin to approve; default `dry_run`.
9. **Replay** ([replay.md](replay.md)), **postmortem** ([postmortem.md](postmortem.md)), **memory** ([memory.md](memory.md)), **investigator** ([investigator.md](investigator.md)): all computed from stored rows; nothing is generated from thin air.
10. **Realtime** ([realtime.md](realtime.md)): PostgreSQL is the truth; WebSocket reads ordered events; Redis only wakes it.
11. **UI** ([incident-room.md](incident-room.md), [../ui/README.md](../ui/README.md)).

## Invariants the tests defend
* PostgreSQL is the only source of truth; Redis loss changes latency, never correctness.
* A scenario's ground truth is never an input to detection, RCA, impact or the investigator.
* Observed and predicted impact are never merged; confidence and missing evidence are always shown.
* No state change without an authenticated actor and an audit row; the UI never grants permission.
* RESOLVED only through verified recovery evidence; no fake success anywhere.
* Replay of the event log equals the live state, gaplessly.
* Unmeasured metrics are `null` with a stated denominator, never zero.

## Components and where they live
| Component | Path |
|---|---|
| API, auth, RBAC, rate limits, signing | `services/incident-platform/ii_platform/{api,security}` |
| Incident state machine, recovery, replay, postmortem, memory, investigator | `services/incident-platform/ii_platform/{incident,...}` |
| Detector, correlator, evidence, RCA, impact | `services/intelligence-engine/` |
| Scenario engine and the 50 contracts | `scenarios/`, `services/intelligence-engine/` |
| Schemas and tuned constants | `shared/contracts`, `shared/constants` |
| Migrations | `database/migrations/` |
| Web UI | `frontend/incident-room/` |
| Target app (MVP baseline, preserved) | `apps/nimbus-store/` |

## Known limits
See the "Known limits" sections of [../testing/README.md](../testing/README.md), [../scenarios/README.md](../scenarios/README.md) and [../evaluation/README.md](../evaluation/README.md), and "Not covered" in [../security/README.md](../security/README.md).


Live application telemetry is persisted in `telemetry_samples` and evaluated by the PostgreSQL-backed Stage 29 detector. Active episodes and frozen baselines are persisted in `live_detection_state`; confirmed anomalies enter the same durable event-ingestion path as other anomaly producers. Simulation telemetry remains excluded from the live worker.
