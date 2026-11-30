# ML validation report — final closure pass

## Verified source behavior

- Stable series identity: deterministic SHA-256 of canonical JSON containing service, metric, unit, canonical labels and source.
- Temporal features are causal; chronological holdout feature selection and imputation are fitted on training rows only.
- Production training query restricts training observations to explicit `APPROVED` rows in `ml_healthy_baselines`, matching all five dimensions and the approved time interval.
- Baseline approval is admin-only, requires at least 12 matching non-simulation samples, and records actor, rationale, approval time and provenance. Approval is a human attestation; the platform does not claim to independently know that a period was healthy.
- No approved healthy window means training returns `insufficient_data` rather than treating arbitrary telemetry as healthy.
- Per-dimensional model identity, drift references, model provenance, versioned artifacts and atomic metadata writes remain in place.
- Persistent inference uses a prediction ledger as the idempotency authority; watermarks are monotonic high-water marks and do not reject late arrivals.

## Evaluation limits

Isolation Forest remains unsupervised. No independently verified labelled dataset is present, so accuracy, precision, recall, F1 and confusion-matrix metrics are not claimed. Chronological holdout outputs are unsupervised diagnostics only.

## Infrastructure validation limits

The new healthy-baseline migration and approval API have not been executed against PostgreSQL in this environment. PostgreSQL migration execution, live sampling SQL, restart persistence and concurrent worker behavior remain unverified until run against the actual database.
