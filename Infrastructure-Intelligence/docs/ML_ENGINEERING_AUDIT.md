# Isolation Forest ML Engineering Audit

**Scope:** the additional Isolation Forest detector under `services/incident-platform/ii_platform/detection/isolation_forest.py`, its authenticated telemetry API, and the Incident Room ML workspace. The existing live Z-score/rule detector is retained and is not replaced by this model.

## Architecture and data policy

- Input: persisted rows in `telemetry_samples`; `source='simulation'` is excluded.
- Models are fit independently for each `service_id + metric` series. This prevents pooling CPU percentages, latency, byte counts, and other different units into a single numeric estimator.
- Features: raw metric value, first difference, causal rolling mean, and causal rolling standard deviation over at most five observations.
- Features are generated in timestamp order. Each feature vector uses the current and earlier observations only.
- No standard scaling is applied. Isolation Forest uses randomized tree partitions rather than a distance metric; separate per-series estimators also avoid cross-unit magnitude domination.
- Invalid/non-finite values and invalid timestamps are rejected and counted. Duplicate service/metric/timestamp observations are deduplicated and counted. SQL schema constraints already make core `value` and `observed_at` columns `NOT NULL`; the report separately counts missing source values if encountered.
- Missing feature values are reported per feature. Any unexpected missing feature values are median-imputed using statistics learned from the training partition only. The current causal feature builder ordinarily produces complete features, so zero imputation is not used.
- IQR outliers are counted but retained. Isolation Forest is intended to score unusual observations; silently deleting them before training would hide the very cases under investigation.
- Telemetry gaps are flagged heuristically when an interval exceeds both three times the series median interval and the median interval plus five minutes.

## Validation methodology

For every eligible service/metric series with at least 12 valid observations:
1. Sort chronologically.
2. Use the first 80% for fitting the evaluation estimator and the final 20% as a temporal holdout.
3. Learn median imputation values from the training partition only.
4. Evaluate holdout anomaly rate and anomaly-score distribution.
5. Compare anomaly labels across random seeds 7, 21, and 42.
6. Where sample sizes allow, report the number flagged under contamination settings 0.03, 0.05, and 0.10. These are sensitivity diagnostics, not test-set tuning.
7. After diagnostics, fit the persisted production estimator on the available eligible series.

Default estimator configuration: `n_estimators=150`, `max_samples=min(256, series sample count)`, `contamination='auto'`, `max_features=1.0`, `bootstrap=False`, `random_state=42`. The `auto` setting avoids claiming a known anomaly prevalence. The selected configuration is stored in metadata and each series model bundle.

No labelled anomaly truth exists in the telemetry schema. Therefore precision, recall, F1, confusion matrix, ROC-AUC and PR-AUC are **not calculated**. The validation status remains **Warning** when only unsupervised diagnostics are available; it is not presented as a validated production classifier.

## Lifecycle and drift

- Model metadata includes version, timestamps, series configuration, quality report, holdout diagnostics, and limitations.
- Each training run writes an immutable versioned Joblib artifact and updates the stable latest artifact.
- Inference loads the persisted model and its feature order/imputation values; it does not retrain.
- Unknown or under-sized service/metric series are skipped and counted rather than assigned fabricated results.
- Drift checks compare current per-series feature medians with that series' training median in training-IQR units. This is a feature-distribution warning only, not proof of performance degradation.

## Audit classification

| Requirement | Classification | Notes |
|---|---|---|
| Missing values | Implemented and tested | Feature-level missing percentages and source missing counts; training-only median imputation path. DB core columns are NOT NULL. |
| Null values | Implemented and tested | Null source values rejected and counted. |
| Infinite values | Implemented and tested | NaN/positive infinity/negative infinity rejected via finite-value check. |
| Duplicate observations | Implemented and tested | Duplicate service/metric/normalized timestamp records deduplicated and counted. |
| Incorrect data types | Implemented and tested | Numeric conversion validated; invalid conversions rejected and counted. |
| Invalid timestamps | Implemented and tested | ISO timestamps parsed and normalized to UTC; malformed timestamps rejected. Naive timestamps are interpreted as UTC. |
| Outlier treatment | Implemented and tested | IQR counts reported; points retained for anomaly scoring. |
| Missing telemetry periods | Implemented but not fully tested | Median-interval gap heuristic; threshold is a practical warning, not a domain SLA. |
| Insufficient samples | Implemented and tested | Per-series minimum 12; short series are not silently pooled. |
| Constant/near-constant features | Implemented and tested | Constant and near-constant features are excluded from a series estimator and reported in quality stats. |
| Data leakage prevention | Implemented and tested | Causal features, chronological split, training-only imputation. |
| Temporal validation | Implemented and tested | Chronological 80/20 per series. Multi-window backtesting remains future work. |
| Overfitting/generalization | Implemented but not fully tested | Holdout and seed stability diagnostics; no long-running production study or labels. |
| Feature engineering | Implemented and tested | Uses only persisted metric values and causal temporal features. |
| Scaling | Not applicable | No standard scaling: tree partition model; independent series models. |
| Hyperparameter selection | Implemented but not fully tested | Documented fixed defaults and contamination sensitivity diagnostics; no labelled tuning objective. |
| Model evaluation | Implemented but not fully tested | Unsupervised diagnostics only; supervised metrics are not applicable without labels. |
| Model stability | Implemented but not fully tested | Pairwise seed agreement on the temporal holdout. |
| Model persistence/versioning | Implemented and tested | Versioned immutable artifact plus stable latest artifact and metadata. |
| Drift monitoring | Implemented but not fully tested | Per-series median shift relative to training IQR; heuristic only. |
| Reproducibility | Implemented and tested | Fixed random state and persisted configuration. |
| Training/inference consistency | Implemented and tested | Persisted feature order and imputation medians reused during inference. |

## Test evidence in this build

Focused regression command:

```bash
PYTHONPATH=shared/python:services/incident-platform:services/intelligence-engine pytest -q tests/integration/test_isolation_forest_quality.py tests/integration/test_live_detection.py
```

Result in the packaging environment: **15 passed**.

Also checked Python compilation for the ML module and telemetry API, and JavaScript syntax for the ML workspace. Docker Compose validation was not run in the packaging environment because Docker CLI is unavailable there.

## Remaining limitations

- No ground-truth labels: no supervised performance metrics or calibrated operational false-positive rate.
- One chronological 80/20 holdout per series is a baseline validation, not exhaustive rolling-origin backtesting.
- Seed agreement and contamination sensitivity are diagnostics, not proof of reliability.
- Gap detection uses a generic threshold; service-specific scrape intervals/SLOs would be better.
- Drift checks detect distribution movement, not concept drift or model performance degradation.
- A human SRE review is still required before treating an anomaly as an incident or taking action.
