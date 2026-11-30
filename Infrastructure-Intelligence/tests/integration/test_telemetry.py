"""Stage 2 - telemetry model, store semantics, evidence conversion."""
import json
from datetime import datetime, timedelta, timezone
import pytest
from ii_intel import contracts
from ii_intel.telemetry import ServiceResolver, TelemetryStore, metric_to_evidence, normalize_sample, PROVENANCE
from ii_intel.telemetry.models import TelemetryRejected, SOURCES

SVC, MET = "ii-product-service", "request_latency_ms"
T0 = datetime(2026, 10, 3, 8, 0, 0, tzinfo=timezone.utc)
iso = lambda s: (T0 + timedelta(seconds=s)).isoformat()


def raw(sec, value=120.0, metric=MET, svc=SVC, unit=None, labels=None, source="application"):
    r = {"service_id": svc, "metric": metric, "value": value, "timestamp": iso(sec), "labels": labels or {}, "source": source}
    if unit: r["unit"] = unit
    return r


@pytest.fixture
def store():
    return TelemetryStore(ServiceResolver({SVC, "ii-postgres", "ii-api-gateway"}), clock=lambda: T0 + timedelta(hours=1))


# ---------------------------------------------------------------- normal telemetry
def test_normal_telemetry_accepted_ordered_and_schema_valid(store):
    for i in range(30):
        assert store.ingest_raw(raw(i * 10, 120 + (i % 3))).status == "ACCEPTED"
    w = store.window(SVC, MET, iso(0), iso(300))
    assert w.quality == "OBSERVED" and len(w.points) == 30
    assert [p.timestamp for p in w.points] == sorted(p.timestamp for p in w.points)
    for p in w.points:
        contracts.validate("telemetry/metric.schema.json", p.to_dict())


def test_spec_example_roundtrip():
    m, _ = normalize_sample({"service_id": SVC, "metric": MET, "value": 850.0, "unit": "ms", "timestamp": "2026-10-03T08:00:00Z", "labels": {"route": "/products"}, "source": "application"})
    d = m.to_dict()
    assert (d["service_id"], d["value"], d["unit"], d["timestamp"], d["labels"]) == (SVC, 850.0, "ms", "2026-10-03T08:00:00Z", {"route": "/products"})
    contracts.validate("telemetry/metric.schema.json", d)


def test_window_is_half_open(store):
    for s in (0, 10, 20): store.ingest_raw(raw(s))
    assert [p.timestamp for p in store.window(SVC, MET, iso(0), iso(20)).points] == [iso(0).replace("+00:00", "Z"), iso(10).replace("+00:00", "Z")]


# ---------------------------------------------------------------- missing telemetry
def test_missing_telemetry_is_reported_as_missing_not_normal(store):
    assert store.window(SVC, MET, iso(0), iso(60)).quality == "MISSING"
    f = store.freshness(SVC, MET, iso(100), 15)
    assert f.state == "MISSING" and "has ever been received" in f.missing_evidence


def test_unknown_service_is_rejected_not_invented(store):
    r = store.ingest_raw(raw(0, svc="ii-ghost"))
    assert (r.status, r.code) == ("REJECTED", "UNKNOWN_SERVICE") and len(store) == 0


def test_alias_display_name_resolves_to_stable_service_id(store):
    assert store.ingest_raw(raw(0, svc="product-service")).status == "ACCEPTED"
    assert store.latest(SVC, MET).service_id == SVC


@pytest.mark.parametrize("field", ["metric", "value", "timestamp", "service_id"])
def test_missing_required_field_rejected(store, field):
    r = raw(0); r.pop(field)
    assert store.ingest_raw(r).code == "MISSING_FIELD"


# ---------------------------------------------------------------- duplicate telemetry
def test_exact_duplicate_is_idempotent(store):
    a, b = store.ingest_raw(raw(0, 120)), store.ingest_raw(raw(0, 120))
    assert (a.status, b.status) == ("ACCEPTED", "DUPLICATE") and a.metric_id == b.metric_id and len(store) == 1


def test_conflicting_duplicate_keeps_first_and_reports(store):
    store.ingest_raw(raw(0, 120)); r = store.ingest_raw(raw(0, 999))
    assert (r.status, r.code) == ("CONFLICT", "CONFLICTING_DUPLICATE")
    assert store.latest(SVC, MET).value == 120 and len(store) == 1 and store.rejections[-1] is r


def test_same_timestamp_different_labels_are_different_series(store):
    store.ingest_raw(raw(0, 1, labels={"route": "/a"})); store.ingest_raw(raw(0, 2, labels={"route": "/b"}))
    assert len(store) == 2 and len(store.series_keys()) == 2


def test_same_timestamp_different_source_are_different_series(store):
    store.ingest_raw(raw(0, 1, source="application")); r = store.ingest_raw(raw(0, 2, source="probe"))
    assert r.status == "ACCEPTED" and len(store) == 2


# ---------------------------------------------------------------- out-of-order telemetry
def test_out_of_order_arrival_is_stored_in_timestamp_order(store):
    for s in (10, 30, 20, 0): store.ingest_raw(raw(s))
    assert [p.timestamp for p in store.window(SVC, MET, iso(0), iso(100)).points] == [iso(s).replace("+00:00", "Z") for s in (0, 10, 20, 30)]


def test_late_arrival_flagged_beyond_tolerance_but_accepted(store):
    store.ingest_raw(raw(1000)); inside = store.ingest_raw(raw(950)); late = store.ingest_raw(raw(900))
    assert not inside.late and late.late and late.status == "ACCEPTED" and "LATE_ARRIVAL" in late.warnings


