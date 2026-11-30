# ML train / validation / final-test protocol

## Isolation Forest training (healthy baseline data)

- Only explicitly approved healthy training-baseline observations are eligible.
- Each service/metric/unit/labels/source series is ordered chronologically.
- Each eligible series must contain at least 100 observations (enforced minimum). For a stronger baseline, target at least 300 observations per service/metric dimensional series, giving approximately 210 training, 45 validation, and 45 test observations per series.
- Split each series chronologically into 70% training, 15% validation, and 15% test.
- Feature selection, imputation statistics, and the persisted Isolation Forest estimator are fitted on the training partition only.
- Validation and test partitions are not used to fit the estimator, select features, calculate imputation values, tune contamination, or select a threshold.
- Validation and test partitions receive unsupervised diagnostic summaries only. Those summaries are not supervised performance metrics.
- The inference cursor advances beyond the complete approved baseline interval so the held-out baseline rows are not subsequently ingested as new production predictions.

## Independent labelled evaluation

- Faulty labels come only from recovery-verified physical Fault Lab runs and the physical `started_at` to `fault_ended_at` interval.
- Normal labels come only from separately approved post-training healthy-control windows with timestamped health-check evidence.
- Predictions must belong to the current model version and be created after model training.
- Approved model-training baseline observations are excluded from labelled evaluation.
- A service-minute is assigned to exactly one independent experiment/control window. All minutes from one window remain in one partition.
- Within each class, independent windows are sorted chronologically and split 60% development, 20% validation, 20% final test.
- Development and validation windows are excluded from headline metrics. Accuracy, precision, recall, F1, specificity, balanced accuracy, ROC-AUC, PR-AUC, and confusion matrix use the final test partition only.
- The final test requires at least 30 faulty and 30 normal service-minute samples and at least five independent windows of each class. Otherwise the report remains `insufficient_data` and headline metrics are withheld.
- Cluster-bootstrap confidence intervals resample whole final-test windows, never individual minutes.

## Recommended collection target

For four supported fault modes (latency, HTTP 5xx, connection error, CPU stress), target 50 independent, recovery-verified runs per mode (200 total) and at least 25 independent healthy-control windows. Keep each run separate with verified recovery between experiments. Collect real application telemetry and real health-check evidence; this software never fabricates or synthetically labels observations to satisfy sample targets.

With a 60/20/20 window split, this target reserves approximately 10 unseen fault runs per mode and five unseen healthy windows for final testing. Because each fault run is capped at 60 seconds in the current Fault Lab API, the final test may still have relatively few faulty service-minute samples. Check actual test sample counts; increase independent runs if fewer than 30 faulty test service-minutes are available. Healthy control windows should be long enough to contribute at least 30 test service-minutes in total.

## Important interpretation

No implementation can guarantee zero overfitting. This protocol reduces leakage and overfitting risk through chronological separation, training-only fitting, independent experiment-window grouping, a frozen unsupervised decision rule, and a final held-out test. The final report must state actual sample and window counts and must not claim generalization beyond the services, fault modes, and operating conditions tested.
