# Incident Room UI (Stage 10)

Static, dependency-free SPA in `frontend/incident-room/`, served by the platform API at **`/ui`** (decisions D-79..D-84).

Run it: `make ui` (needs PostgreSQL; dev tokens), then in another shell
`python3 scripts/demo/seed_incident_room.py --service-token svc-dev-token-0000000 --responder-token resp-dev-token-000000`
and open the printed URL. In **Settings** paste a token (viewer / responder / admin) - the server decides what that role may do.
The seeder runs the REAL pipeline (recorded Nimbus topology + controlled telemetry -> detector -> correlator -> evidence -> RCA -> impact).

| Panel | API source |
|---|---|
| title, status, priority, deadline/countdown, lifecycle, allowed moves | `GET /incidents/{id}`, `/api/meta/state-machine` |
| suspect, confidence, hypotheses + reasons, missing evidence | `/hypotheses`, RCA_RESULT in `/timeline` |
| why this priority (observed/predicted tags) and impact | `/incidents/{id}` `priority_rationale`, `/impact` |
| evidence (provenance, raw payload) | `/evidence` |
| dependency graph | `topology_edge` evidence + `/anomalies` |
| timeline, tasks, comments, audit | `/timeline`, `/tasks`, `/comments`, `/audit` |
| recovery state, scenario, runbook | RECOVERY_EVIDENCE events / simulated evidence / (none yet - Stage 13/14) |

Tests: `tests/integration/test_ui.py` (static guarantees, theme contrast, real Chromium against a live server). `make test-stage10`.
