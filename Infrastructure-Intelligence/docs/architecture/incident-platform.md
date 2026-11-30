# Incident platform (Stage 4)

PostgreSQL is the durable source of truth (Redis, later, is fan-out only). Schema: `database/migrations/0001_incident_platform.sql`
(spec section 18 + documented additions). Apply: `python3 scripts/setup/migrate.py` (`--reset --yes` drops everything).

    EventEnvelope --> ingest_event --> raw_events (inbox, idempotent by event_id)
                                   --> incidents / anomalies / incident_events (gapless per-incident sequence) / audit_log
    status change --> transition_status --> state machine (+ evidence guards) --> UPDATE + event + audit   (one transaction)

Code: `services/incident-platform/ii_platform/` - `incident/state.py` (pure machine), `incident/service.py` (only writer of incident state),
`ingestion.py`, `db/` (connection + migrations). State machine data: `shared/constants/incident_state_machine.json`.

Contract with the realtime layer (Stage 11): service/ingest functions RETURN the committed events; broadcasting happens after commit, by the caller.

Not built yet: HTTP API (Stage 5), RBAC (Stage 5/22), tasks/comments/actions behaviour (tables exist), WebSockets/Redis (Stage 11).

## Lifecycle rules (D-27 / D-28 / D-29)
```
DETECTED -> ACKNOWLEDGED -> TRIAGED -> INVESTIGATING -> MITIGATING -> RECOVERY_VERIFY -> RESOLVED   (RESOLVED needs recovery_verified)
                                         ^   ^              |  ^            |  |
                                         |   +--- reason ---+  +-- reason --+  +-- reason --> INVESTIGATING
RESOLVED --(verified_regression + reason)--> REOPENED --> INVESTIGATING          any active state -> FALSE_POSITIVE
```
Backward edges and reopening always carry a reason (event + audit). Enforced in the service, and again at COMMIT by a deferred DB trigger (migration 0002). Reopening never edits history: the timeline is append-only; `last_resolved_at` and `reopen_count` preserve what `resolved_at` (NULL while reopened) cannot.
