# Postmortem and morning handoff (Stage 17)

`GET /api/incidents/{id}/postmortem` -> sections: what_happened, timing (detected, first response vs target, resolved, duration), root_cause (likely, with confidence state, reasons, alternatives, missing evidence),
supporting_evidence (RCA evidence refs), impact (observed vs predicted_NOT_OBSERVED), status_history, response_actions, recovery, remaining_tasks, missing_evidence, recommendations; plus a `markdown` rendering.
`GET /api/handoff?window_hours=12` -> active incidents needing attention (ordered), recently closed, summary counts.
Rules: stored data only; DRAFT while open; unrecorded = "not recorded"; recommendations are rule-based with their basis; response targets are targets, not repair-time promises.
UI: "Postmortem" card in the Incident Room; "Handoff" page. Tests: `make test-stage17`.
