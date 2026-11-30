#!/usr/bin/env python3
"""Run a bounded real HTTP 503 campaign against the six local demo services.

The runner activates all selected faults, sends requests, deactivates in a finally
block, then verifies each service's /metrics signal and its persisted platform sample.
It never changes containers, databases, or application data.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class Target:
    service_id: str
    base_url: str


def build_targets() -> tuple[Target, ...]:
    host = os.getenv("II_BIND_ADDRESS", "127.0.0.1")
    return (
        Target("ii-product-service", f"http://{host}:{os.getenv('NIMBUS_PRODUCT_PORT', '14001')}"),
        Target("ii-order-service", f"http://{host}:{os.getenv('NIMBUS_ORDER_PORT', '14002')}"),
        Target("ii-api-gateway", f"http://{host}:{os.getenv('NIMBUS_GATEWAY_PORT', '18080')}"),
        Target("taskflow-auth-service", f"http://{host}:{os.getenv('TASKFLOW_AUTH_PORT', '18001')}"),
        Target("taskflow-task-service", f"http://{host}:{os.getenv('TASKFLOW_TASK_PORT', '18002')}"),
        Target("taskflow-api-gateway", f"http://{host}:{os.getenv('TASKFLOW_GATEWAY_PORT', '18010')}"),
    )


TARGETS = build_targets()


def load_env(path: Path = ROOT / ".env") -> None:
    """Load simple KEY=value entries without executing shell code."""
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if value and value[0:1] in {"'", '"'} and value[-1:] == value[0]:
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


def viewer_token() -> str:
    explicit = os.getenv("II_VIEWER_TOKEN", "")
    if explicit:
        return explicit
    try:
        tokens = json.loads(os.getenv("II_API_TOKENS", "{}"))
    except json.JSONDecodeError as exc:
        raise RuntimeError("II_API_TOKENS is not valid JSON") from exc
    for token, principal in tokens.items():
        if isinstance(principal, dict) and principal.get("role") in {"viewer", "admin"}:
            return token
    raise RuntimeError("Set II_VIEWER_TOKEN or configure a viewer/admin token in II_API_TOKENS")


def request(url: str, *, method: str = "GET", token: str = "", payload: dict | None = None,
            timeout: float = 4.0) -> tuple[int, dict | str]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = Request(url, data=data, headers=headers, method=method)
    try:
        with urlopen(req, timeout=timeout) as response:
            body, status = response.read().decode("utf-8", errors="replace"), response.status
    except HTTPError as exc:
        body, status = exc.read().decode("utf-8", errors="replace"), exc.code
    except URLError as exc:
        raise RuntimeError(f"request failed for {url}: {type(exc.reason).__name__}") from exc
    try:
        return status, json.loads(body)
    except (json.JSONDecodeError, TypeError):
        return status, body


def metric_value(prometheus_text: str, metric_name: str) -> float | None:
    for line in prometheus_text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or not stripped.startswith(metric_name):
            continue
        try:
            return float(stripped.rsplit(None, 1)[1])
        except (ValueError, IndexError):
            return None
    return None


def persisted_sample(api_url: str, token: str, target: Target, started_at: datetime,
                     http: Callable = request) -> dict | None:
    query = urlencode({"service_id": target.service_id, "metric": "http_5xx_rate", "limit": 20})
    status, body = http(f"{api_url.rstrip('/')}/api/telemetry/metrics?{query}", token=token)
    if status != 200 or not isinstance(body, dict):
        raise RuntimeError(f"telemetry query failed for {target.service_id}: HTTP {status}")
    for item in body.get("items", []):
        try:
            observed = datetime.fromisoformat(item["observed_at"].replace("Z", "+00:00"))
        except (KeyError, ValueError, TypeError):
            continue
        if observed >= started_at and float(item.get("value", 0)) > 0:
            return item
    return None


def run_campaign(targets: tuple[Target, ...], *, fault_token: str, viewer: str,
                 api_url: str = "http://127.0.0.1:8000", duration: int = 20,
                 telemetry_timeout: float = 35.0, poll_interval: float = 1.0,
                 http: Callable = request, sleep: Callable = time.sleep,
                 monotonic: Callable = time.monotonic) -> list[dict]:
    if not fault_token or len(fault_token) < 24:
        raise RuntimeError("II_HTTP_FAULT_TOKEN must contain at least 24 characters")
    if not viewer:
        raise RuntimeError("A viewer/admin platform token is required")
    if not targets:
        raise RuntimeError("No targets selected")
    if not 5 <= duration <= 20:
        raise RuntimeError("fault duration must be between 5 and 20 seconds")

    started_at = datetime.now(timezone.utc)
    activated: list[Target] = []
    failures: list[str] = []
    outcomes: dict[str, dict] = {}
    try:
        for target in targets:
            status, body = http(f"{target.base_url}/__faults/activate", method="POST", token=fault_token,
                                payload={"mode": "http_5xx", "duration_seconds": duration, "error_rate": 1.0})
            if status != 200 or not isinstance(body, dict) or body.get("ok") is not True:
                raise RuntimeError(f"could not activate {target.service_id}: HTTP {status} {body}")
            activated.append(target)
            outcomes[target.service_id] = {"activated": True}

        # Fault middleware runs before routing, so / exercises the HTTP server even if
        # a service has no root business route. No business data is mutated.
        for target in targets:
            statuses = []
            for _ in range(3):
                status, _body = http(f"{target.base_url}/", timeout=5.0)
                statuses.append(status)
            if any(status != 503 for status in statuses):
                failures.append(f"{target.service_id}: expected three injected HTTP 503 responses, received {statuses}")
            outcomes[target.service_id]["request_statuses"] = statuses
    finally:
        for target in reversed(activated):
            try:
                status, body = http(f"{target.base_url}/__faults/deactivate", method="POST", token=fault_token)
                if status != 200 or not isinstance(body, dict) or body.get("ok") is not True:
                    failures.append(f"{target.service_id}: deactivation returned HTTP {status}")
            except Exception as exc:
                failures.append(f"{target.service_id}: deactivation failed ({type(exc).__name__})")

    for target in targets:
        try:
            status, body = http(f"{target.base_url}/metrics")
            if status != 200 or not isinstance(body, str):
                failures.append(f"{target.service_id}: /metrics returned HTTP {status}")
                continue
            value = metric_value(body, "ii_app_error_rate_ratio")
            outcomes[target.service_id]["local_error_rate"] = value
            if value is None or value <= 0:
                failures.append(f"{target.service_id}: local error-rate metric did not reflect injected 5xx")
        except Exception as exc:
            failures.append(f"{target.service_id}: metrics check failed ({type(exc).__name__})")

    deadline = monotonic() + telemetry_timeout
    pending = {target.service_id: target for target in targets}
    while pending and monotonic() < deadline:
        for service_id, target in list(pending.items()):
            try:
                sample = persisted_sample(api_url, viewer, target, started_at, http=http)
            except Exception as exc:
                failures.append(f"{service_id}: telemetry query failed ({type(exc).__name__}: {exc})")
                pending.pop(service_id, None)
                continue
            if sample:
                outcomes[service_id]["persisted_sample"] = sample
                pending.pop(service_id, None)
        if pending:
            sleep(min(poll_interval, max(0.0, deadline - monotonic())))

    for service_id in pending:
        failures.append(f"{service_id}: no post-fault http_5xx_rate sample persisted before timeout")
    if failures:
        raise RuntimeError("Fault campaign did not pass:\n- " + "\n- ".join(failures))
    return [{"service_id": target.service_id, **outcomes[target.service_id]} for target in targets]


def main(argv: list[str] | None = None) -> int:
    load_env()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", action="append", choices=[t.service_id for t in TARGETS],
                        help="run one or more services; default is all six")
    parser.add_argument("--duration", type=int, default=20, help="bounded fault duration (5-20 seconds)")
    parser.add_argument("--telemetry-timeout", type=float, default=35.0)
    parser.add_argument("--api-url", default=os.getenv("II_API_URL", f"http://127.0.0.1:{os.getenv('II_API_PORT', '18000')}"))
    args = parser.parse_args(argv)
    try:
        selected = tuple(t for t in build_targets() if not args.target or t.service_id in args.target)
        results = run_campaign(selected, fault_token=os.getenv("II_HTTP_FAULT_TOKEN", ""),
                               viewer=viewer_token(), api_url=args.api_url, duration=args.duration,
                               telemetry_timeout=args.telemetry_timeout)
    except Exception as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({"result": "PASS", "services": results}, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
