# Deterministic RCA (Stage 8) and GATE C

`ii_intel.rca.analyze(graph, correlation_result)` ranks candidate root-cause services from an `EvidenceGraph` (Stage 7) and one CORRELATION_RESULT. No AI is involved (Stage 18 adds AI *after* this, grounded on these results).

| Signal | Weight | Meaning |
|---|---|---|
| temporal precedence | 0.30 | first symptom earlier than the other symptomatic services (+/-5 s counts half) |
| dependency centrality | 0.25 | services depending on the candidate within 2 hops (decayed 0.7/hop), over ACTIVE evidenced edges only |
| symptom coverage | 0.20 | share of symptomatic services the candidate explains |
| change correlation | 0.15 | real deployment/config/flag/restart change on the candidate within 900 s before the first symptom |
| metric strength | 0.10 | strongest anomaly deviation on the candidate (reference 10 sigma) |

Weights are the spec's starting values, **not validated**; Stage 20 tunes them from measured results.

States: `CONFIDENT` / `PLAUSIBLE` / `UNCERTAIN` (no suspect named; `missing_evidence` says why). Confidence = score x completeness penalties (heuristic, not calibrated).

Never used as a signal: scenario ground truth / `evaluation_context` / `scenario_action` changes. Never emitted: a hypothesis without resolvable evidence about its own service.

Platform: `RCA_RESULT` is accepted only if `ii_shared.rca_rules` pass and every cited evidence id resolves to the incident's own evidence rows (publish `EVIDENCE_ADDED` first - `rca_and_emit` does). See D-65..D-71.

**GATE C** (`make gate-c`): real detector -> correlator -> evidence graph -> RCA -> events -> API; the incident shows the suspect, ranked hypotheses with rationale, and every `evidence_ref` resolves at `GET /api/incidents/{id}/evidence`. Negative: unsupported / ground-truth / foreign-service / dangling evidence is rejected, durably recorded, and applies nothing.

Not done here: UI for RCA (Stage 10), tuning (Stage 20), AI narration (Stage 18), impact/priority (Stage 9).