def test_beyond_retention_horizon_rejected(store):
    store.ingest_raw(raw(100000))
    r = store.ingest_raw(raw(0))
    assert (r.status, r.code) == ("REJECTED", "TOO_OLD")


def test_future_timestamp_accepted_but_flagged_for_clock_skew(store):
    r = store.ingest_raw(raw(3600 + 600))        # clock is T0+1h, sample is 10 min ahead
    assert r.status == "ACCEPTED" and "FUTURE_TIMESTAMP" in r.warnings


def test_retention_caps_points_per_series():
    st = TelemetryStore(ServiceResolver({SVC}))
    st.limits = {**st.limits, "max_points_per_series": 5}
    for s in range(20): st.ingest_raw(raw(s))
    assert len(st) == 5 and st.latest(SVC, MET).timestamp == iso(19).replace("+00:00", "Z")


# ---------------------------------------------------------------- stale telemetry
def test_freshness_fresh_stale_boundaries(store):
    store.ingest_raw(raw(0))
    assert store.freshness(SVC, MET, iso(45), 15).state == "FRESH"       # age == 3 intervals: not yet stale
    f = store.freshness(SVC, MET, iso(46), 15)
    assert f.state == "STALE" and f.age_seconds == 46 and "stale" in f.missing_evidence


def test_freshness_report_lists_missing_evidence(store):
    store.ingest_raw(raw(0))
    rep = store.freshness_report([{"service_id": SVC, "metric": MET, "expected_interval_s": 15},
                                  {"service_id": "ii-postgres", "metric": "connection_count", "expected_interval_s": 15}], iso(500))
    assert [r.state for r in rep] == ["STALE", "MISSING"] and all(r.missing_evidence for r in rep)


# ---------------------------------------------------------------- strict validation
@pytest.mark.parametrize("bad,code", [
    ({"value": float("nan")}, "INVALID_VALUE"), ({"value": float("inf")}, "INVALID_VALUE"), ({"value": True}, "INVALID_VALUE"),
    ({"value": "120"}, "INVALID_VALUE"), ({"value": -5}, "VALUE_OUT_OF_RANGE"), ({"unit": "kb"}, "UNIT_MISMATCH"),
    ({"metric": "Latency Ms"}, "INVALID_METRIC_NAME"), ({"timestamp": "yesterday"}, "INVALID_TIMESTAMP"),
    ({"source": "magic"}, "INVALID_SOURCE"), ({"labels": {"a": {"nested": 1}}}, "INVALID_LABELS"), ({"labels": {f"k{i}": 1 for i in range(9)}}, "INVALID_LABELS"),
])
def test_invalid_samples_rejected_with_specific_code(store, bad, code):
    r = store.ingest_raw({**raw(0), **bad})
    assert (r.status, r.code) == ("REJECTED", code) and len(store) == 0


def test_unit_conversion_seconds_to_ms_and_percent_to_ratio(store):
    store.ingest_raw(raw(0, 0.85, unit="s"))
    store.ingest_raw(raw(0, 12.5, metric="error_rate", unit="percent"))
    assert store.latest(SVC, MET).value == 850.0 and store.latest(SVC, "error_rate").value == pytest.approx(0.125)


def test_ratio_metric_out_of_range_rejected(store):
    assert store.ingest_raw(raw(0, 1.5, metric="error_rate")).code == "VALUE_OUT_OF_RANGE"


def test_unregistered_metric_needs_unit_and_is_flagged(store):
    assert store.ingest_raw(raw(0, 3, metric="cache_hit_ratio")).code == "UNIT_MISMATCH"
    r = store.ingest_raw(raw(0, 0.4, metric="cache_hit_ratio", unit="ratio"))
    assert r.status == "ACCEPTED" and "UNREGISTERED_METRIC" in r.warnings


# ---------------------------------------------------------------- provenance & evidence
def test_provenance_never_predicted():
    assert set(PROVENANCE) == set(SOURCES) and "predicted" not in PROVENANCE.values()
    assert PROVENANCE["simulation"] == "simulated" and PROVENANCE["probe"] == "observed"


def test_evidence_from_metric_is_schema_valid_deterministic_and_grounded(store):
    store.ingest_raw(raw(0, 850.0, labels={"route": "/products"}))
    m = store.latest(SVC, MET); ev = metric_to_evidence(m)
    contracts.validate("evidence/evidence.schema.json", ev)
    assert ev == metric_to_evidence(m) and ev["source_ref"] == m.metric_id and ev["provenance"] == "observed"
    assert "850" in ev["summary"] and SVC in ev["summary"] and ev["payload"] == m.to_dict()


def test_simulated_source_yields_simulated_evidence(store):
    store.ingest_raw(raw(0, 850.0, source="simulation"))
    assert metric_to_evidence(store.latest(SVC, MET))["provenance"] == "simulated"


# ---------------------------------------------------------------- persistence
def test_jsonl_roundtrip_and_replay_is_idempotent(store, tmp_path):
    for s in (20, 0, 10): store.ingest_raw(raw(s, 100 + s))
    assert store.dump_jsonl(tmp_path / "t.jsonl") == 3
    fresh = TelemetryStore(ServiceResolver({SVC}))
    assert fresh.load_jsonl(tmp_path / "t.jsonl") == {"ACCEPTED": 3}
    assert fresh.load_jsonl(tmp_path / "t.jsonl") == {"DUPLICATE": 3} and len(fresh) == 3
    assert [p.to_dict() for p in fresh.window(SVC, MET, iso(0), iso(100)).points] == [p.to_dict() for p in store.window(SVC, MET, iso(0), iso(100)).points]
