#!/usr/bin/env python3
"""Non-destructive Nimbus Store regression check.

Checks deployment wiring and read-only HTTP health/catalog/order endpoints.
The only POST is an intentionally invalid empty order; validation must reject it
before any database write or inventory mutation can occur.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
COMPOSE_FILE = ROOT / "apps/nimbus-store/docker-compose.yml"
ENV_FILE = ROOT / ".env"
FRONTEND_URL = os.getenv("NIMBUS_FRONTEND_URL", "http://127.0.0.1:13000").rstrip("/")
GATEWAY_URL = os.getenv("NIMBUS_GATEWAY_URL", "http://127.0.0.1:18080").rstrip("/")


def run(label: str, command: list[str], *, timeout: int = 30) -> str:
    print(f"[CHECK] {label}")
    result = subprocess.run(
        command, cwd=ROOT, text=True, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, timeout=timeout,
    )
    if result.returncode:
        raise RuntimeError(f"{label} failed (exit {result.returncode}):\n{result.stdout}")
    return result.stdout.strip()


def request(path: str, *, base: str = GATEWAY_URL, method: str = "GET",
            payload: dict | None = None, timeout: float = 5.0):
    data = None if payload is None else json.dumps(payload).encode()
    headers = {"Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    started = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            body = response.read()
            return response.status, body, time.monotonic() - started
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(), time.monotonic() - started


def expect_json(label: str, path: str, *, base: str = GATEWAY_URL):
    status, body, elapsed = request(path, base=base)
    if status != 200:
        raise RuntimeError(f"{label}: expected HTTP 200, got {status}: {body[:500]!r}")
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"{label}: response was not JSON") from exc
    print(f"[PASS] {label}: HTTP {status} ({elapsed:.2f}s)")
    return parsed


def main() -> int:
    if not COMPOSE_FILE.is_file():
        raise RuntimeError(f"Nimbus Compose file not found: {COMPOSE_FILE}")
    if not ENV_FILE.is_file():
        raise RuntimeError(f".env not found at {ENV_FILE}; required for Compose interpolation")

    compose = ["docker", "compose", "--env-file", ".env", "-f",
               "apps/nimbus-store/docker-compose.yml", "-p", "nimbus-store"]
    run("Compose configuration", compose + ["config", "-q"])
    health = run("Nimbus PostgreSQL container health",
                 ["docker", "inspect", "--format",
                  "{{.State.Health.Status}}", "nimbus-store-postgres"])
    if health != "healthy":
        raise RuntimeError(f"Nimbus PostgreSQL is not healthy (reported: {health!r})")
    print("[PASS] Nimbus PostgreSQL: healthy")

    frontend_status, _, elapsed = request("/", base=FRONTEND_URL)
    if frontend_status != 200:
        raise RuntimeError(f"Frontend: expected HTTP 200, got {frontend_status}")
    print(f"[PASS] Frontend: HTTP 200 ({elapsed:.2f}s)")

    gateway = expect_json("Gateway liveness", "/health")
    if gateway.get("status") != "ok":
        raise RuntimeError(f"Gateway reported unhealthy status: {gateway!r}")

    deep = expect_json("Gateway downstream health", "/health/deep")
    if deep.get("status") != "ok":
        raise RuntimeError(f"Downstream services are not healthy: {deep!r}")

    products = expect_json("Products API", "/api/products")
    if not isinstance(products, list):
        raise RuntimeError("Products API did not return a JSON array")

    orders = expect_json("Orders API", "/api/orders")
    if not isinstance(orders, list):
        raise RuntimeError("Orders API did not return a JSON array")

    # Safe negative test: empty payload is rejected before product lookup,
    # stock reservation, or order persistence.
    status, body, elapsed = request("/api/orders", method="POST", payload={})
    if status != 400:
        raise RuntimeError(f"Invalid-order guard: expected HTTP 400, got {status}: {body[:500]!r}")
    if elapsed > 5.0:
        raise RuntimeError(f"Invalid-order guard took too long ({elapsed:.2f}s)")
    try:
        error = json.loads(body)
    except json.JSONDecodeError as exc:
        raise RuntimeError("Invalid-order guard did not return JSON") from exc
    if "required" not in error.get("error", ""):
        raise RuntimeError(f"Unexpected invalid-order response: {error!r}")
    print(f"[PASS] Invalid order rejected safely: HTTP 400 ({elapsed:.2f}s)")

    print("\nNIMBUS CHECK PASSED — no valid order was submitted and no stock was changed.")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (RuntimeError, subprocess.SubprocessError, OSError) as exc:
        print(f"\nNIMBUS CHECK FAILED: {exc}", file=sys.stderr)
        raise SystemExit(1)
