# ML and Fault Lab repair notes

## Changes in this package

- The Isolation Forest artifact now stores its exact UTC training timestamp.
- Inference scores only observations strictly newer than that timestamp. Historical training-window rows are counted under `skipped_observations.historical_training_window` rather than being presented as fresh detections.
- If no post-training telemetry exists, the API returns `no_new_observations` with an actionable message instead of reporting zero anomalies as a completed inference run.
- Validation status is derived from the per-series evaluation outcomes. A model with no evaluable series reports `not_evaluated`; a model with actual unsupervised holdout diagnostics reports `warning` because no labelled ground truth exists. `validation_summary` counts both evaluated and not-evaluated series.
- Constant/near-constant metrics remain in telemetry and quality reporting. A series with no varying engineered features is explicitly explained as not modelable; it is not silently described as a successful evaluation.
- Training metadata explicitly states that valid non-simulation telemetry is not necessarily a verified healthy baseline. The current telemetry/fault-event schema does not provide a proven labelled healthy/fault exclusion join, so this limitation must be disclosed.
- The ML workspace displays training-data scope, validation coverage, fresh inference counts and skipped observations.

## Interpretation and limitations

Isolation Forest is an unsupervised anomaly detector, not a fault classifier, root-cause engine or probability estimator. Its `predict` output is a binary inlier/outlier label; `-score_samples` is an anomaly ranking score, not a probability. The chronological 80/20 per-series holdout is a diagnostic only without labels. The persisted final estimator is fitted on all eligible observations available at training time; subsequent inference is restricted to later observations.

The existing Fault Lab remains allowlisted to the three local Nimbus containers, requires explicit acknowledgement and bounded duration, uses authenticated in-container controllers, and generates read-only GET traffic. This package does not claim a physical fault experiment was executed during offline packaging. Fault effect, telemetry response, expiry and recovery must be verified against the running local Docker stack before reporting an end-to-end detection result.
