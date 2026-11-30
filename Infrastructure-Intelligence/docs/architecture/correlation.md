# Correlation (Stage 6)

Code: `services/intelligence-engine/ii_intel/correlation/` | parameters: `shared/constants/correlation.json` (unvalidated starting values).

    anomalies + topology changes  --Symptom-->  Correlator  --links (each with evidence)-->  groups  --CORRELATION_RESULT-->  platform

A group is a set of symptoms connected by explained links. Output (contract `events/correlation_result`): affected_services (symptoms),
related_services (silent services on the evidence paths), evidence_edges (real topology edges), alert_count_raw / alert_count_grouped,
confidence, incident_candidate_id, plus the per-link explanation, `topology_available`, `topology_stale`, window and merge info.

| Link kind | Meaning | base |
|---|---|---|
| shared_evidence | same underlying metric observation | 1.00 |
| same_service | same service within the window | 0.90 |
| direct_dependency | a depends on b | 0.85 |
| transitive_dependency | a -> m -> b | 0.70 |
| common_dependency | a -> m <- b (m may be silent) | 0.65 |
| scenario_context | same controlled experiment (optional) | 0.50 |

Not linked: common dependents (a <- m -> b). Beyond 2 hops: not linked. No topology: only same-service/evidence/scenario links, flagged.

Pipeline order the platform requires (`correlate_and_emit`): ANOMALY_DETECTED (correlation_id = candidate id) FIRST, then CORRELATION_RESULT.

## Measured (controlled, seeded data)
* Real recorded Nimbus topology: product + order latency anomalies -> 1 incident, common dependency `ii-postgres`, 2 evidence edges.
* Cascade Redis -> DB -> product -> order: 5 raw alerts -> 1 incident. Frontend failure unrelated to the DB path -> separate incident.
* 40 random topology/anomaly sets: partition, connectivity, evidence-edge-exists and contract invariants hold.
* Partition independent of arrival order (30 shuffles).

## Limitations
No trace/request relationships; merged candidates are not merged into one incident by the platform (D-50); thresholds unvalidated.
