"""Quality, temporal validation and persistence checks for the Isolation Forest workspace."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import uuid

from ii_platform.detection import isolation_forest as ml


class FakeConnection:
    def __init__(self, rows):
        self.rows = rows
        self.watermarks = {}
        self.predictions = set()
        self.last_query = ""
        self.last_params = ()
        self.returned_row = None
        self.result_rows = rows
        self.approved_baselines = []

    def execute(self, query, params=()):
        self.last_query, self.last_params = query, params
        self.returned_row = None
        normalized = " ".join(query.lower().split())
        if normalized.startswith("select baseline_id,series_identity,service_id,metric,unit,labels,source,healthy_from,healthy_until,approved_by,approved_at,rationale,provenance from ml_healthy_baselines"):
            self.result_rows = self.approved_baselines
        elif normalized.startswith("with eligible as materialized"):
            self.result_rows = self.rows
        if normalized.startswith("select last_observed_at,last_metric_id from ml_inference_watermarks"):

            self.returned_row = self.watermarks.get(params[0])
        elif normalized.startswith("select 1 from ml_prediction_history"):
            identity, metric_id, version = params
            self.returned_row = {"exists": True} if (identity, str(metric_id), version) in self.predictions else None
        elif "insert into ml_prediction_history" in normalized:
            identity, metric_id = params[0], str(params[1])
            prediction_key = (identity, metric_id, params[3])
            if prediction_key not in self.predictions:
                self.predictions.add(prediction_key)
                self.returned_row = {"metric_id": metric_id}
        elif "insert into ml_inference_watermarks" in normalized:
            identity, observed_at, metric_id, version = params
            previous = self.watermarks.get(identity)
            if previous is None or observed_at >= previous["last_observed_at"]:
                self.watermarks[identity] = {"last_observed_at": observed_at,
                                             "last_metric_id": metric_id, "model_version": version}
        return self

    def fetchall(self):
        return self.result_rows

    def fetchone(self):
        return self.returned_row


def telemetry_rows(count=40):
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    rows = []
    for i in range(count):
        value = 35 + (i % 9) * 1.7
        if i in (count - 3, count - 2):
            value *= 2.5
        rows.append({
            "metric_id": str(uuid.uuid4()), "service_id": "demo-service",
            "metric": "cpu_utilization", "value": value, "unit": "percent",
            "observed_at": start + timedelta(seconds=30 * i), "source": "application", "labels": {},
        })
    return rows


def approve_all_rows(conn):
    grouped = {}
    for row in conn.rows:
        identity = ml._series_identity(row["service_id"], row["metric"], row.get("unit"), row.get("labels"), row.get("source"))
        stamp = ml._parse_timestamp(row["observed_at"])
        if identity not in grouped:
            grouped[identity] = [stamp, stamp]
        else:
            grouped[identity][0] = min(grouped[identity][0], stamp)
            grouped[identity][1] = max(grouped[identity][1], stamp)
    conn.approved_baselines = [{"series_identity": identity, "healthy_from": bounds[0], "healthy_until": bounds[1]}
                               for identity, bounds in grouped.items()]


def test_feature_engineering_is_causal_not_future_looking():
    points = [(None, 10.0), (None, 12.0), (None, 11.0)]
    original = ml._features(points)
    with_future = ml._features(points + [(None, 9000.0)])
    assert original[0] == with_future[0]
    assert original[1] == with_future[1]
    assert original[2] == with_future[2]


def test_quality_counts_duplicates_nonfinite_and_bad_timestamps(monkeypatch, tmp_path):
    rows = telemetry_rows()
    rows.append({**rows[2], "metric_id": str(uuid.uuid4())})
    rows.append({**rows[3], "metric_id": str(uuid.uuid4()), "value": float("inf")})
    rows.append({**rows[4], "metric_id": str(uuid.uuid4()), "observed_at": "not-a-time"})
    rows.append({**rows[5], "metric_id": str(uuid.uuid4()), "value": None})
    observations, features, _keys, quality = ml._load_observations(FakeConnection(rows), 5000)
    report = ml._quality_report(observations, features, quality)
    assert report["duplicate_observations"] == 1
    assert report["invalid_values"] == 1
    assert report["invalid_timestamps"] == 1
    assert report["missing_source_values"] == 1
    assert report["records_rejected"] == 4
    assert report["feature_statistics"]["value"]["missing_percent"] == 0
    assert report["imputed_values"] == 0


def test_training_and_inference_persist_version_and_temporal_diagnostics(monkeypatch, tmp_path):
    monkeypatch.setenv("II_MODEL_DIR", str(tmp_path))
    conn = FakeConnection(telemetry_rows(120))
    approve_all_rows(conn)
    trained = ml.train(conn)
    assert trained["status"] == "trained"
    assert trained["series_count"] == 1
    assert trained["evaluation_observations"] >= 1
    assert trained["validation_status"] == "warning"  # unsupervised; no labels
    assert (tmp_path / "isolation_forest.joblib").is_file()
    assert (tmp_path / f"isolation_forest-{trained['version']}.joblib").is_file()
    evaluation = next(iter(trained["evaluations"].values()))
    assert evaluation["method"].startswith("chronological")
    assert "supervised_metrics" in evaluation
    # Training history must not be re-reported as fresh inference. Append new
    # observations after model creation and verify only those are scored.
    fresh_start = datetime.now(timezone.utc) + timedelta(seconds=1)
    for i in range(5):
        conn.rows.append({
            "metric_id": str(uuid.uuid4()), "service_id": "demo-service",
            "metric": "cpu_utilization", "value": 90.0 + i, "unit": "percent",
            "observed_at": fresh_start + timedelta(seconds=30 * i), "source": "application",
        })
    detected = ml.detect(conn)
    assert detected["status"] == "ok"
    assert detected["observations_analyzed"] == 5
    assert detected["skipped_observations"]["historical_training_window"] == 120
    assert detected["anomaly_count"] + detected["normal_count"] == 5
    assert detected["drift"]["note"].startswith("Per-dimensional-series feature-distribution drift")
    assert len(conn.predictions) == 5
    repeated = ml.detect(conn)
    assert repeated["status"] == "no_new_observations"
    assert repeated["observations_analyzed"] == 0
    assert len(conn.predictions) == 5

    # A late-arriving observation can sort before the persisted high-water
    # mark. It must still be processed when it is beyond the training boundary
    # and absent from the prediction ledger.
    conn.rows.append({
        "metric_id": str(uuid.uuid4()), "service_id": "demo-service",
        "metric": "cpu_utilization", "value": 77.0, "unit": "percent",
        "observed_at": fresh_start + timedelta(seconds=45), "source": "application",
    })
    late = ml.detect(conn)
    assert late["status"] == "ok"
    assert late["observations_analyzed"] == 1
    assert late["skipped_observations"]["late_arrival_candidates"] == 1
    assert late["skipped_observations"]["late_arrivals_processed"] == 1


def test_insufficient_data_does_not_create_model(monkeypatch, tmp_path):
    monkeypatch.setenv("II_MODEL_DIR", str(tmp_path))
    result = ml.train(FakeConnection(telemetry_rows(8)))
    assert result["status"] == "insufficient_data"
    assert not result["model_trained"]
    assert not (tmp_path / "isolation_forest.joblib").exists()



def test_constant_and_near_constant_features_are_not_used():
    rows = [{"value": 10.0, "delta": 0.0, "rolling_mean": 10.0 + i * 1e-12,
             "rolling_std": 0.0} for i in range(20)]
    _matrix, columns = ml._prepare_matrix(rows)
    assert "value" not in columns
    assert "delta" not in columns
    assert "rolling_std" not in columns
    assert "rolling_mean" not in columns


def test_identity_stable_when_sibling_appears_or_disappears():
    base = ml._series_identity("svc", "cpu", "percent", {"host": "a"}, "application")
    sibling = ml._series_identity("svc", "cpu", "percent", {"host": "b"}, "application")
    assert base != sibling
    assert base == ml._series_identity("svc", "cpu", "percent", {"host": "a"}, "application")


def test_identity_canonicalizes_label_order_and_missing_labels():
    assert ml._series_identity("svc", "cpu", "percent", {"a": 1, "b": 2}, "application") == \
           ml._series_identity("svc", "cpu", "percent", {"b": 2, "a": 1}, "application")
    assert ml._series_identity("svc", "cpu", "percent", None, "application") == \
           ml._series_identity("svc", "cpu", "percent", {}, "application")


def test_identity_separates_every_dimension():
    base = ml._series_identity("svc", "cpu", "percent", {"host": "a"}, "application")
    variants = [
        ml._series_identity("svc2", "cpu", "percent", {"host": "a"}, "application"),
        ml._series_identity("svc", "memory", "percent", {"host": "a"}, "application"),
        ml._series_identity("svc", "cpu", "ratio", {"host": "a"}, "application"),
        ml._series_identity("svc", "cpu", "percent", {"host": "b"}, "application"),
        ml._series_identity("svc", "cpu", "percent", {"host": "a"}, "infrastructure"),
    ]
    assert all(value != base for value in variants)
    assert len(set(variants + [base])) == 6


def test_observation_loader_keeps_same_timestamp_for_distinct_dimensions():
    rows = telemetry_rows(15)
    rows[1] = {**rows[1], "labels": {"host": "node-b"}}
    observations, _features, keys, _quality = ml._load_observations(FakeConnection(rows), 5000)
    assert len(observations) == 15
    assert len(set(keys)) == 2


def test_drift_references_are_independent_per_dimensional_series():
    observations = [
        {"service_id": "svc", "metric": "cpu", "unit": "percent", "labels": {"host": "a"}, "source": "application"},
        {"service_id": "svc", "metric": "cpu", "unit": "percent", "labels": {"host": "b"}, "source": "application"},
    ]
    keys = [ml._series_identity("svc", "cpu", "percent", {"host": "a"}, "application"),
            ml._series_identity("svc", "cpu", "percent", {"host": "b"}, "application")]
    features = [{"value": 10., "delta": 1., "rolling_mean": 10., "rolling_std": 1.},
                {"value": 100., "delta": 10., "rolling_mean": 100., "rolling_std": 10.}]
    metadata = {"feature_reference_by_series": {keys[0]: {"value": {"median": 10., "iqr": 1.}}}}
    report = ml._drift_report(observations, features, keys, metadata)
    assert keys[1] in report["missing_reference_series"]
    assert report["status"] == "missing_reference"


def test_training_persists_separate_models_and_drift_refs_for_siblings(monkeypatch, tmp_path):
    monkeypatch.setenv("II_MODEL_DIR", str(tmp_path))
    rows = telemetry_rows(120)
    sibling_rows = []
    for row in rows:
        sibling_rows.append({**row, "metric_id": str(uuid.uuid4()),
                             "value": float(row["value"]) + 50.0,
                             "labels": {"host": "node-b"}})
        row["labels"] = {"host": "node-a"}
    conn = FakeConnection(rows + sibling_rows)
    approve_all_rows(conn)
    trained = ml.train(conn)
    assert trained["status"] == "trained"
    assert trained["series_count"] == 2
    keys = list(trained["series"].keys())
    assert len(set(keys)) == 2
    assert set(trained["feature_reference_by_series"].keys()) == set(keys)
    assert {trained["series"][key]["labels"]["host"] for key in keys} == {"node-a", "node-b"}


def test_holdout_only_variation_cannot_select_evaluation_feature():
    rows = [{"observed_at": datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(minutes=i)}
            for i in range(100)]
    features = []
    for i in range(100):
        # `value` varies in training; `delta` is constant in training and only
        # starts varying in the held-out validation/test partitions.
        features.append({"value": float(i % 7), "delta": 0.0 if i < 70 else float(i - 69),
                         "rolling_mean": 5.0, "rolling_std": 0.0})
    result = ml._evaluate_series(rows, features)
    assert result["status"] == "diagnostic_only"
    assert "value" in result["features_used"]
    assert "delta" not in result["features_used"]


def test_observation_query_uses_fair_per_series_round_robin_budget():
    class CapturingConnection(FakeConnection):
        def execute(self, query, params):
            self.query, self.params = query, params
            return self
    conn = CapturingConnection([])
    ml._load_observations(conn, 123)
    normalized = " ".join(conn.query.lower().split())
    assert "row_number() over (partition by service_id,metric" in normalized
    assert "dense_rank() over" in normalized
    assert "extract(epoch from now()) / 300" in normalized
    assert "mod(series_rank_id" in normalized
    assert "where fair_rank <= %s" in normalized
    assert "not exists (select 1 from ml_prediction_history" in normalized
    assert "with eligible as materialized" in normalized
    # True round-robin is ordered by per-series observation rank FIRST,
    # then by the rotated series position. Reversing these terms groups all
    # observations from one series and reintroduces volume bias.
    assert "row_number() over (order by series_rank, mod(series_rank_id" in normalized
    assert "from series_ordered cross join series_total" in normalized
    assert conn.params == (None, None, False, 123)


def test_production_sampling_ctes_are_well_formed_and_round_robin():
    query = " ".join(ml._observation_sampling_query().lower().split())
    # Each CTE body has one SELECT; this catches the malformed duplicate SELECT
    # that previously made the production query invalid PostgreSQL.
    rotated = query.split("rotated as (", 1)[1].split(") select metric_id", 1)[0]
    assert rotated.count("select ") == 1
    assert rotated.startswith(" select series_ordered.*,series_total.series_count,")
    order_by = rotated.split("row_number() over (order by", 1)[1].split(") as fair_rank", 1)[0]
    assert order_by.strip().startswith("series_rank,")
    assert "mod(series_rank_id" in order_by
    assert "cross join series_total" in rotated


def test_ml_inference_migration_defines_durable_ledger_and_watermarks():
    from pathlib import Path
    migration = Path(__file__).resolve().parents[2] / "database" / "migrations" / "0010_ml_inference_history.sql"
    sql = migration.read_text().lower()
    assert "create table ml_inference_watermarks" in sql
    assert "create table ml_prediction_history" in sql
    assert "primary key (series_identity, metric_id, model_version)" in sql
    assert "references telemetry_samples(metric_id)" in sql


def test_composite_cursor_processes_same_timestamp_batches_deterministically():
    stamp = datetime(2026, 5, 1, tzinfo=timezone.utc)
    ids = [f"00000000-0000-0000-0000-{i:012d}" for i in range(1, 8)]
    boundary_at, boundary_id = stamp, ids[2]
    eligible = [metric_id for metric_id in ids
                if ml._cursor_after(stamp, metric_id, boundary_at, boundary_id)]
    assert eligible == ids[3:]
    # A batch ending at the third ID advances the tuple cursor, not timestamp alone.
    first_batch = eligible[:2]
    next_cursor = (stamp, first_batch[-1])
    second_batch = [metric_id for metric_id in ids
                    if ml._cursor_after(stamp, metric_id, next_cursor[0], next_cursor[1])]
    assert second_batch == ids[5:]
    assert not ml._cursor_after(stamp, ids[4], next_cursor[0], next_cursor[1])


def test_composite_cursor_handles_out_of_order_arrivals_and_training_boundary():
    boundary = datetime(2026, 5, 1, tzinfo=timezone.utc)
    later = boundary + timedelta(minutes=1)
    # A late-arriving post-boundary observation can be older than the current
    # watermark and is still distinguishable by its own metric ID/ledger entry.
    watermark_at, watermark_id = later, "00000000-0000-0000-0000-000000000090"
    late_at, late_id = boundary + timedelta(seconds=30), "00000000-0000-0000-0000-000000000050"
    assert ml._cursor_after(late_at, late_id, boundary, "00000000-0000-0000-0000-000000000010")
    assert not ml._cursor_after(boundary, "00000000-0000-0000-0000-000000000010",
                                boundary, "00000000-0000-0000-0000-000000000010")
    assert ml._cursor_after(later, "00000000-0000-0000-0000-000000000091",
                            watermark_at, watermark_id) is True


def test_rotating_sampling_policy_covers_more_series_than_limit():
    series = [f"series-{i:03d}" for i in range(17)]
    limit = 5
    windows = [ml._rotating_series_order(series, window)[:limit] for window in range(17)]
    represented = set().union(*map(set, windows))
    assert len(represented) == 17
    assert all(len(window) == limit for window in windows)
    assert windows[0] != windows[1]


def test_rotating_sampling_policy_is_stable_within_window_and_handles_churn():
    initial = [f"series-{i}" for i in range(8)]
    assert ml._rotating_series_order(initial, 3) == ml._rotating_series_order(initial, 3)
    with_new = initial + ["series-new"]
    assert "series-new" in ml._rotating_series_order(with_new, 8)
    without_one = [item for item in initial if item != "series-2"]
    assert "series-2" not in ml._rotating_series_order(without_one, 8)
    assert len(ml._rotating_series_order(without_one, 8)) == 7


def test_rotating_sampling_policy_represents_high_and_low_volume_series_equally():
    # The policy ranks series, not row volume: one high-volume series cannot
    # occupy every slot before lower-volume series receive a turn.
    volumes = {"high-volume": 10000, "low-a": 3, "low-b": 1, "low-c": 2,
               "low-d": 1, "low-e": 4, "low-f": 2}
    selected = set()
    for window in range(7):
        selected.update(ml._rotating_series_order(list(volumes), window)[:1])
    assert selected == set(volumes)


def test_training_refuses_unapproved_telemetry_as_healthy_baseline(monkeypatch, tmp_path):
    monkeypatch.setenv("II_MODEL_DIR", str(tmp_path))
    conn = FakeConnection(telemetry_rows(30))
    result = ml.train(conn)
    assert result["status"] == "insufficient_data"
    assert result["training_observations"] == 0
    assert "approved healthy baseline windows" in result["message"]
    assert not (tmp_path / "isolation_forest.joblib").exists()


def test_training_uses_only_approved_baseline_window(monkeypatch, tmp_path):
    monkeypatch.setenv("II_MODEL_DIR", str(tmp_path))
    rows = telemetry_rows(120)
    conn = FakeConnection(rows)
    approve_all_rows(conn)
    # Restrict approval to 30 observations: below the enforced 100-row
    # per-series minimum, so the system must refuse to fit a model.
    conn.approved_baselines[0]["healthy_until"] = rows[29]["observed_at"]
    trained = ml.train(conn)
    assert trained["status"] == "insufficient_data"
    assert trained["model_trained"] is False
    assert trained["minimum_samples"] == 100
    assert trained["data_quality"]["outside_approved_healthy_baseline"] == 90
