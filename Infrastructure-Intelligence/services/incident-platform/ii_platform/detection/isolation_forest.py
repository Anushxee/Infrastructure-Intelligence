"""Defensible Isolation Forest lifecycle for persisted observed telemetry.

Design notes:
* Telemetry is grouped by a stable five-dimensional identity: service, metric, unit,
  canonical labels and source. Distinct dimensional series never share a model or drift baseline.
* Rolling features are causal (current and past samples only).
* Each series is chronologically split before evaluation. The holdout is never
  used to fit preprocessing or the evaluation estimator.
* Isolation Forest is unsupervised: without labels we report diagnostics, not
  accuracy/precision/recall/F1.
* Invalid records are rejected and counted; missing engineered values are
  median-imputed using training-only statistics.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
import uuid
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from statistics import median
from typing import Any

FEATURES = ("value", "delta", "rolling_mean", "rolling_std")
MIN_SERIES_SAMPLES = 100  # minimum per series for a 70/15/15 chronological split
DEFAULT_CONTAMINATION = 0.01
CONTAMINATION_SENSITIVITY = (0.03, 0.05, 0.10)


def _model_dir() -> Path:
    return Path(os.environ.get("II_MODEL_DIR", str(Path.home() / ".local" / "share" / "ii" / "models")))


def _model_path() -> Path:
    return _model_dir() / "isolation_forest.joblib"


def _iso(value: Any) -> str:
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


def _atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except Exception:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def read_metadata() -> dict:
    try:
        value = json.loads((_model_dir() / "metadata.json").read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _parse_timestamp(value):
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _features(points):
    """Causal rolling features; each row uses only itself and earlier samples."""
    result = []
    for i, (_, value) in enumerate(points):
        previous = points[i - 1][1] if i else value
        window = [item[1] for item in points[max(0, i - 4):i + 1]]
        mean = sum(window) / len(window)
        std = (sum((item - mean) ** 2 for item in window) / len(window)) ** 0.5
        result.append({"value": value, "delta": value - previous,
                       "rolling_mean": mean, "rolling_std": std})
    return result


def _canonical_labels(labels: Any) -> dict:
    """Normalize JSONB labels to a deterministic JSON-compatible object."""
    if labels is None or labels == "":
        return {}
    if isinstance(labels, str):
        try:
            labels = json.loads(labels)
        except (TypeError, ValueError):
            return {"_invalid_labels": str(labels)}
    if not isinstance(labels, dict):
        return {"_invalid_labels": str(labels)}
    return {str(k): labels[k] for k in sorted(labels, key=lambda x: str(x))}


def _series_identity(service: Any, metric: Any, unit: Any, labels: Any, source: Any) -> str:
    dimensions = {
        "service_id": str(service or ""), "metric": str(metric or ""),
        "unit": str(unit or ""), "labels": _canonical_labels(labels),
        "source": str(source or ""),
    }
    encoded = json.dumps(dimensions, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _cursor_tuple(observed_at: Any, metric_id: Any):
    """Comparable, deterministic cursor for observations sharing timestamps."""
    ts = _parse_timestamp(observed_at)
    if ts is None or metric_id is None:
        return None
    return (ts, str(metric_id))


def _cursor_after(observed_at: Any, metric_id: Any, boundary_at: Any, boundary_id: Any) -> bool:
    current = _cursor_tuple(observed_at, metric_id)
    boundary = _cursor_tuple(boundary_at, boundary_id)
    return current is not None and (boundary is None or current > boundary)


def _rotating_series_order(series_keys, window_index: int):
    """Pure policy helper: deterministic within a window, rotates across windows."""
    keys = sorted(set(series_keys))
    if not keys:
        return []
    offset = int(window_index) % len(keys)
    return keys[offset:] + keys[:offset]


def _series_display_name(dimensions: dict) -> str:
    return json.dumps(dimensions, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _observation_sampling_query(baseline_only: bool = False):
    """Return the PostgreSQL query used by both training and inference.

    The global budget is allocated in true round-robin order: first the newest
    observation from each dimensional series, then the second-newest from each
    series, and so on. The starting series rotates every five-minute window.
    This prevents a high-volume series from consuming the whole budget and
    prevents a fixed lexical prefix from being selected forever.
    """
    return (
        "WITH eligible AS MATERIALIZED ( "
        " SELECT t.metric_id,t.service_id,t.metric,t.value,t.unit,t.observed_at,t.source,t.labels "
        " FROM telemetry_samples t WHERE t.source IS DISTINCT FROM 'simulation' "
        " AND (%s::text IS NULL OR NOT EXISTS (SELECT 1 FROM ml_prediction_history p "
        " WHERE p.metric_id=t.metric_id AND p.model_version=%s)) "
        " AND (%s = false OR EXISTS (SELECT 1 FROM ml_healthy_baselines b WHERE b.status='APPROVED' "
        " AND b.service_id=t.service_id AND b.metric=t.metric AND b.unit=COALESCE(t.unit,'') "
        " AND b.labels=COALESCE(t.labels,'{}'::jsonb) AND b.source=COALESCE(t.source,'') "
        " AND t.observed_at BETWEEN b.healthy_from AND b.healthy_until)) "
        "), series_ordered AS ( "
        " SELECT eligible.*, "
        " ROW_NUMBER() OVER (PARTITION BY service_id,metric,COALESCE(unit,''), "
        " COALESCE(labels,'{}'::jsonb),COALESCE(source,'') "
        " ORDER BY observed_at DESC,metric_id DESC) AS series_rank, "
        " DENSE_RANK() OVER (ORDER BY service_id,metric,COALESCE(unit,''), "
        " COALESCE(labels,'{}'::jsonb)::text,COALESCE(source,'')) AS series_rank_id "
        " FROM eligible "
        "), series_total AS ( "
        " SELECT COUNT(*) AS series_count FROM ( "
        " SELECT DISTINCT service_id,metric,COALESCE(unit,''), "
        " COALESCE(labels,'{}'::jsonb)::text,COALESCE(source,'') FROM eligible "
        " ) dimensions "
        "), rotated AS ( "
        " SELECT series_ordered.*,series_total.series_count, "
        " ROW_NUMBER() OVER (ORDER BY series_rank, "
        " MOD(series_rank_id - 1 - MOD(FLOOR(EXTRACT(EPOCH FROM now()) / 300)::bigint, "
        " GREATEST(series_count,1)) + series_count, GREATEST(series_count,1)), "
        " metric_id) AS fair_rank "
        " FROM series_ordered CROSS JOIN series_total "
        ") "
        "SELECT metric_id,service_id,metric,value,unit,observed_at,source,labels "
        "FROM rotated WHERE fair_rank <= %s ORDER BY observed_at DESC,metric_id DESC"
    )


def _load_observations(conn, limit: int, unprocessed_model_version: str | None = None, *, baseline_only: bool = False):
    # The SQL itself implements fair round-robin selection. Do not replace this
    # with a Python-only policy helper: training and inference must use the
    # exact same database selection behavior.
    query = _observation_sampling_query(baseline_only=baseline_only)
    rows = conn.execute(
        query,
        (unprocessed_model_version, unprocessed_model_version, bool(baseline_only), max(1, int(limit))),
    ).fetchall()
    rows = list(reversed(rows))
    approved_windows = {}
    baseline_provenance = []
    if baseline_only:
        candidate_identities = sorted({
            _series_identity(row.get("service_id"), row.get("metric"), row.get("unit"),
                             _canonical_labels(row.get("labels")), row.get("source"))
            for row in rows if row.get("service_id") and row.get("metric")
        })
        approved = conn.execute(
            "SELECT baseline_id,series_identity,service_id,metric,unit,labels,source,healthy_from,healthy_until,approved_by,approved_at,rationale,provenance "
            "FROM ml_healthy_baselines WHERE status='APPROVED' AND series_identity = ANY(%s) ORDER BY approved_at DESC",
            (candidate_identities,),
        ).fetchall()
        for baseline in approved:
            approved_windows.setdefault(baseline["series_identity"], []).append(
                (_parse_timestamp(baseline["healthy_from"]), _parse_timestamp(baseline["healthy_until"]))
            )
            baseline_provenance.append({
                "baseline_id": str(baseline.get("baseline_id", "")),
                "series_identity": baseline["series_identity"],
                "dimensions": {"service_id": baseline.get("service_id"), "metric": baseline.get("metric"),
                               "unit": baseline.get("unit") or "", "labels": baseline.get("labels") or {},
                               "source": baseline.get("source") or ""},
                "healthy_from": _iso(baseline["healthy_from"]),
                "healthy_until": _iso(baseline["healthy_until"]),
                "approved_by": baseline.get("approved_by"),
                "approved_at": _iso(baseline["approved_at"]) if baseline.get("approved_at") else None,
                "rationale": baseline.get("rationale"),
                "provenance": baseline.get("provenance") or {},
            })

    counts = Counter()
    seen = {}
    rejected = []
    for raw in rows:
        row = dict(raw)
        ts = _parse_timestamp(row.get("observed_at"))
        if ts is None:
            counts["invalid_timestamp"] += 1
            continue
        if row.get("value") is None:
            counts["missing_source_values"] += 1
            continue
        try:
            value = float(row.get("value"))
        except (TypeError, ValueError):
            counts["invalid_type"] += 1
            continue
        if not math.isfinite(value):
            counts["non_finite_value"] += 1
            continue
        service, metric = row.get("service_id"), row.get("metric")
        if not service or not metric:
            counts["missing_identity"] += 1
            continue
        labels = _canonical_labels(row.get("labels"))
        identity = _series_identity(service, metric, row.get("unit"), labels, row.get("source"))
        if baseline_only:
            windows = approved_windows.get(identity, ())
            if not any(start is not None and end is not None and start <= ts <= end for start, end in windows):
                counts["outside_approved_healthy_baseline"] += 1
                continue
        key = (identity, ts.isoformat())
        # The schema's metric_id is unique; this second key catches duplicate
        # observations with different IDs for the same service/metric/time.
        if key in seen:
            counts["duplicate_observations"] += 1
            continue
        seen[key] = (row, value, ts)

    grouped = defaultdict(list)
    for (identity, _), (row, value, ts) in seen.items():
        grouped[identity].append((row, value, ts))
    observations, feature_rows, series_keys = [], [], []
    for identity, points in sorted(grouped.items()):
        points.sort(key=lambda x: x[2])
        engineered = _features([(r, v) for r, v, _ in points])
        previous_ts = None
        intervals = []
        for (row, value, ts), feats in zip(points, engineered):
            if previous_ts is not None:
                gap = (ts - previous_ts).total_seconds()
                if gap > 0:
                    intervals.append(gap)
            previous_ts = ts
            labels = _canonical_labels(row.get("labels"))
            observations.append({
                "metric_id": str(row.get("metric_id")), "service_id": str(row.get("service_id")),
                "metric": str(row.get("metric")), "value": value, "unit": row.get("unit"),
                "labels": labels, "source": row.get("source"),
                "series_identity": identity, "observed_at": ts.isoformat(),
            })
            feature_rows.append(feats)
            series_keys.append(identity)
        if intervals:
            typical = median(intervals)
            if typical > 0 and any(gap > max(typical * 3, typical + 300) for gap in intervals):
                counts["telemetry_gaps_detected"] += 1

    return observations, feature_rows, series_keys, {
        "records_read": len(rows), "records_accepted": len(observations),
        "records_rejected": sum(v for k, v in counts.items() if k != "telemetry_gaps_detected"),
        "duplicate_observations": counts["duplicate_observations"],
        "invalid_values": counts["non_finite_value"],
        "invalid_types": counts["invalid_type"],
        "missing_source_values": counts["missing_source_values"],
        "invalid_timestamps": counts["invalid_timestamp"],
        "missing_identity": counts["missing_identity"],
        "series_with_telemetry_gaps": counts["telemetry_gaps_detected"],
        "simulation_records_excluded": "source = simulation (excluded in SQL)",
        "healthy_baseline_policy": "approved durable windows only" if baseline_only else "not applied (inference only)",
        "outside_approved_healthy_baseline": counts["outside_approved_healthy_baseline"],
        "approved_baseline_windows": baseline_provenance,
    }


def _quality_report(observations, feature_rows, rejected):
    per_feature = {}
    for name in FEATURES:
        values = [row.get(name) for row in feature_rows]
        missing = sum(v is None or not math.isfinite(float(v)) for v in values)
        valid = [float(v) for v in values if v is not None and math.isfinite(float(v))]
        unique = len(set(valid))
        mean = sum(valid) / len(valid) if valid else None
        variance = sum((v - mean) ** 2 for v in valid) / len(valid) if valid else 0
        sd = variance ** 0.5
        skew = None
        if len(valid) >= 3 and sd > 0:
            skew = sum(((v - mean) / sd) ** 3 for v in valid) / len(valid)
        q1 = _quantile(valid, .25)
        q3 = _quantile(valid, .75)
        iqr = (q3 - q1) if q1 is not None and q3 is not None else None
        outliers = sum(v < q1 - 1.5 * iqr or v > q3 + 1.5 * iqr for v in valid) if iqr else 0
        per_feature[name] = {
            "missing_count": missing,
            "missing_percent": round(100 * missing / max(1, len(values)), 2),
            "valid_count": len(valid), "unique_values": unique,
            "constant_or_near_constant": unique <= 1 or (sd < 1e-9),
            "mean": round(mean, 6) if mean is not None else None,
            "std": round(sd, 6), "skewness": round(skew, 4) if skew is not None else None,
            "iqr_outlier_count": outliers,
            "outlier_policy": "retained; Isolation Forest is intended to identify unusual observations",
        }
    return {
        **rejected, "feature_statistics": per_feature,
        "imputed_values": 0,
        "imputation_policy": "No engineered feature values are expected to be missing; invalid source rows are rejected, not zero-filled.",
        "duplicate_policy": "Deduplicate by complete five-dimensional series identity and normalized timestamp; first ordered record retained.",
    }


def _quantile(values, q):
    if not values:
        return None
    vals = sorted(values)
    pos = (len(vals) - 1) * q
    lo, hi = int(pos), min(int(pos) + 1, len(vals) - 1)
    return vals[lo] + (vals[hi] - vals[lo]) * (pos - lo)


def _model_class():
    try:
        from sklearn.ensemble import IsolationForest
        return IsolationForest
    except ImportError as exc:
        raise RuntimeError("Isolation Forest dependencies are missing; install scikit-learn and joblib") from exc


def _prepare_matrix(rows, columns=None):
    import numpy as np
    if columns is None:
        columns = []
        for name in FEATURES:
            values = [float(r[name]) for r in rows if r.get(name) is not None and math.isfinite(float(r[name]))]
            if len(set(values)) <= 1:
                continue
            avg = sum(values) / len(values)
            sd = (sum((v - avg) ** 2 for v in values) / len(values)) ** 0.5
            if sd > max(1e-12, abs(avg) * 1e-9):
                columns.append(name)
    if not columns:
        return None, []
    matrix = np.asarray([[float(row[name]) if row.get(name) is not None else np.nan
                          for name in columns] for row in rows], dtype=float)
    # Imputation statistics are learned by caller from training split only.
    return matrix, columns


def _fit_imputer(X_train):
    import numpy as np
    medians = []
    for col in range(X_train.shape[1]):
        valid = X_train[:, col][np.isfinite(X_train[:, col])]
        medians.append(float(np.median(valid)) if len(valid) else 0.0)
    return medians


def _apply_imputer(X, medians):
    import numpy as np
    X = np.asarray(X, dtype=float).copy()
    for col, value in enumerate(medians):
        bad = ~np.isfinite(X[:, col])
        X[bad, col] = value
    return X


def _params(sample_count):
    return {
        "n_estimators": 150,
        "max_samples": min(256, sample_count),
        "contamination": DEFAULT_CONTAMINATION,
        "max_features": 1.0,
        "bootstrap": False,
        "random_state": 42,
        "n_jobs": -1,
    }


def _chronological_split_counts(n):
    """Return deterministic 70/15/15 counts; never shuffle time-series rows."""
    train_n = int(n * 0.70)
    validation_n = int(n * 0.15)
    test_n = n - train_n - validation_n
    return train_n, validation_n, test_n


def _evaluate_series(rows, feature_rows):
    """Train-only feature fitting plus chronological validation and untouched test diagnostics."""
    import numpy as np
    IsolationForest = _model_class()
    n = len(rows)
    train_n, validation_n, test_n = _chronological_split_counts(n)
    if n < MIN_SERIES_SAMPLES or min(train_n, validation_n, test_n) < 10:
        return {"status": "insufficient_data", "reason": f"At least {MIN_SERIES_SAMPLES} observations per series are required for a meaningful chronological 70/15/15 split.",
                "training_count": train_n, "validation_count": validation_n, "test_count": test_n}

    train_rows = feature_rows[:train_n]
    validation_rows = feature_rows[train_n:train_n + validation_n]
    test_rows = feature_rows[train_n + validation_n:]
    X_train, cols = _prepare_matrix(train_rows)
    if X_train is None:
        feature_variation = {}
        for name in FEATURES:
            vals = [float(row[name]) for row in train_rows
                    if row.get(name) is not None and math.isfinite(float(row[name]))]
            feature_variation[name] = {"unique_values": len(set(vals)),
                                       "status": "constant_or_missing" if len(set(vals)) <= 1 else "available"}
        return {"status": "not_evaluated", "reason": "No varying engineered features are available in the training partition; validation/test data are not used for feature selection.", "features_used": [], "feature_variation": feature_variation}

    X_validation, _ = _prepare_matrix(validation_rows, cols)
    X_test, _ = _prepare_matrix(test_rows, cols)
    medians = _fit_imputer(X_train)
    X_train = _apply_imputer(X_train, medians)
    X_validation = _apply_imputer(X_validation, medians)
    X_test = _apply_imputer(X_test, medians)
    params = _params(len(X_train))
    estimator = IsolationForest(**params).fit(X_train)

    def diagnostics(matrix):
        predictions = estimator.predict(matrix)
        scores = -estimator.score_samples(matrix)
        return {"count": int(len(matrix)), "flagged_count": int((predictions == -1).sum()),
                "flagged_percent": round(100 * int((predictions == -1).sum()) / max(1, len(matrix)), 2),
                "score_min": round(float(np.min(scores)), 6),
                "score_median": round(float(np.median(scores)), 6),
                "score_max": round(float(np.max(scores)), 6)}

    validation = diagnostics(X_validation)
    test = diagnostics(X_test)
    stability = []
    for seed in (7, 21, 42):
        m = IsolationForest(**{**params, "random_state": seed}).fit(X_train)
        stability.append(m.predict(X_test) == -1)
    agreements = [float(np.mean(stability[i] == stability[j]))
                  for i in range(len(stability)) for j in range(i + 1, len(stability))]
    return {
        "status": "diagnostic_only",
        "method": "chronological 70/15/15 split per five-dimensional series identity",
        "training_count": train_n, "validation_count": validation_n, "test_count": test_n,
        "features_used": cols,
        "validation_diagnostics": validation,
        "test_diagnostics": test,
        "holdout_flagged_count": test["flagged_count"],
        "holdout_flagged_percent": test["flagged_percent"],
        "holdout_score_min": test["score_min"],
        "holdout_score_median": test["score_median"],
        "holdout_score_max": test["score_max"],
        "random_seed_stability": round(float(np.mean(agreements)), 4) if agreements else None,
        "seed_stability_method": "pairwise agreement on untouched test partition across random_state 7, 21 and 42",
        "supervised_metrics": "not applicable: no ground-truth anomaly labels available",
        "limitations": ["Unsupervised diagnostics are not accuracy/precision/recall.",
                        "Validation and test partitions are not used for feature selection, imputation, or model fitting."]
    }


def _drift_report(observations, feature_rows, series_keys, metadata):
    current = {}
    training = metadata.get("feature_reference_by_series", {})
    grouped = defaultdict(list)
    dimensions_by_key = {}
    for key, row, obs in zip(series_keys, feature_rows, observations):
        grouped[key].append(row)
        dimensions_by_key[key] = {"service_id": obs.get("service_id"), "metric": obs.get("metric"),
                                  "unit": obs.get("unit") or "", "labels": obs.get("labels") or {},
                                  "source": obs.get("source") or ""}
    warnings, missing_references = [], []
    for key, rows in grouped.items():
        series_name = key
        ref_features = training.get(series_name, {})
        if not ref_features:
            missing_references.append(series_name)
        current_features = {}
        for name in FEATURES:
            vals = [float(row[name]) for row in rows if row.get(name) is not None and math.isfinite(float(row[name]))]
            if not vals:
                continue
            cur = {"median": _quantile(vals, .5), "q25": _quantile(vals, .25), "q75": _quantile(vals, .75)}
            ref = ref_features.get(name)
            if ref:
                scale = max(float(ref.get("iqr") or 0), 1e-9)
                shift = abs(cur["median"] - float(ref["median"])) / scale
                cur["median_shift_in_training_iqr"] = round(shift, 4)
                if shift > 2:
                    warnings.append(f"{series_name} / {name}: current median shifted more than 2 training IQRs")
            current_features[name] = cur
        current[series_name] = {"dimensions": dimensions_by_key[key], "features": current_features}
    status = "warning" if warnings else ("missing_reference" if missing_references else ("not_available" if not training else "no_large_shift_detected"))
    return {"status": status, "warnings": warnings, "missing_reference_series": missing_references,
            "current_distribution_by_series": current,
            "note": "Per-dimensional-series feature-distribution drift indicator only; insufficient or missing reference data is not interpreted as no drift and this is not anomaly detection or model-performance degradation."}



def train(conn, limit: int = 40000):
    import numpy as np
    import joblib
    IsolationForest = _model_class()
    observations, feature_rows, series_keys, rejected = _load_observations(conn, limit, baseline_only=True)
    quality = _quality_report(observations, feature_rows, rejected)
    if len(observations) < MIN_SERIES_SAMPLES:
        return {"status": "insufficient_data", "model_trained": False,
                "training_observations": len(observations), "minimum_samples": MIN_SERIES_SAMPLES,
                "data_quality": quality, "validation_status": "insufficient_data",
                "message": f"At least {MIN_SERIES_SAMPLES} observations inside explicitly approved healthy baseline windows are required. Approve a verified window through /api/ml/baselines before training."}

    grouped = defaultdict(list)
    for i, key in enumerate(series_keys):
        grouped[key].append(i)
    models, series_meta, evaluations, training_cursors = {}, {}, {}, {}
    training_total = evaluation_total = 0
    all_feature_rows = []
    for key, indexes in grouped.items():
        if len(indexes) < MIN_SERIES_SAMPLES:
            continue
        rows = [observations[i] for i in indexes]
        feats = [feature_rows[i] for i in indexes]
        evaluation = _evaluate_series(rows, feats)
        if evaluation.get("status") != "diagnostic_only":
            evaluations[key] = {**evaluation, "series_identity": key}
            continue
        evaluation["series_identity"] = key
        evaluation["dimensions"] = {"service_id": rows[0]["service_id"], "metric": rows[0]["metric"],
                                     "unit": rows[0].get("unit") or "", "labels": rows[0].get("labels") or {},
                                     "source": rows[0].get("source") or ""}
        evaluations[key] = evaluation
        train_n, validation_n, test_n = _chronological_split_counts(len(feats))
        # Strict holdout policy: the persisted production estimator is fitted
        # only on the training partition. Validation/test remain unseen.
        X_train, cols = _prepare_matrix(feats[:train_n])
        if X_train is None or len(X_train) < 2:
            continue
        medians = _fit_imputer(X_train)
        X_final = _apply_imputer(X_train, medians)
        params = _params(len(X_final))
        model = IsolationForest(**params).fit(X_final)
        model_key = key
        dimensions = {"service_id": rows[0]["service_id"], "metric": rows[0]["metric"],
                      "unit": rows[0].get("unit") or "", "labels": rows[0].get("labels") or {},
                      "source": rows[0].get("source") or ""}
        models[model_key] = {"estimator": model, "features": cols, "imputer_medians": medians,
                             "series_identity": model_key, "dimensions": dimensions,
                             "feature_schema_version": 1}
        series_meta[model_key] = {**dimensions, "series_identity": model_key,
                                  "training_count": train_n, "validation_count": validation_n,
                                  "test_count": test_n, "features": cols, "params": params,
                                  "feature_schema_version": 1}
        # Advance inference beyond the complete approved baseline window so
        # held-out baseline rows are not later reintroduced as fresh predictions.
        cursor_candidates = [_cursor_tuple(row.get("observed_at"), row.get("metric_id")) for row in rows]
        cursor_candidates = [value for value in cursor_candidates if value is not None]
        if cursor_candidates:
            max_cursor = max(cursor_candidates)
            training_cursors[model_key] = {
                "observed_at": max_cursor[0].isoformat(), "metric_id": max_cursor[1]
            }
        training_total += train_n
        all_feature_rows.extend(feats[:train_n])
    if not models:
        return {"status": "insufficient_data", "model_trained": False,
                "training_observations": len(observations), "data_quality": quality,
                "validation_status": "insufficient_data",
                "message": "No service/metric series had enough varying observations to fit a defensible model."}

    model_dir = _model_dir()
    model_dir.mkdir(parents=True, exist_ok=True)
    version = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
    trained_at = datetime.now(timezone.utc).isoformat()
    artifact = {"version": version, "trained_at": trained_at, "models": models, "series": series_meta,
                "training_cursors": training_cursors,
                "dataset_split": {"strategy": "chronological_per_series", "train_fraction": 0.70,
                                  "validation_fraction": 0.15, "test_fraction": 0.15,
                                  "minimum_observations_per_series": MIN_SERIES_SAMPLES,
                                  "fit_scope": "training partition only"}}
    versioned_path = model_dir / f"isolation_forest-{version}.joblib"
    temporary_path = model_dir / f".{version}.tmp"
    joblib.dump(artifact, temporary_path)
    temporary_path.replace(versioned_path)
    # Keep a stable latest pointer for existing deployment tooling.
    latest_tmp = model_dir / ".isolation_forest.latest.tmp"
    joblib.dump(artifact, latest_tmp)
    latest_tmp.replace(_model_path())
    feature_reference_by_series = {}
    for key, indexes in grouped.items():
        series_name = key
        if series_name not in models:
            continue
        train_n, _, _ = _chronological_split_counts(len(indexes))
        train_indexes = indexes[:train_n]
        refs = {}
        for name in FEATURES:
            vals = [float(feature_rows[i][name]) for i in train_indexes
                    if feature_rows[i].get(name) is not None and math.isfinite(float(feature_rows[i][name]))]
            if vals:
                q1, q3 = _quantile(vals, .25), _quantile(vals, .75)
                refs[name] = {"median": _quantile(vals, .5), "iqr": max((q3-q1), 1e-9)}
        feature_reference_by_series[series_name] = refs
    validation_total = sum(v.get("validation_count", 0) for v in evaluations.values())
    test_total = sum(v.get("test_count", 0) for v in evaluations.values())
    evaluation_total = validation_total + test_total
    now = trained_at
    metadata = {
        "model": "Isolation Forest", "model_trained": True, "version": version,
        "trained_at": now, "last_inference_at": None,
        "training_observations": training_total, "evaluation_observations": evaluation_total,
        "validation_observations": validation_total, "test_observations": test_total,
        "features": list(FEATURES), "series_count": len(models),
        "series": series_meta, "evaluations": evaluations,
        "hyperparameters": {"n_estimators": 150, "max_samples": "min(256, per-series training count)",
                            "contamination": DEFAULT_CONTAMINATION, "max_features": 1.0,
                            "bootstrap": False, "random_state": 42,
                            "rationale": "Per-dimensional-series models isolate service, metric, unit, labels and source; contamination=0.01 sets the Isolation Forest training decision threshold and is not a measured anomaly prevalence."},
        "data_quality": quality, "feature_reference_by_series": feature_reference_by_series,
        "validation_status": (
            "diagnostic_only" if any(v.get("status") == "diagnostic_only" for v in evaluations.values())
            else "not_evaluated"
        ),
        "validation_summary": {
            "series_evaluated": sum(v.get("status") == "diagnostic_only" for v in evaluations.values()),
            "series_not_evaluated": sum(v.get("status") == "not_evaluated" for v in evaluations.values()),
            "interpretation": "Unsupervised validation/test diagnostics only; these are not labelled performance metrics.",
            "training_observations": training_total,
            "validation_observations": validation_total,
            "test_observations": test_total,
            "split": "chronological 70/15/15; estimator fit only on training observations"
        },
        "training_data_scope": "Only the chronological training partition of telemetry inside explicitly approved, durable healthy-baseline windows. Approval actor, rationale, provenance and time bounds are stored in ml_healthy_baselines; unapproved telemetry is excluded.",
        "healthy_baseline_provenance": quality.get("approved_baseline_windows", []),
        "validation_note": "Chronological unsupervised diagnostics completed where feature variation and sample counts allowed; no ground-truth labels were available, so supervised performance is not validated.",
        "evaluation_method": "Chronological 70/15/15 train/validation/test per five-dimensional series; production estimator, feature selection and imputation fit on training partition only; validation/test remain held out.",
        "dataset_split": {"strategy": "chronological_per_series", "train_fraction": 0.70,
                          "validation_fraction": 0.15, "test_fraction": 0.15,
                          "minimum_observations_per_series": MIN_SERIES_SAMPLES,
                          "fit_scope": "training partition only"},
        "healthy_baseline_policy": "approved durable windows only",
        "limitations": ["No labelled ground truth; supervised metrics are unavailable.",
                        "Outliers are retained and scored, not silently removed.",
                        "Feature drift is a heuristic and does not prove performance degradation.",
                        "Per-series models with fewer than 100 approved healthy observations are excluded to preserve train/validation/test partitions."],
    }
    _atomic_write_json(_model_dir() / "metadata.json", metadata)
    return {"status": "trained", **metadata, "model_artifact": str(_model_path()),
            "versioned_model_artifact": str(versioned_path)}


def detect(conn, limit: int = 5000):
    import numpy as np
    import joblib
    if not _model_path().is_file():
        return {"status": "model_not_trained", "model_trained": False, "results": [],
                "message": "Train the Isolation Forest model before running detection."}
    try:
        artifact = joblib.load(_model_path())
    except Exception as exc:
        return {"status": "model_load_failed", "model_trained": False, "results": [],
                "message": f"Persisted model could not be loaded: {type(exc).__name__}"}
    observations, feature_rows, series_keys, rejected = _load_observations(
        conn, limit, unprocessed_model_version=artifact.get("version"))
    quality = _quality_report(observations, feature_rows, rejected)
    if not observations:
        return {"status": "no_new_observations", "model_trained": True, "observations_analyzed": 0,
                "anomaly_count": 0, "normal_count": 0, "results": [], "data_quality": quality,
                "message": "No unprocessed post-training observations are available for this model version; the durable prediction ledger is authoritative."}
    results, skipped = [], Counter()
    # Score only telemetry observed after this model version was trained. The
    # feature vectors are still engineered from the complete ordered history,
    # so the first fresh point retains its causal context without re-scoring
    # the training window as if it were new evidence.
    trained_at = _parse_timestamp(artifact.get("trained_at") or read_metadata().get("trained_at"))
    if trained_at is None:
        skipped["model_training_timestamp_missing"] += len(observations)
        return {"status": "model_metadata_invalid", "model_trained": True, "results": [],
                "observations_analyzed": 0, "anomaly_count": 0, "normal_count": 0,
                "skipped_observations": dict(skipped),
                "message": "The persisted model has no valid training timestamp; refusing to report historical telemetry as fresh inference."}
    # Durable per-series watermarks prevent duplicate inference after retries,
    # process restarts, and model retraining. A transaction-scoped advisory lock
    # serializes workers for each dimensional series; the prediction ledger's
    # unique key is the final idempotency guard.
    # The training boundary is a per-series composite cursor. The persistent
    # prediction ledger, not a timestamp-only watermark, determines whether an
    # observation has already been processed. This also admits late-arriving
    # post-boundary observations older than the current watermark.
    fresh_indexes = list(range(len(observations)))
    grouped_indices = defaultdict(list)
    for i in fresh_indexes:
        grouped_indices[series_keys[i]].append(i)
    results = []
    for key, indexes in grouped_indices.items():
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))", (key,))
        watermark_row = conn.execute(
            "SELECT last_observed_at,last_metric_id FROM ml_inference_watermarks WHERE series_identity=%s",
            (key,),
        ).fetchone()
        watermark_at = watermark_row["last_observed_at"] if watermark_row else None
        watermark_id = watermark_row["last_metric_id"] if watermark_row else None
        watermark_cursor = _cursor_tuple(watermark_at, watermark_id) if watermark_row else None
        training_cursor = artifact.get("training_cursors", {}).get(key, {})
        eligible = []
        for i in indexes:
            obs = observations[i]
            if not _cursor_after(obs.get("observed_at"), obs.get("metric_id"),
                                 training_cursor.get("observed_at"), training_cursor.get("metric_id")):
                skipped["historical_training_window"] += 1
                continue
            already = conn.execute(
                "SELECT 1 FROM ml_prediction_history WHERE series_identity=%s AND metric_id=%s AND model_version=%s",
                (key, obs["metric_id"], artifact.get("version")),
            ).fetchone()
            if already:
                skipped["already_processed"] += 1
                continue
            # The ledger is the idempotency authority. The watermark is a
            # monotonic high-water mark, not an eligibility filter, because
            # late-arriving observations may legitimately sort before it.
            current_cursor = _cursor_tuple(obs.get("observed_at"), obs.get("metric_id"))
            if watermark_cursor is not None and current_cursor is not None and current_cursor <= watermark_cursor:
                skipped["late_arrival_candidates"] += 1
            eligible.append(i)
        if not eligible:
            continue
        bundle = artifact.get("models", {}).get(key)
        if not bundle:
            # Legacy service::metric artifacts lack unit/labels/source identity.
            # Permit only an unambiguous single current dimensional series and
            # matching legacy metadata; never guess among siblings.
            row = observations[eligible[0]]
            sibling_count = len({candidate for candidate in set(series_keys)
                                  if any(obs.get("series_identity") == candidate
                                         and obs.get("service_id") == row.get("service_id")
                                         and obs.get("metric") == row.get("metric")
                                         for obs in observations)})
            legacy_key = f"{row.get('service_id')}::{row.get('metric')}"
            legacy_meta = artifact.get("series", {}).get(legacy_key, {})
            if sibling_count == 1 and legacy_meta.get("service_id") == row.get("service_id") and legacy_meta.get("metric") == row.get("metric"):
                bundle = artifact.get("models", {}).get(legacy_key)
            if not bundle:
                skipped["unmodelled_or_ambiguous_legacy_series"] += len(eligible)
                continue
        cols = bundle["features"]
        X, _ = _prepare_matrix([feature_rows[i] for i in eligible], cols)
        X = _apply_imputer(X, bundle["imputer_medians"])
        estimator = bundle["estimator"]
        predicted = estimator.predict(X)
        scores = -estimator.score_samples(X)
        for idx, label, score in zip(eligible, predicted, scores):
            obs = observations[idx]
            classification = "Anomaly" if int(label) == -1 else "Normal"
            score_value = round(float(score), 6)
            dimensions = {"service_id": obs.get("service_id"), "metric": obs.get("metric"),
                          "unit": obs.get("unit") or "", "labels": obs.get("labels") or {},
                          "source": obs.get("source") or ""}
            inserted = conn.execute(
                "INSERT INTO ml_prediction_history "
                "(series_identity,metric_id,observed_at,model_version,classification,anomaly_score,dimensions,features) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb) "
                "ON CONFLICT (series_identity,metric_id,model_version) DO NOTHING RETURNING metric_id",
                (key, obs["metric_id"], obs["observed_at"], artifact.get("version"), classification,
                 score_value, json.dumps(dimensions, sort_keys=True),
                 json.dumps({name: feature_rows[idx].get(name) for name in cols}, sort_keys=True)),
            ).fetchone()
            conn.execute(
                "INSERT INTO ml_inference_watermarks(series_identity,last_observed_at,last_metric_id,model_version) "
                "VALUES (%s,%s,%s,%s) ON CONFLICT(series_identity) DO UPDATE SET "
                "last_observed_at=CASE WHEN (EXCLUDED.last_observed_at,EXCLUDED.last_metric_id) > "
                "(ml_inference_watermarks.last_observed_at,ml_inference_watermarks.last_metric_id) "
                "THEN EXCLUDED.last_observed_at ELSE ml_inference_watermarks.last_observed_at END, "
                "last_metric_id=CASE WHEN (EXCLUDED.last_observed_at,EXCLUDED.last_metric_id) > "
                "(ml_inference_watermarks.last_observed_at,ml_inference_watermarks.last_metric_id) "
                "THEN EXCLUDED.last_metric_id ELSE ml_inference_watermarks.last_metric_id END, "
                "model_version=EXCLUDED.model_version,updated_at=now()",
                (key, obs["observed_at"], obs["metric_id"], artifact.get("version")),
            )
            if inserted:
                current_cursor = _cursor_tuple(obs.get("observed_at"), obs.get("metric_id"))
                if watermark_cursor is not None and current_cursor is not None and current_cursor <= watermark_cursor:
                    skipped["late_arrivals_processed"] += 1
                results.append({**obs, "classification": classification,
                                "anomaly_score": score_value, "model_version": artifact.get("version")})
            else:
                skipped["duplicate_prediction"] += 1
    if not results:
        metadata = read_metadata()
        return {"status": "no_new_observations", "model_trained": True, **metadata,
                "observations_analyzed": 0, "anomaly_count": 0, "normal_count": 0,
                "results": [], "data_quality": quality, "skipped_observations": dict(skipped),
                "message": "No unprocessed observations newer than the persisted per-series watermarks are available."}
    results.sort(key=lambda item: item["anomaly_score"], reverse=True)
    anomaly_count = sum(x["classification"] == "Anomaly" for x in results)
    metadata = read_metadata()
    now = datetime.now(timezone.utc).isoformat()
    drift = _drift_report(observations, feature_rows, series_keys, metadata)
    metadata.update({"last_inference_at": now, "last_anomaly_count": anomaly_count,
                     "last_observations_analyzed": len(results),
                     "last_inference_fresh_only": True})
    _atomic_write_json(_model_dir() / "metadata.json", metadata)
    return {"status": "ok", "model_trained": True, **metadata,
            "observations_analyzed": len(results), "fresh_observations_available": len(fresh_indexes),
            "anomaly_count": anomaly_count,
            "normal_count": len(results)-anomaly_count,
            "anomaly_percent": round(100*anomaly_count/max(1,len(results)), 2),
            "results": results, "data_quality": quality, "drift": drift,
            "skipped_observations": dict(skipped),
            "evaluation_note": "Only observations newer than the persisted model training timestamp are scored. No ground-truth labels supplied; do not interpret anomaly rate as accuracy."}


def analyze(conn, limit: int = 40000):
    trained = train(conn, limit)
    if trained.get("status") != "trained":
        return {**trained, "observations_analyzed": 0, "anomaly_count": 0, "normal_count": 0, "results": []}
    return detect(conn, limit)


def status_report(conn):
    """Cheap status/data-quality summary without loading or retraining a model."""
    observations, features, _, rejected = _load_observations(conn, 5000)
    return {"observed_samples": len(observations),
            "data_quality": _quality_report(observations, features, rejected),
            "minimum_samples": MIN_SERIES_SAMPLES}
