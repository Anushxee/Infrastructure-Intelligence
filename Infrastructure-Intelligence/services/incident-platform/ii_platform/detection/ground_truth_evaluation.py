"""Independent, service-window evaluation for the persisted Isolation Forest.

Labels are derived only from RECOVERY_VERIFIED Fault Lab runs and explicitly
approved healthy control windows. Evaluation is chronological and excludes
all observations covered by approved training baselines. One row per
service/minute avoids treating correlated metric samples as independent cases.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
import json
import math

MIN_PER_CLASS = 30  # minimum final-test service-minute samples per class
MIN_TEST_WINDOWS_PER_CLASS = 5
SPLIT_FRACTIONS = {"development": 0.60, "validation": 0.20, "test": 0.20}


def _iso(value):
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


def _minute(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    value = value.astimezone(timezone.utc).replace(second=0, microsecond=0)
    return value


def _safe_metrics(y_true, y_pred, scores):
    tp = sum(a == 1 and b == 1 for a, b in zip(y_true, y_pred))
    tn = sum(a == 0 and b == 0 for a, b in zip(y_true, y_pred))
    fp = sum(a == 0 and b == 1 for a, b in zip(y_true, y_pred))
    fn = sum(a == 1 and b == 0 for a, b in zip(y_true, y_pred))
    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / (tp + fn) if tp + fn else 0.0
    specificity = tn / (tn + fp) if tn + fp else 0.0
    accuracy = (tp + tn) / len(y_true) if y_true else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    balanced = (recall + specificity) / 2 if (tp + fn) and (tn + fp) else None
    roc_auc = pr_auc = None
    if len(set(y_true)) == 2:
        try:
            from sklearn.metrics import roc_auc_score, average_precision_score
            roc_auc = float(roc_auc_score(y_true, scores))
            pr_auc = float(average_precision_score(y_true, scores))
        except (ImportError, ValueError):
            pass
    return {
        "accuracy": accuracy, "precision": precision, "recall": recall, "f1": f1,
        "specificity": specificity, "balanced_accuracy": balanced,
        "roc_auc": roc_auc, "pr_auc": pr_auc,
    }, {"tn": tn, "fp": fp, "fn": fn, "tp": tp}



def _assign_window_splits(samples):
    """Assign whole independent windows chronologically within each class.

    No service-minute from one experiment/control window can cross partitions.
    The final test partition is the only partition used for headline metrics.
    """
    windows = defaultdict(list)
    for sample in samples:
        windows[(int(sample["label"]), str(sample["window_id"]))].append(sample)
    assignments = {}
    counts = {name: {"faulty_windows": 0, "normal_windows": 0,
                     "faulty_samples": 0, "normal_samples": 0}
              for name in SPLIT_FRACTIONS}
    for label in (0, 1):
        class_windows = []
        for (window_label, window_id), values in windows.items():
            if window_label == label:
                first = min(_minute(v["observed_at"]) for v in values)
                class_windows.append((first, window_id, values))
        class_windows.sort(key=lambda item: (item[0], item[1]))
        n = len(class_windows)
        dev_end = int(n * SPLIT_FRACTIONS["development"])
        val_end = dev_end + int(n * SPLIT_FRACTIONS["validation"])
        for index, (_, window_id, values) in enumerate(class_windows):
            split = "development" if index < dev_end else ("validation" if index < val_end else "test")
            assignments[(label, window_id)] = split
            key = "faulty" if label else "normal"
            counts[split][f"{key}_windows"] += 1
            counts[split][f"{key}_samples"] += len(values)
    for sample in samples:
        sample["dataset_split"] = assignments[(int(sample["label"]), str(sample["window_id"]))]
    return counts

def evaluate(conn, model_version: str, trained_at: str, actor: str):
    """Build a leakage-resistant service/minute test set and persist the report."""
    rows = conn.execute(
        """
        WITH fault_windows AS (
          SELECT run_id::text AS window_id,target_id AS service_id,started_at AS window_from,
                 fault_ended_at AS window_until,mode,'fault' AS kind
          FROM fault_injection_runs
          WHERE status='RECOVERY_VERIFIED' AND fault_ended_at IS NOT NULL
        ), control_windows AS (
          SELECT control_id::text AS window_id,service_id,healthy_from AS window_from,
                 healthy_until AS window_until,'healthy_control' AS mode,'control' AS kind
          FROM ml_ground_truth_controls WHERE status='APPROVED'
        ), windows AS (
          SELECT * FROM fault_windows UNION ALL SELECT * FROM control_windows
        ), eligible AS (
          SELECT p.metric_id,p.service_id,p.observed_at,p.classification,p.anomaly_score,
                 w.window_id,w.kind,w.mode,
                 date_trunc('minute',p.observed_at) AS bucket,
                 CASE WHEN w.kind='fault' THEN 1 ELSE 0 END AS label
          FROM ml_prediction_history p
          JOIN windows w ON w.service_id=p.service_id
             AND p.observed_at >= w.window_from AND p.observed_at <= w.window_until
          WHERE p.model_version=%s AND p.created_at >= %s
            AND NOT EXISTS (
              SELECT 1 FROM ml_healthy_baselines b
              WHERE b.status='APPROVED' AND b.service_id=p.service_id
                AND b.metric=(p.dimensions->>'metric')
                AND b.unit=COALESCE(p.dimensions->>'unit','')
                AND b.labels=COALESCE(p.dimensions->'labels','{}'::jsonb)
                AND b.source=COALESCE(p.dimensions->>'source','')
                AND p.observed_at BETWEEN b.healthy_from AND b.healthy_until
            )
        ), conflict_buckets AS (
          SELECT service_id,bucket FROM eligible GROUP BY service_id,bucket
          HAVING COUNT(DISTINCT label)>1
        ), clean AS (
          SELECT e.* FROM eligible e
          WHERE NOT EXISTS (SELECT 1 FROM conflict_buckets c
                            WHERE c.service_id=e.service_id AND c.bucket=e.bucket)
        )
        SELECT service_id,bucket,label,window_id,kind,mode,
               BOOL_OR(classification='Anomaly') AS predicted_fault,
               MAX(anomaly_score) AS anomaly_score,
               COUNT(*) AS metric_observations
        FROM clean
        GROUP BY service_id,bucket,label,window_id,kind,mode
        ORDER BY bucket,service_id,window_id
        """,
        (model_version, trained_at),
    ).fetchall()

    # A service/minute can overlap repeated intervals from same class. Keep a
    # single observation per service/minute; conflicting labels are excluded.
    buckets = {}
    for raw in rows:
        r = dict(raw)
        key = (r["service_id"], _minute(r["bucket"]))
        current = buckets.get(key)
        if current and current["label"] != int(r["label"]):
            # Any contradictory label for this service-minute invalidates it.
            buckets.pop(key, None)
            continue
        if key not in buckets:
            # Deterministic single-cluster ownership prevents one minute from
            # being resampled as part of multiple overlapping windows.
            buckets[key] = {
                "service_id": r["service_id"], "observed_at": _iso(r["bucket"]),
                "label": int(r["label"]), "predicted": int(bool(r["predicted_fault"])),
                "score": float(r["anomaly_score"]), "window_id": str(r["window_id"]),
                "modes": {r["mode"]}, "metric_observations": int(r["metric_observations"]),
            }
        else:
            b = buckets[key]
            # Keep the first (stable SQL order) window as the cluster owner.
            # Combine prediction evidence, but do not duplicate cluster membership.
            b["predicted"] = max(b["predicted"], int(bool(r["predicted_fault"])))
            b["score"] = max(b["score"], float(r["anomaly_score"]))
            b["modes"].add(r["mode"])
            b["metric_observations"] += int(r["metric_observations"])

    samples = list(buckets.values())
    split_counts = _assign_window_splits(samples)
    development_samples = [x for x in samples if x["dataset_split"] == "development"]
    validation_samples = [x for x in samples if x["dataset_split"] == "validation"]
    test_samples = [x for x in samples if x["dataset_split"] == "test"]
    # Headline metrics are calculated only on previously unseen test windows.
    y = [x["label"] for x in test_samples]
    pred = [x["predicted"] for x in test_samples]
    scores = [x["score"] for x in test_samples]
    positives, negatives = sum(y), len(y) - sum(y)
    test_windows = {
        "faulty": len({x["window_id"] for x in test_samples if x["label"] == 1}),
        "normal": len({x["window_id"] for x in test_samples if x["label"] == 0}),
    }
    enough = (positives >= MIN_PER_CLASS and negatives >= MIN_PER_CLASS
              and test_windows["faulty"] >= MIN_TEST_WINDOWS_PER_CLASS
              and test_windows["normal"] >= MIN_TEST_WINDOWS_PER_CLASS)
    metrics, matrix = _safe_metrics(y, pred, scores) if enough else ({}, {})
    windows_by_class = {
        "faulty": len({x["window_id"] for x in samples if x["label"] == 1}),
        "normal": len({x["window_id"] for x in samples if x["label"] == 0}),
    }
    unlabelled_predictions = conn.execute(
        """
        SELECT COUNT(*) AS n FROM ml_prediction_history p
        WHERE p.model_version=%s AND p.created_at >= %s
          AND NOT EXISTS (
            SELECT 1 FROM fault_injection_runs f
            WHERE f.status='RECOVERY_VERIFIED' AND f.fault_ended_at IS NOT NULL
              AND f.target_id=p.service_id
              AND p.observed_at BETWEEN f.started_at AND f.fault_ended_at
          )
          AND NOT EXISTS (
            SELECT 1 FROM ml_ground_truth_controls c
            WHERE c.status='APPROVED' AND c.service_id=p.service_id
              AND p.observed_at BETWEEN c.healthy_from AND c.healthy_until
          )
        """, (model_version, trained_at)
    ).fetchone()["n"]
    per_mode = {}
    for mode in sorted({m for x in test_samples if x["label"] == 1 for m in x["modes"]}):
        mode_services = {x["service_id"] for x in test_samples if x["label"] == 1 and mode in x["modes"]}
        subset = [x for x in test_samples if x["service_id"] in mode_services
                  and (x["label"] == 0 or mode in x["modes"])]
        sy = [x["label"] for x in subset]
        sp = [x["predicted"] for x in subset]
        ss = [x["score"] for x in subset]
        sm, sc = _safe_metrics(sy, sp, ss) if len(set(sy)) == 2 else ({}, {})
        per_mode[mode] = {"samples": len(subset), "fault_samples": sum(sy),
                          "normal_samples": len(sy)-sum(sy), "metrics": sm,
                          "confusion_matrix": sc}

    report = {
        "status": "ready" if enough else "insufficient_data",
        "model_version": model_version,
        "evaluation_method": "service-level, whole-window chronological 60/20/20 development/validation/final-test split; headline metrics use final test only",
        "sample_count": len(test_samples), "positive_count": positives, "negative_count": negatives,
        "total_labelled_sample_count": len(samples),
        "dataset_splits": {"strategy": "chronological_by_independent_window_within_class",
                           "development_fraction": 0.60, "validation_fraction": 0.20,
                           "test_fraction": 0.20, "counts": split_counts,
                           "headline_metrics_partition": "test_only"},
        "unlabelled_predictions": int(unlabelled_predictions),
        "duplicate_window_rows_collapsed": max(0, len(rows) - len(samples)),
        "independent_windows": windows_by_class,
        "minimum_per_class": MIN_PER_CLASS,
        "minimum_test_windows_per_class": MIN_TEST_WINDOWS_PER_CLASS,
        "test_independent_windows": test_windows,
        "metrics": metrics, "confusion_matrix": matrix,
        "per_fault_mode": per_mode,
        "label_policy": "faulty=RECOVERY_VERIFIED Fault Lab interval; normal=approved healthy control interval; all other observations unlabelled",
        "leakage_policy": "predictions must be created after model training; approved training-baseline windows excluded",
        "threshold_policy": "Use the persisted Isolation Forest estimator.predict decision rule fitted during training; no threshold or contamination tuning is performed against labelled evaluation data.",
        "limitations": [
            "Service-level labels are not metric-level ground truth.",
            "A service/minute is the evaluation unit; adjacent minutes may remain temporally correlated.",
            "Development and validation windows are excluded from headline metrics; only final test windows are scored.",
            "At least five independent fault and five independent healthy control windows must land in the final test partition.",
            "Confidence intervals are withheld until a sufficiently large independent experiment set is available.",
            "Only completed recovery-verified fault runs with a recorded physical fault_ended_at and approved healthy control windows contribute labels.",
            "Historical fault runs without fault_ended_at are excluded because their true deactivation time cannot be reconstructed.",
            "Each service-minute is assigned to one deterministic experiment/control cluster for cluster bootstrap."
        ],
        "evaluated_at": datetime.now(timezone.utc).isoformat(),
    }
    if enough:
        # Cluster bootstrap by experiment/control window. Report intervals only
        # when at least five independent windows exist in each class.
        if test_windows["faulty"] >= MIN_TEST_WINDOWS_PER_CLASS and test_windows["normal"] >= MIN_TEST_WINDOWS_PER_CLASS:
            try:
                import random
                grouped = defaultdict(list)
                for x in test_samples:
                    grouped[(x["label"], x["window_id"])].append(x)
                groups = {0: [], 1: []}
                for (label, _window_id), values in grouped.items():
                    groups[label].append(values)
                rng = random.Random(20261120)
                draws = []
                for _ in range(2000):
                    chosen = []
                    for label in (0, 1):
                        pool = groups[label]
                        for _j in range(len(pool)):
                            chosen.extend(rng.choice(pool))
                    if len({x["label"] for x in chosen}) < 2:
                        continue
                    mm, _ = _safe_metrics([x["label"] for x in chosen],
                                          [x["predicted"] for x in chosen],
                                          [x["score"] for x in chosen])
                    if mm:
                        draws.append(mm)
                ci = {}
                for metric in ("accuracy", "precision", "recall", "f1", "specificity", "balanced_accuracy", "roc_auc", "pr_auc"):
                    vals = sorted(x[metric] for x in draws if x.get(metric) is not None)
                    if vals:
                        ci[metric] = {"lower_95": vals[int(.025 * (len(vals)-1))],
                                      "upper_95": vals[int(.975 * (len(vals)-1))]}
                report["confidence_intervals"] = ci
                report["bootstrap_replicates"] = len(draws)
                report["bootstrap_method"] = "stratified cluster bootstrap; resample whole independent fault/control windows within class; 2000 replicates"
                report["bootstrap_seed"] = 20261120
            except Exception:
                report["confidence_intervals"] = None
        else:
            report["confidence_intervals"] = None
            report["confidence_interval_note"] = "At least five independent fault runs and five independent control windows must be present in the held-out test partition."
    saved = conn.execute(
        "INSERT INTO ml_ground_truth_evaluations(model_version,evaluation_method,sample_count,positive_count,negative_count,metrics,confusion_matrix,provenance,evaluated_by) "
        "VALUES (%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s::jsonb,%s) RETURNING evaluation_id,evaluated_at",
        (model_version, report["evaluation_method"], len(test_samples), positives, negatives,
         json.dumps(metrics), json.dumps(matrix),
         json.dumps({"independent_windows": windows_by_class, "label_policy": report["label_policy"],
                     "leakage_policy": report["leakage_policy"],
                     "threshold_policy": report["threshold_policy"],
                     "bootstrap_method": report.get("bootstrap_method"),
                     "bootstrap_replicates": report.get("bootstrap_replicates"),
                     "dataset_splits": report.get("dataset_splits"),
                     "test_independent_windows": report.get("test_independent_windows"),
                     "status": report.get("status"),
                     "per_fault_mode": report.get("per_fault_mode"),
                     "limitations": report.get("limitations"),
                     "confidence_intervals": report.get("confidence_intervals"),
                     "confidence_interval_note": report.get("confidence_interval_note"),
                     "bootstrap_replicates": report.get("bootstrap_replicates"),
                     "bootstrap_method": report.get("bootstrap_method")}), actor),
    ).fetchone()
    report["evaluation_id"] = str(saved["evaluation_id"])
    report["evaluated_at"] = _iso(saved["evaluated_at"])
    return report
