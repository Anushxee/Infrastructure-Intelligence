"""Controlled HTTP health probe (source='probe'). Observed, not simulated.

A FAILED probe is an observation (probe_success=0), not missing data. Missing data means the prober itself
stopped reporting, which the store detects through freshness (STALE/MISSING)."""
from __future__ import annotations
import json, time, urllib.error, urllib.request
from datetime import datetime, timezone
from pathlib import Path


def load_probe_config(path=None) -> dict:
    from ...contracts import shared_dir
    return json.loads(Path(path or shared_dir() / "constants" / "probes.json").read_text(encoding="utf-8"))


def probe_http(service_id: str, url: str, timeout_s: float = 3.0, clock=None) -> list[dict]:
    clock = clock or (lambda: datetime.now(timezone.utc))
    started = time.monotonic()
    http_status, body = None, b""
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"Accept": "application/json"}), timeout=timeout_s) as r:
            http_status = r.status
            body = r.read(65536)
    except urllib.error.HTTPError as e:                 # 4xx/5xx: the service ANSWERED, unhealthily
        http_status, body = e.code, e.read(65536)
    except Exception:                                   # refused / timeout / DNS: no answer at all
        pass
    latency_ms = (time.monotonic() - started) * 1000.0
    db_ok = None
    try:
        parsed = json.loads(body) if body else {}
        if isinstance(parsed, dict) and isinstance(parsed.get("db"), str):
            db_ok = 1 if parsed["db"] == "ok" else 0    # dependency health as REPORTED by the service itself
    except ValueError:
        pass
    # Series identity must be STABLE: a service going down must land in the SAME series as its healthy baseline.
    # Diagnostics therefore live in separate metrics, never in labels (see docs: D-16).
    labels = {"endpoint": "/health"}
    ts = clock().astimezone(timezone.utc).isoformat()
    ok = http_status is not None and 200 <= http_status < 300
    mk = lambda metric, value, unit: {"service_id": service_id, "metric": metric, "value": value, "unit": unit, "timestamp": ts, "labels": dict(labels), "source": "probe"}
    out = [mk("probe_success", 1 if ok else 0, "bool"), mk("probe_latency_ms", round(latency_ms, 3), "ms"),
           mk("probe_http_status", http_status or 0, "code")]          # 0 = no HTTP answer
    if db_ok is not None:
        out.append(mk("probe_db_ok", db_ok, "bool"))
    return out


def probe_all(store, targets: list[dict] | None = None, timeout_s: float | None = None, clock=None) -> list:
    cfg = load_probe_config() if targets is None or timeout_s is None else {}
    targets = targets if targets is not None else cfg["targets"]
    timeout_s = timeout_s if timeout_s is not None else cfg["timeout_s"]
    return [store.ingest_raw(raw) for t in targets for raw in probe_http(t["service_id"], t["url"], timeout_s, clock)]
