# Replay (Stage 16)

`GET /api/incidents/{id}/replay` reconstructs the incident from `incident_events` (the durable log; Redis is not involved).
Each frame: `sequence`, `event_id`, `event_type`, `category`, `occurred_at`, `producer`, `actor`, `headline`, `payload`, and `state` after the event
(status, priority at creation, latest impact priority, primary suspect + RCA confidence, anomalies, evidence events, tasks done/total, comments, actions, recovery verified).

Integrity fields: `gapless`, `consistent_with_live` + `consistency[]` (status, tasks_total, tasks_done, comments, sequence), `truncated`.
Incident Room: "Replay" card - Load, Step back/forward, Play/Pause (Slow/Normal/Fast), scrubber, jump-to-event list.
What replay does NOT show: anything not recorded as an event (e.g. raw telemetry samples); audit-log rows are a separate trail. Tests: `make test-stage16`.
