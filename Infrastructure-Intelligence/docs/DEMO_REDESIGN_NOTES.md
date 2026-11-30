# Teacher-demo product workspace update

## What changed

- Replaced the stage-catalog navigation with a feature-oriented product navigation.
- Added a Features directory that links to the existing operational workspaces and checks whether their authenticated APIs respond.
- Added an Infrastructure Monitoring workspace backed by persisted telemetry and the existing live detector/RCA worker status APIs.
- Expanded the Isolation Forest workspace with model readiness, persisted training metadata, separate Train and Run Detection actions, service/metric filters, score distribution, metric trend, anomaly timeline, and per-observation inspection.
- Kept the existing incident, topology, scenario simulation, recovery/run, evaluation, handoff, replay, postmortem and settings workflows.
- Added a dedicated named Compose volume for persisted Isolation Forest model artifacts.
- Added `.env.example`; no local `.env` or credentials are included in this archive.

## Isolation Forest semantics

The estimator is trained in Python with scikit-learn on persisted telemetry rows where `source <> 'simulation'`. It uses four per-series features: value, first difference, rolling mean and rolling standard deviation. At least 10 valid observations are required to train.

The model is persisted under `II_MODEL_DIR` with a metadata JSON file. The UI exposes separate endpoints:

- `GET /api/ml/isolation-forest/status`
- `POST /api/ml/isolation-forest/train`
- `POST /api/ml/isolation-forest/detect`
- `POST /api/ml/isolation-forest/analyze` (backward-compatible combined operation)

The score is an anomaly ranking, not a probability or explanation. Isolation Forest does not identify root causes; use the existing Incident Room RCA workflow for evidence-grounded causal analysis. Feature importance is intentionally not displayed because this model does not provide a reliable native feature-importance measure.

## Verification performed on the source tree

- Python compilation for the Incident Platform package: passed.
- JavaScript syntax checks for the modified frontend modules: passed.
- Docker Compose YAML parse: passed.
- `tests/integration/test_live_detection.py`: 11 passed.
- Isolation Forest train/detect smoke test with a controlled in-memory telemetry fixture: passed; model artifact and metadata were written and then loaded for inference.

A full Docker/browser end-to-end run was not performed in this packaging environment. After extracting the archive, run the existing stack and verify it against your local database and bearer token.
