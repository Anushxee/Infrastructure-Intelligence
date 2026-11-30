# Impact analysis and priority (Stage 9) and GATE D

`ii_intel.impact.analyze(graph, correlation_result[, rca_result])` produces an IMPACT_RESULT. Deterministic, no AI.

**Observed** (evidence-backed): symptomatic services, SLO breaches (observed value vs declared threshold), capabilities whose declared path contains a symptomatic service, symptoms that spread along evidenced edges.
**Predicted** (basis, no evidence refs): services that depend on an affected service (or the RCA suspect) within 2 hops over ACTIVE evidenced edges; capabilities whose path includes such a service.
**Declared**: `service_catalog.json` (criticality, capability paths), `slo.json` - owner-editable, assumptions flagged in D-72.

| Factor | Points | Kind |
|---|---|---|
| anomaly severity critical/high/medium/low | 3/2/1/0 | observed |
| SLO breach | 2 | observed |
| customer-facing capability with an observed symptom | 3 | observed |
| customer-facing capability only at risk | 1 | predicted |
| catalog criticality critical/high | 2/1 | observed |
| blast radius >= 0.5 | 1 | predicted |
| observed propagation | 1 | observed |

HIGH >= 6 (10 min), MEDIUM >= 3 (30 min), LOW (2 h). **Response targets, not repair times.** The deadline is detection time + target.

Platform: `IMPACT_RESULT` is accepted only if `ii_shared.impact_rules` pass and the observed evidence resolves to the incident's own evidence rows (publish `EVIDENCE_ADDED` first - `impact_and_emit` does). It updates priority/target/deadline/rationale with a `PRIORITY_CHANGE` audit row, unless the incident is closed, the result is older, or a human set the priority. Read it at `GET /api/incidents/{id}/impact`. See D-72..D-78.

**GATE D** (`make gate-d`): real detector -> correlator -> evidence -> RCA -> impact -> API; ONE incident holds ANOMALY_DETECTED < CORRELATION_RESULT < RCA_RESULT < IMPACT_RESULT in a gapless timeline, with the suspect, the reasoned priority, observed impact with resolvable evidence and predicted impact with a basis. Negative: unresolvable / inconsistent / ground-truth / foreign-service impact is rejected, recorded, and applies nothing.

Not done here: the UI countdown/priority card (Stage 10), tuning (Stage 20), AI narration (Stage 18).
