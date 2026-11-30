# UI (Stage 23)

Served at `/ui`. Dependency-free static SPA; strict CSP; token in sessionStorage; light and charcoal-dark themes (toggle in the header, persisted).

| Route | View | Data source |
|---|---|---|
| `#/dashboard` (default) | Overview: active/priority/overdue tiles, status, service heat, recent incidents, runs | `GET /api/dashboard` |
| `#/incidents` | Incident list | `GET /api/incidents` |
| `#/incident/<id>` | Incident Room (priority, countdown/overdue, observed vs predicted, evidence, confidence, missing evidence) | incident APIs + WebSocket |
| `#/topology` | Dependency graph; symptom / suspect / simulated nodes from real incidents | `GET /api/topology`, `/api/dashboard` |
| `#/scenarios` | Catalog with filters, details, start a run (admin) | `/api/scenarios` |
| `#/runs`, `#/run/<id>` | Run list, progress, recover, verdict | `/api/scenario-runs` |
| `#/evaluation` | Stored evaluations and aggregates | `/api/evaluations` |
| `#/replay/<id>`, `#/postmortem/<id>` | Durable replay and postmortem pages | incident APIs |
| `#/handoff`, `#/settings` | Handoff, token and theme | |

Tests: `make test-stage23` (real Chromium, real server, real pipeline; checks counts against the API, no horizontal overflow at 375/768/1300 px, both themes, one h1, labelled controls, 4.5:1 text contrast, no console errors).
The topology graph is the design-time catalog, not live health; affected services come from stored incidents only.
