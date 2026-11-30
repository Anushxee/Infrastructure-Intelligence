from datetime import datetime, timezone

from ii_platform.detection.ground_truth_evaluation import _minute, _safe_metrics


def test_confusion_matrix_and_standard_metrics():
    metrics, matrix = _safe_metrics(
        [0, 0, 1, 1], [0, 1, 1, 0], [0.1, 0.8, 0.9, 0.2]
    )
    assert matrix == {"tn": 1, "fp": 1, "fn": 1, "tp": 1}
    assert metrics["accuracy"] == 0.5
    assert metrics["precision"] == 0.5
    assert metrics["recall"] == 0.5
    assert metrics["f1"] == 0.5
    assert metrics["specificity"] == 0.5


def test_auc_uses_higher_score_for_anomaly():
    metrics, _ = _safe_metrics([0, 0, 1, 1], [0, 0, 1, 1], [0.1, 0.2, 0.8, 0.9])
    assert metrics["roc_auc"] == 1.0
    assert metrics["pr_auc"] == 1.0


def test_minute_bucket_normalizes_timezone_and_seconds():
    value = _minute("2026-11-20T12:34:56+05:30")
    assert value == datetime(2026, 11, 20, 7, 4, tzinfo=timezone.utc)


def test_metrics_handle_zero_division_without_crashing():
    metrics, matrix = _safe_metrics([0, 0], [0, 0], [0.1, 0.2])
    assert metrics["precision"] == 0.0
    assert metrics["recall"] == 0.0
    assert metrics["f1"] == 0.0
    assert matrix["tn"] == 2


def test_ground_truth_routes_are_registered_and_migration_is_non_destructive():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    app_source = (root / "services/incident-platform/ii_platform/api/app.py").read_text()
    migration = (root / "database/migrations/0013_ml_ground_truth_evaluation.sql").read_text()
    route = (root / "services/incident-platform/ii_platform/api/ml_ground_truth_routes.py").read_text()
    assert "app.include_router(ml_ground_truth_router)" in app_source
    assert "ml_ground_truth_controls" in migration
    assert "ml_ground_truth_evaluations" in migration
    assert "DROP TABLE" not in migration.upper()
    assert "RECOVERY_VERIFIED" in route
    assert "healthy_from" in route and "healthy_until" in route


def test_fault_end_timestamp_is_distinct_from_recovery_completion():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    fault = (root / "services/incident-platform/ii_platform/api/fault_routes.py").read_text()
    evaluation = (root / "services/incident-platform/ii_platform/detection/ground_truth_evaluation.py").read_text()
    migration = (root / "database/migrations/0014_fault_end_timestamp.sql").read_text()
    assert "fault_ended_at=COALESCE(fault_ended_at,now())" in fault
    assert "fault_ended_at AS window_until" in evaluation
    assert "fault_ended_at IS NOT NULL" in evaluation
    assert "ADD COLUMN IF NOT EXISTS fault_ended_at" in migration


def test_cluster_bootstrap_resamples_unique_window_clusters():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    source = (root / "services/incident-platform/ii_platform/detection/ground_truth_evaluation.py").read_text()
    assert 'grouped[(x["label"], x["window_id"])]' in source
    assert "2000 replicates" in source
    assert '"window_ids"' not in source


def test_window_split_keeps_each_experiment_entirely_in_one_partition():
    from ii_platform.detection.ground_truth_evaluation import _assign_window_splits
    samples = []
    for label, prefix, count in ((0, "control", 25), (1, "fault", 50)):
        for i in range(count):
            samples.append({"label": label, "window_id": f"{prefix}-{i}",
                            "observed_at": f"2026-11-{(i % 20) + 1:02d}T00:00:00+00:00"})
    counts = _assign_window_splits(samples)
    assert counts["development"]["normal_windows"] == 15
    assert counts["validation"]["normal_windows"] == 5
    assert counts["test"]["normal_windows"] == 5
    assert counts["development"]["faulty_windows"] == 30
    assert counts["validation"]["faulty_windows"] == 10
    assert counts["test"]["faulty_windows"] == 10
    by_window = {}
    for sample in samples:
        by_window.setdefault(sample["window_id"], set()).add(sample["dataset_split"])
    assert all(len(partitions) == 1 for partitions in by_window.values())


def test_training_split_is_chronological_70_15_15_and_requires_100_samples():
    from ii_platform.detection.isolation_forest import _chronological_split_counts, MIN_SERIES_SAMPLES
    assert MIN_SERIES_SAMPLES == 100
    assert _chronological_split_counts(100) == (70, 15, 15)
    assert _chronological_split_counts(200) == (140, 30, 30)
