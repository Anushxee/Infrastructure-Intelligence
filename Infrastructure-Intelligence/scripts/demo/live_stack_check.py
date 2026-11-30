#!/usr/bin/env python3
"""Read-only live-stack acceptance check for Infrastructure Intelligence.

Checks Docker/Compose state, the shared network, API and six app health/metrics
endpoints, then waits for recent persisted telemetry for every stable service ID.
It never starts/stops containers, runs migrations, or injects faults.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[2]
COMPOSE_PROJECTS = (
    ("platform", "docker-compose.yml", "ii-platform", {"api", "postgres", "redis", "otel-bridge"}),
    ("nimbus", "apps/nimbus-store/docker-compose.yml", "nimbus-store",
     {"postgres", "product-service", "order-service", "api-gateway", "frontend"}),
    ("taskflow", "apps/taskflow-reference/docker-compose.yml", "taskflow-reference",
     {"postgres", "redis", "auth-service", "task-service", "notification-service", "api-gateway", "frontend"}),
)
def app_targets() -> tuple[tuple[str, str], ...]:
    """Resolve host-published ports at runtime after loading the project .env."""
    host = os.getenv("II_BIND_ADDRESS", "127.0.0.1")
    return (
        ("ii-product-service", f"http://{host}:{os.getenv('NIMBUS_PRODUCT_PORT', '14001')}"),
        ("ii-order-service", f"http://{host}:{os.getenv('NIMBUS_ORDER_PORT', '14002')}"),
        ("ii-api-gateway", f"http://{host}:{os.getenv('NIMBUS_GATEWAY_PORT', '18080')}"),
        ("taskflow-auth-service", f"http://{host}:{os.getenv('TASKFLOW_AUTH_PORT', '18001')}"),
        ("taskflow-task-service", f"http://{host}:{os.getenv('TASKFLOW_TASK_PORT', '18002')}"),
        ("taskflow-api-gateway", f"http://{host}:{os.getenv('TASKFLOW_GATEWAY_PORT', '18010')}"),
    )


# Backwards-compatible default snapshot; runtime checks call app_targets() after loading .env.
APP_TARGETS = app_targets()


def load_env_file(path: Path = ROOT / ".env") -> None:
    """Load simple KEY=value entries; never execute or override shell environment."""
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if value[:1] in {"'", '"'} and value[-1:] == value[:1]:
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


def viewer_token() -> str:
    try:
        token_map = json.loads(os.getenv("II_API_TOKENS", "{}"))
    except json.JSONDecodeError as exc:
        raise RuntimeError("II_API_TOKENS is not valid JSON") from exc
    for token, principal in token_map.items():
        if isinstance(principal, dict) and principal.get("role") in {"viewer", "admin"}:
            return token
    raise RuntimeError("No viewer/admin token found in II_API_TOKENS")


def run(command: list[str], timeout: float = 15.0) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(command, cwd=ROOT, text=True, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"command timed out: {command[0]}") from exc


def http_get(url: str, token: str = "", timeout: float = 5.0) -> tuple[int, bytes]:
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        with urlopen(Request(url, headers=headers), timeout=timeout) as response:
            return response.status, response.read()
    except HTTPError as exc:
        return exc.code, exc.read()
    except URLError as exc:
        raise RuntimeError(f"{url}: {type(exc.reason).__name__}") from exc


def telemetry_freshness(items: list[dict], now: datetime, max_age_seconds: float) -> tuple[bool, float | None]:
    timestamps = []
    for item in items:
        raw = item.get("observed_at")
        if not isinstance(raw, str):
            continue
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            timestamps.append((now - parsed.astimezone(timezone.utc)).total_seconds())
        except ValueError:
            continue
    if not timestamps:
        return False, None
    age = min(timestamps)
    return 0 <= age <= max_age_seconds, age


def perform_check(wait_seconds: float = 120.0, max_age_seconds: float = 120.0,
                  poll_interval: float = 5.0) -> dict:
    checks: list[dict] = []

    def record(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"name": name, "status": "PASS" if ok else "FAIL", "detail": detail})

    docker = shutil.which("docker")
    if not docker:
        raise RuntimeError("Docker CLI not found. Install/start Docker Desktop and enable WSL integration.")
    info = run([docker, "info"], timeout=20)
    record("docker_daemon", info.returncode == 0, "Docker daemon reachable" if info.returncode == 0 else info.stderr[-500:])
    if info.returncode:
        return {"result": "FAIL", "checks": checks}

    network = run([docker, "network", "inspect", "ii-platform"])
    record("shared_network", network.returncode == 0, "ii-platform exists" if network.returncode == 0 else network.stderr[-500:])

    for name, compose_file, project, expected in COMPOSE_PROJECTS:
        command = [docker, "compose", "--env-file", str(ROOT / ".env"), "-f", str(ROOT / compose_file),
                   "-p", project, "ps", "--services", "--filter", "status=running"]
        proc = run(command)
        running = set(proc.stdout.splitlines()) if proc.returncode == 0 else set()
        missing = sorted(expected - running)
        record(f"compose_{name}", proc.returncode == 0 and not missing,
               "all expected services running" if not missing and proc.returncode == 0
               else "missing/not running: " + ", ".join(missing))

    api_url = os.getenv("II_API_URL", f"http://127.0.0.1:{os.getenv('II_API_PORT', '18000')}").rstrip("/")
    token = viewer_token()
    try:
        status, body = http_get(api_url + "/health")
        parsed = json.loads(body or b"{}")
        api_ok = status == 200 and parsed.get("status") == "ok"
        record("incident_platform_health", api_ok, f"HTTP {status}, {parsed}")
    except Exception as exc:
        record("incident_platform_health", False, str(exc))
        return {"result": "FAIL", "checks": checks}

    for service_id, base_url in app_targets():
        try:
            status, body = http_get(base_url + "/health")
            health = json.loads(body or b"{}")
            health_ok = status == 200 and health.get("status") == "ok"
            record(f"{service_id}_health", health_ok, f"HTTP {status}")
        except Exception as exc:
            record(f"{service_id}_health", False, str(exc))
        try:
            status, body = http_get(base_url + "/metrics")
            metrics_ok = status == 200 and b"ii_app_error_rate_ratio" in body
            record(f"{service_id}_metrics", metrics_ok, f"HTTP {status}, error-rate gauge {'present' if metrics_ok else 'missing'}")
        except Exception as exc:
            record(f"{service_id}_metrics", False, str(exc))

    deadline = time.monotonic() + max(0.0, wait_seconds)
    pending = {service_id for service_id, _ in app_targets()}
    latest_ages: dict[str, float] = {}
    while pending:
        now = datetime.now(timezone.utc)
        for service_id in list(pending):
            query = urlencode({"service_id": service_id, "limit": 10})
            try:
                status, body = http_get(f"{api_url}/api/telemetry/metrics?{query}", token=token)
                payload = json.loads(body or b"{}")
                if status != 200:
                    continue
                fresh, age = telemetry_freshness(payload.get("items", []), now, max_age_seconds)
                if age is not None:
                    latest_ages[service_id] = age
                if fresh:
                    pending.remove(service_id)
            except Exception:
                continue
        if not pending or time.monotonic() >= deadline:
            break
        time.sleep(min(poll_interval, max(0.0, deadline - time.monotonic())))

    for service_id, _ in app_targets():
        age = latest_ages.get(service_id)
        fresh = service_id not in pending
        record(f"{service_id}_persisted_telemetry", fresh,
               f"latest sample age {age:.1f}s" if age is not None else
               "no persisted sample found before timeout")
    return {"result": "PASS" if all(item["status"] == "PASS" for item in checks) else "FAIL",
            "checks": checks, "telemetry_max_age_seconds": max_age_seconds,
            "telemetry_wait_seconds": wait_seconds}


def main(argv: list[str] | None = None) -> int:
    load_env_file()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wait-seconds", type=float, default=120.0,
                        help="maximum time to wait for fresh persisted telemetry per service")
    parser.add_argument("--max-age-seconds", type=float, default=120.0,
                        help="maximum accepted age of the latest persisted telemetry")
    parser.add_argument("--poll-interval", type=float, default=5.0)
    parser.add_argument("--out", default="build/live-stack-check.json")
    args = parser.parse_args(argv)
    try:
        result = perform_check(args.wait_seconds, args.max_age_seconds, args.poll_interval)
    except Exception as exc:
        result = {"result": "FAIL", "error": f"{type(exc).__name__}: {exc}", "checks": []}
    out = ROOT / args.out
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(f"Live stack check: {result['result']}")
    for item in result.get("checks", []):
        print(f"[{item['status']}] {item['name']}: {item['detail']}")
    if result.get("error"):
        print("ERROR:", result["error"], file=sys.stderr)
    print(f"Report: {out}")
    return 0 if result["result"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
