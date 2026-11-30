# AI investigator (Stage 18)

`POST /api/incidents/{id}/investigate {"question": ...}` (incident:read, read-only) answers one of 7 questions: what is happening, why probably, what evidence supports it,
what is missing, what to investigate next, what similar incidents happened before, what safe action is recommended. `GET /api/investigator/questions` lists them.

Pipeline: `context.py` builds citable facts from durable data -> provider proposes {answer, claims[{text, evidence_refs}], missing_evidence, next_checks, safe_actions} ->
`guard.py` drops uncited/unknown-citation claims, caps confidence at the RCA state, allows only runbook-suggested allowlisted actions (never executed), and returns
`claims`, `rejected_claims`, `evidence_refs`, `cited_facts`, `missing_evidence`, `next_checks`, `safe_actions`, `confidence{level,basis}`, `grounded`, `executes_anything=false`.

Default provider: deterministic rules (no LLM, no network, free). Not a source of truth: answers restate the RCA/evidence; they do not add new facts.
Excluded from context: scenario ground truth. Incident Room: "Investigator" card (question buttons, claims with evidence refs, missing evidence, suggested actions marked NOT executed).
Tests: `make test-stage18`.
