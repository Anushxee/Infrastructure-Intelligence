#!/usr/bin/env python3
"""Seed a LIVE platform with one incident produced by the REAL pipeline (no scripted intelligence):
   recorded Nimbus topology + controlled telemetry -> z-score detector -> correlator -> evidence graph -> RCA -> impact -> POST /api/events.
Controlled data: ii-postgres stops answering its probe, then ii-product-service and ii-order-service latency steps 120ms -> 850ms.
Timestamps are shifted so the incident was detected ~DETECTED_AGO seconds ago (the response countdown is then live).

  python3 scripts/demo/seed_incident_room.py --url http://127.0.0.1:8000 --service-token T1 [--responder-token T2] [--detected-ago 90]
"""
import os, argparse, json, sys, urllib.request, uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for p in ("shared/python", "services/intelligence-engine", "services/incident-platform"):
    sys.path.insert(0, str(ROOT / p))
from ii_intel.anomaly import AnomalyEngine
from ii_intel.correlation import Correlator, correlate_and_emit
from ii_intel.evidence import EvidenceGraph, builders as B
from ii_intel.impact import impact_and_emit
from ii_intel.rca import rca_and_emit
from ii_intel.telemetry import ServiceResolver, TelemetryStore
from ii_intel.topology import TopologyGraph, normalize_snapshot

PROD, ORD, PG, FE = "ii-product-service", "ii-order-service", "ii-postgres", "ii-frontend"


def build(detected_ago: int):
    """Returns (events, anomalies). The last sample of the series (the 45th) is placed at now - detected_ago."""
    last = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(seconds=detected_ago)
    t0 = last - timedelta(seconds=15 * 44)
    ts = lambda i: (t0 + timedelta(seconds=15 * i)).isoformat().replace("+00:00", "Z")
    raw = json.loads((ROOT / "tests/fixtures/recorded_mvp/snapshots/topology_20260906_192430.json").read_text())
    raw["generated_at"] = ts(0)
    topo = TopologyGraph(900); topo.update(normalize_snapshot(raw))
    store = TelemetryStore(ServiceResolver({PROD, ORD, PG, FE}), clock=lambda: last + timedelta(seconds=1))
    lat = [110.0 if i % 2 == 0 else 130.0 for i in range(40)] + [850.0] * 5
    for svc, metric, vals, src in ((PG, "probe_success", [1] * 36 + [0] * 9, "probe"), (PROD, "request_latency_ms", lat, "application"), (ORD, "request_latency_ms", lat, "application")):
        for i, v in enumerate(vals):
            r = store.ingest_raw({"service_id": svc, "metric": metric, "value": v, "timestamp": ts(i), "labels": {"route": "*"}, "source": src})
            assert r.status == "ACCEPTED", r
    eng, anomalies = AnomalyEngine(store), []
    for i in range(38, 46):
        for k in store.series_keys():
            r = eng.evaluate_series(k, ts(i))
            if r.anomaly: anomalies.append(r.anomaly)
    anomalies.sort(key=lambda a: (a.window_end, a.service_id))
    corr = Correlator(topo)
    chain = [e for a in anomalies for e in correlate_and_emit(corr, a)]
    result = [e for e in chain if e["event_type"] == "CORRELATION_RESULT"][-1]["payload"]
    g = EvidenceGraph()
    for a in anomalies: g.add(B.from_anomaly(a.to_payload()))
    for te in topo.edges.values():
        g.add(B.from_topology_edge({"edge_id": te.edge_id, "source": te.source, "target": te.target, "remote_port": te.remote_port, "status": te.status.value,
                                    "observed_connections": te.last_observed_connections, "last_seen_at": te.last_seen_at}))
    return chain, result, g


def call(url, token, method, path, body=None, idem=False):
    h = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    if idem: h["Idempotency-Key"] = str(uuid.uuid4())
    raw = None if body is None else json.dumps(body).encode()
    key_id, secret = os.environ.get("II_SIGNING_KEY_ID"), os.environ.get("II_SIGNING_KEY")          # set both when the platform requires signed service requests
    if key_id and secret:
        from ii_platform.security.signing import sign_request
        p, _, q = path.partition("?")
        h.update(sign_request(key_id, secret, method, p, query=q, body=raw or b""))
    req = urllib.request.Request(url + path, method=method, headers=h, data=raw)
    try:
        with urllib.request.urlopen(req, timeout=20) as r: return json.loads(r.read())
    except urllib.error.HTTPError as e:
        raise SystemExit(f"{method} {path} -> {e.code} {e.read().decode()[:400]}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", default="http://127.0.0.1:8000"); ap.add_argument("--service-token", required=True)
    ap.add_argument("--responder-token"); ap.add_argument("--detected-ago", type=int, default=90, help="seconds since the last anomalous sample (default 90)")
    a = ap.parse_args()
    chain, corr, g = build(a.detected_ago)
    iid = None
    for e in chain:
        r = call(a.url, a.service_token, "POST", "/api/events", e); iid = iid or r.get("incident_id")
    rca, rca_events = rca_and_emit(g, corr, incident_id=iid)
    for e in rca_events: call(a.url, a.service_token, "POST", "/api/events", e)
    imp, imp_events = impact_and_emit(g, corr, incident_id=iid, rca=rca.payload)
    for e in imp_events: call(a.url, a.service_token, "POST", "/api/events", e)
    if a.responder_token:
        call(a.url, a.responder_token, "POST", f"/api/incidents/{iid}/tasks", {"title": f"Check {rca.payload['primary_suspect']} process and logs"}, idem=True)
        call(a.url, a.responder_token, "POST", f"/api/incidents/{iid}/comments", {"body": "Looking at the suspect now."}, idem=True)
    print(json.dumps({"incident_id": iid, "primary_suspect": rca.payload["primary_suspect"], "priority": imp.payload["priority"], "ui": f"{a.url}/ui/#/incident/{iid}"}))


if __name__ == "__main__":
    main()
