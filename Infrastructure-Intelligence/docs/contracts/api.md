# Incident Platform REST API (Stage 5)

Authoritative contract: `docs/contracts/openapi.json` (generated; a test fails if the running app drifts from it - run `make openapi`
and review the diff). Interactive docs when running: `/docs`.

Run:  `DATABASE_URL=... II_API_TOKENS=... uvicorn --factory ii_platform.api.app:create_app --port 8000` (`make api`)
Auth: `Authorization: Bearer <token>`; the token decides actor + role (see `.env.example`, D-38).

| Method & path | Role(s) | Notes |
|---|---|---|
| POST `/api/events` | service, admin | EventEnvelope ingestion. 201 CREATED / 200 ATTACHED, STORED, DUPLICATE |
| POST `/api/incidents` | responder, admin | Manual incident. **Idempotency-Key required** |
| GET `/api/incidents` | viewer+ | `status`, `priority`, `limit` (1-200), `offset`; newest first |
| GET `/api/incidents/{id}` | viewer+ | `{incident, server_time}` (use `server_time` for countdowns) |
| PATCH `/api/incidents/{id}/status` | responder, admin | State machine + `expected_version` |
| GET `/api/incidents/{id}/timeline` | viewer+ | `after_sequence` catch-up; `last_sequence`, `has_more` |
| GET `.../evidence`, `.../hypotheses`, `.../anomalies`, `.../audit` | viewer+ | evidence/hypotheses are empty until Stages 7/8 |
| POST/GET `.../tasks`, PATCH `/api/tasks/{id}` | responder, admin (GET viewer+) | optimistic `expected_version` |
| POST/GET `.../comments` | responder, admin (GET viewer+) | author = authenticated actor |
| GET `/health` | none | DB reachability |

Errors: always `{"error": {"code", "message", "details"}}`. 400 invalid request / 401 (also `SIGNATURE_REQUIRED|INVALID|STALE`, `REPLAY_REJECTED`) / 403 (audited) / 404 / 409 state conflict / 413 `REQUEST_TOO_LARGE` / 429 `RATE_LIMITED` (`Retry-After`; every response carries `X-RateLimit-*`). See docs/security/README.md
(`VERSION_CONFLICT` carries `details.current_version`; `INVALID_TRANSITION`, `GUARD_FAILED`, `INVALID_TASK_TRANSITION`,
`IDEMPOTENCY_KEY_REUSED`, `IDEMPOTENCY_CONFLICT`).

Idempotency: see D-40/D-41. Replays carry `Idempotent-Replay: true`.
Responses carry both the incident and the committed events so a client can apply them without a refetch; the same events are
what the realtime layer (Stage 11) will fan out AFTER commit.

Not built yet: actions, scenarios, evaluations, replay, handoff, WebSocket (D-44).
