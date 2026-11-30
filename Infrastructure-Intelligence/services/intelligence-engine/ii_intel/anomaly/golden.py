"""Deterministic controlled dataset -> golden ANOMALY_DETECTED event, produced by the REAL pipeline
(store -> baseline -> z-score -> engine -> event). No RNG: 40 samples alternating 110/130 (mean 120, std ~10.1),
then two samples at 185/186 (z ~ 6.4 -> severity 'high', matching the spec's illustrative example)."""
from __future__ import annotations
from datetime import datetime, timedelta, timezone

from ..telemetry import ServiceResolver, TelemetryStore
from .engine import AnomalyEngine
from .events import build_event

T0 = datetime(2026, 10, 3, 8, 0, 0, tzinfo=timezone.utc)
SERVICE, METRIC, LABELS = "ii-product-service", "request_latency_ms", {"route": "/products"}


def build_golden_event() -> dict:
    store = TelemetryStore(ServiceResolver({SERVICE}), clock=lambda: T0 + timedelta(days=1))
    values = [110.0 if i % 2 == 0 else 130.0 for i in range(40)] + [185.0, 186.0]
    ts = lambda i: (T0 + timedelta(seconds=15 * i)).isoformat()
    for i, v in enumerate(values):
        store.ingest_raw({"service_id": SERVICE, "metric": METRIC, "value": v, "unit": "ms", "timestamp": ts(i), "labels": LABELS, "source": "application"})
    eng, key = AnomalyEngine(store), store.series_keys()[0]
    last = None
    for i in range(len(values)):
        r = eng.evaluate_series(key, ts(i).replace("+00:00", "Z"))
        if r.anomaly:
            last = r.anomaly
    assert last is not None, "golden dataset must produce an anomaly"
    return build_event(last)
