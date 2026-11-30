# ML ground-truth and independent experimental evaluation

## Evaluation unit and target

The report is **service-level**, not metric-level. Predictions from the persisted
Isolation Forest are collapsed into one service/minute decision: if any metric
prediction for that service/minute is `Anomaly`, the service-minute prediction
is faulty. The anomaly score is the maximum metric score in that service-minute.
This avoids treating multiple metrics from one service-minute as independent
ground-truth cases.

## Ground-truth sources

- Faulty: durable Fault Lab run with status `RECOVERY_VERIFIED`; label interval
  is `started_at` through `ended_at`.
- Normal: separately approved `ml_ground_truth_controls` interval, with operator
  rationale and evidence containing `verification_method` plus `health_checks`
  or `control_run_id`.
- Everything else is unlabelled. Intervals that conflict within a service-minute
  are excluded.

A recovery-verified run proves that the fault controller was deactivated and
recovery probes succeeded. It does not prove that every metric in the service
was individually abnormal; therefore the current target is service state.

## Leakage controls

1. Inference records must belong to the current persisted model version.
2. Predictions must have been created at or after the model training timestamp.
3. Healthy evaluation controls must start after training.
4. Evaluation excludes observations inside approved healthy training-baseline
   windows.
5. Healthy control windows cannot overlap approved training baselines or
   Fault Lab experiment intervals.

Use chronological separation. Do not randomly split adjacent telemetry points.
After changing model parameters or retraining, collect new post-training
controls and new Fault Lab runs, then rerun evaluation.

## Metrics

Accuracy, precision, recall, F1, specificity, balanced accuracy, ROC-AUC and
average precision (PR-AUC) are computed from service-minute decisions. ROC-AUC
and PR-AUC use Isolation Forest anomaly scores (higher means more anomalous).
Confusion matrix uses TN/FP/FN/TP.

At least 10 service-minute samples per class are required before headline
metrics are shown. 95% cluster-bootstrap intervals are only attempted when
there are at least five independent fault runs and five independent control
windows. This threshold is a UI/reporting guard, not a guarantee of statistical
power. More independent experiments are strongly recommended.

## Reproducible workflow

1. Apply migrations using `python3 scripts/setup/migrate.py` (never use
   `--reset`).
2. Train the Isolation Forest on approved healthy training baselines.
3. Run and complete multiple real Fault Lab experiments; require
   `RECOVERY_VERIFIED`.
4. Approve separate healthy control windows after the model training timestamp.
   Provide verifiable health-check/control-run evidence.
5. Run inference so the current model version has persisted predictions.
6. Run `POST /api/ml/ground-truth/evaluate`.
7. Record the model version, evaluation timestamp, class counts, experiment IDs,
   and report JSON with any academic results.

## Limitations

The current labels represent service-level state, not metric-specific causality.
Time-adjacent service-minute windows are correlated. A rigorous paper should
report independent run counts, test multiple fault modes and durations, and
avoid claiming generalization from a single campaign or one service.


## Additional validity safeguards (upgrade)

- Fault intervals now end at `fault_ended_at`, captured when the real fault is deactivated; `ended_at` remains the recovery-verification completion time. The evaluation excludes historical verified runs without `fault_ended_at` because their true physical deactivation time cannot be reconstructed safely.
- Healthy control evidence must contain at least two successful, timezone-aware health checks spanning the complete control interval. This is still an operator-approved control protocol, not proof that every possible failure mode was absent; retain the evidence and describe the limitation.
- Each service-minute is assigned to one deterministic window cluster. Confidence intervals use a stratified cluster bootstrap that resamples whole independent windows within class, with 2,000 replicates. The intervals remain exploratory when there are only five independent windows per class.
- The persisted Isolation Forest decision rule remains the source of binary predictions. Do not tune contamination or a decision threshold on the labelled evaluation set. Record model version, training timestamp, estimator parameters and feature schema when publishing results.
