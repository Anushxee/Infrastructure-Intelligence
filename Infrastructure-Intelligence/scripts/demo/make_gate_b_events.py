#!/usr/bin/env python3
"""Generate the Gate B event sequence from the REAL pipeline (telemetry -> z-score detector -> correlator) and write it as JSON.
Controlled data: product-service and order-service latency step 120ms -> 850ms on the REAL recorded Nimbus topology (re-timestamped)."""
import json, sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
ROOT = Path(__file__).resolve().parents[2]
for p in ("shared/python", "services/intelligence-engine"):
    sys.path.insert(0, str(ROOT / p))
from ii_intel.anomaly import AnomalyEngine
from ii_intel.correlation import Correlator, correlate_and_emit
from ii_intel.telemetry import ServiceResolver, TelemetryStore
from ii_intel.topology import TopologyGraph, normalize_snapshot

T0 = datetime(2026, 10, 3, 8, 0, 0, tzinfo=timezone.utc); ts = lambda i: (T0 + timedelta(seconds=15 * i)).isoformat().replace("+00:00", "Z")
raw = json.loads((ROOT / "tests/fixtures/recorded_mvp/snapshots/topology_20260906_192430.json").read_text()); raw["generated_at"] = "2026-10-03T08:00:00Z"
g = TopologyGraph(900); g.update(normalize_snapshot(raw))
store = TelemetryStore(ServiceResolver(g.services), clock=lambda: T0 + timedelta(days=2))
vals = [110.0 if i % 2 == 0 else 130.0 for i in range(40)] + [850.0] * 5
for svc in ("ii-product-service", "ii-order-service"):
    for i, v in enumerate(vals):
        store.ingest_raw({"service_id": svc, "metric": "request_latency_ms", "value": v, "timestamp": ts(i), "labels": {"route": "*"}})
eng, anomalies = AnomalyEngine(store), []
for i in range(38, 46):
    for k in store.series_keys():
        r = eng.evaluate_series(k, ts(i))
        if r.anomaly: anomalies.append(r.anomaly)
c, events = Correlator(g), []
for a in sorted(anomalies, key=lambda a: (a.window_end, a.service_id)):
    events += correlate_and_emit(c, a)
Path(sys.argv[1]).write_text(json.dumps(events, indent=1))
print(f"{len(anomalies)} anomalies detected -> {len(events)} events written to {sys.argv[1]}")
