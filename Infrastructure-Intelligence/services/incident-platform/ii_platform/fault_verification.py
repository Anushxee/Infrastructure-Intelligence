"""Dependency-light independent service-level recovery probes for Fault Lab."""
from __future__ import annotations

from datetime import datetime, timezone
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
import time


def verify_recovery(target_id: str, token: str, mode: str, *, targets: dict, target_request, opener=urlopen) -> dict:
    """Confirm controller inactivity and then probe the target independently five times."""
    target = targets[target_id]
    try:
        controller = target_request(target_id, "status", token=token)
    except Exception as exc:
        return {"verified": False, "mode": mode, "reason": f"controller_status_unavailable:{type(exc).__name__}", "probes": []}
    if controller.get("active"):
        return {"verified": False, "mode": mode, "reason": "fault_controller_still_reports_active", "probes": []}
    probes = []
    for index in range(5):
        started = time.monotonic()
        try:
            req = Request(target["base_url"] + target["traffic_path"], headers={"Accept": "application/json"}, method="GET")
            with opener(req, timeout=3.0) as response:
                response.read(2048)
                probes.append({"index": index + 1, "http_status": response.status,
                               "latency_ms": round((time.monotonic() - started) * 1000, 2),
                               "success": 200 <= response.status < 400})
        except HTTPError as exc:
            probes.append({"index": index + 1, "http_status": exc.code,
                           "latency_ms": round((time.monotonic() - started) * 1000, 2), "success": False})
        except (URLError, TimeoutError, OSError) as exc:
            probes.append({"index": index + 1, "error": type(exc).__name__,
                           "latency_ms": round((time.monotonic() - started) * 1000, 2), "success": False})
    successes = sum(bool(p.get("success")) for p in probes)
    if mode == "latency":
        latency_values = sorted(p["latency_ms"] for p in probes if p.get("success"))
        median_latency = latency_values[len(latency_values)//2] if latency_values else None
        verified = successes == 5 and median_latency is not None and median_latency < 1000
        criterion = "5/5 successful requests and median latency below 1000ms"
    elif mode in {"http_5xx", "connection_error"}:
        verified = successes == 5
        median_latency = None
        criterion = "5/5 consecutive read-only requests successful"
    else:
        verified = successes == 5
        median_latency = None
        criterion = "5/5 read-only requests successful after controller deactivation"
    return {"verified": bool(verified), "mode": mode, "criterion": criterion,
            "controller_inactive": True, "successful_probes": successes,
            "median_latency_ms": median_latency, "probes": probes,
            "verified_at": datetime.now(timezone.utc).isoformat()}
