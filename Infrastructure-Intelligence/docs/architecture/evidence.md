# Evidence graph (Stage 7)

`ii_intel.evidence` is where "is this statement actually supported?" is decided, once, for everything downstream (RCA, impact, UI, AI).

* **Evidence** (`evidence.schema.json`): 10 types; deterministic id; provenance observed < simulated < predicted. Build only via `builders.*` (summary derived from payload).
* **EvidenceGraph**: idempotent store, resolve by id or `source_ref` (latest wins), `about(service)`, `coverage()`, `timeline()`, `derived_from(anomaly)`.
* **Claims** (`claim.schema.json`): `validate_claim` -> `SUPPORTED | UNSUPPORTED | DANGLING | NO_EVIDENCE` with reasons; `claim_dict` emits only supported claims and derives provenance (weakest rolls up).
* **Missing evidence**: `expect`, `add_freshness`, `add_correlation_flags`, `missing_items`.
* **Platform**: `EVIDENCE_ADDED` events project into the `evidence` table (idempotent, immutable); readable at `GET /api/incidents/{id}/evidence`.

Predicate entailment: depends_on (ACTIVE edge src->tgt) · observed_metric · anomalous · topology_changed · changed · injected (simulated only) · recovered / not_recovered (polarity-checked) · similar_to.

Not done here (by design): the evidence graph is in-memory per analysis; durable per-incident storage is the platform `evidence` table.
