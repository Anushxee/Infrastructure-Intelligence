# Incident memory and similarity (Stage 19)

`GET /api/incidents/{id}/similar?limit=5` -> `matches[]` each with `score`, `components`, `weighted`, `reasons`, the past incident's `signature` and recorded `outcome`.
Signature: suspect, affected services, anomalous metrics (names and service:metric), propagation chain (services by first anomaly), dependency edges, priority, topology_stale.
Weights: suspect .30, dependency edges .20, metrics .20, affected services .15, propagation order .15; threshold 0.35 (`ii_platform/memory/similarity.py`).
Example: a Redis incident matches an earlier Redis incident with the same suspect/edges/metrics; an unrelated CPU incident is not listed at all.
Incident Room: "Similar past incidents" card (why similar, per-component %, outcome). Investigator: "What similar incidents happened before?" cites `memory:<id>`.
Limits: memory only knows incidents in this database; no cross-environment history; weights untuned (Stage 20). Tests: `make test-stage19`.
