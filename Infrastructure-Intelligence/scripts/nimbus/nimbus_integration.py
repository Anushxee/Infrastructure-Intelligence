#!/usr/bin/env python3
"""Run destructive-behavior integration tests only against a disposable Nimbus stack.

A unique Compose project, unique container names, isolated network and project-scoped
PostgreSQL volume are created for every run. The existing nimbus-store project and its
volume are never targeted. The disposable project's volume is removed on normal exit.
Set NIMBUS_IT_KEEP_STACK=1 to retain the isolated stack for debugging.
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BASE_COMPOSE = ROOT / "apps/nimbus-store/docker-compose.yml"
ENV_FILE = ROOT / ".env"
PROJECT = f"nimbus-it-{uuid.uuid4().hex[:8]}"


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def run(command: list[str], *, timeout: int = 60, check: bool = True) -> str:
    result = subprocess.run(
        command, cwd=ROOT, text=True, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, timeout=timeout,
    )
    if check and result.returncode:
        raise RuntimeError(
            f"Command failed ({result.returncode}): {' '.join(command)}\n{result.stdout}"
        )
    return result.stdout.strip()


def http(base: str, path: str, *, method: str = "GET", payload: dict | None = None,
         timeout: float = 5.0) -> tuple[int, object]:
    data = None if payload is None else json.dumps(payload).encode()
    headers = {"Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            raw = response.read()
            status = response.status
    except urllib.error.HTTPError as exc:
        raw, status = exc.read(), exc.code
    try:
        body: object = json.loads(raw) if raw else None
    except json.JSONDecodeError:
        body = raw.decode(errors="replace")
    return status, body


def render_override(ports: dict[str, int], project: str = PROJECT) -> str:
    """Render a disposable override with per-run container names and host ports.

    The base Nimbus Compose file intentionally has stable container names for
    the developer stack. Compose's null merge value does not clear those names;
    each integration run therefore replaces them with unique, project-scoped
    names instead of attempting to remove the field.
    """
    return f'''services:
  postgres:
    container_name: "{project}-postgres"
    ports: !override
      - "127.0.0.1:{ports['postgres']}:5432"
  product-service:
    container_name: "{project}-product-service"
    environment:
      II_HTTP_FAULTS_ENABLED: "0"
      II_HTTP_FAULT_TOKEN: ""
    ports: !override
      - "127.0.0.1:{ports['product']}:4001"
  order-service:
    container_name: "{project}-order-service"
    environment:
      II_HTTP_FAULTS_ENABLED: "0"
      II_HTTP_FAULT_TOKEN: ""
    ports: !override
      - "127.0.0.1:{ports['order']}:4002"
  api-gateway:
    container_name: "{project}-api-gateway"
    environment:
      II_HTTP_FAULTS_ENABLED: "0"
      II_HTTP_FAULT_TOKEN: ""
    ports: !override
      - "127.0.0.1:{ports['gateway']}:8080"
  frontend:
    container_name: "{project}-frontend"
    environment:
      API_GATEWAY_PUBLIC_URL: "http://localhost:{ports['gateway']}"
    ports: !override
      - "127.0.0.1:{ports['frontend']}:3000"
networks:
  ii-platform:
    name: "{project}-ii-platform"
    external: false
'''

def compose_args(override: Path) -> list[str]:
    return [
        "docker", "compose", "--env-file", ".env", "-f", str(BASE_COMPOSE),
        "-f", str(override), "-p", PROJECT,
    ]


def wait_ready(gateway: str, timeout: int = 150) -> None:
    deadline = time.monotonic() + timeout
    last = "not yet responding"
    while time.monotonic() < deadline:
        try:
            status, body = http(gateway, "/health/deep", timeout=3)
            if status == 200 and isinstance(body, dict) and body.get("status") == "ok":
                print("[PASS] Isolated stack is healthy")
                return
            last = f"HTTP {status}: {body}"
        except (OSError, TimeoutError) as exc:
            last = str(exc)
        time.sleep(2)
    raise RuntimeError(f"Isolated Nimbus stack did not become healthy: {last}")


def expect(condition: bool, message: str) -> None:
    if not condition:
        raise RuntimeError(message)
    print(f"[PASS] {message}")


def get_products(gateway: str) -> list[dict]:
    status, body = http(gateway, "/api/products")
    expect(status == 200 and isinstance(body, list) and len(body) >= 2,
           "Product catalog is available in isolated database")
    return body  # type: ignore[return-value]


def get_orders(gateway: str) -> list[dict]:
    status, body = http(gateway, "/api/orders")
    expect(status == 200 and isinstance(body, list), "Orders API is available")
    return body  # type: ignore[return-value]


def stock_of(gateway: str, product_id: int) -> int:
    status, body = http(gateway, f"/api/products/{product_id}")
    if status != 200 or not isinstance(body, dict):
        raise RuntimeError(f"Could not read product {product_id}: HTTP {status}, {body}")
    return int(body["stock"])


def create_order(gateway: str, items: list[dict], suffix: str) -> tuple[int, object]:
    return http(gateway, "/api/orders", method="POST", payload={
        "customer_name": "Nimbus Integration Test",
        "customer_email": f"nimbus-it-{suffix}@example.invalid",
        "items": items,
    }, timeout=15)


def main() -> int:
    if not BASE_COMPOSE.is_file() or not ENV_FILE.is_file():
        raise RuntimeError("Run from the repository root with apps/nimbus-store and .env present")
    ports = {name: free_port() for name in ("postgres", "product", "order", "gateway", "frontend")}
    override_text = render_override(ports)

    with tempfile.TemporaryDirectory(prefix=f"{PROJECT}-") as temp_dir:
        override = Path(temp_dir) / "compose.override.yaml"
        override.write_text(override_text)
        compose = compose_args(override)
        gateway = f"http://127.0.0.1:{ports['gateway']}"
        trigger_installed = False
        try:
            print(f"[INFO] Starting disposable Compose project: {PROJECT}")
            config = run(compose + ["config", "--format", "json"])
            model = json.loads(config)
            expected_container_names = {
                service: f"{PROJECT}-{suffix}"
                for service, suffix in {
                    "postgres": "postgres",
                    "product-service": "product-service",
                    "order-service": "order-service",
                    "api-gateway": "api-gateway",
                    "frontend": "frontend",
                }.items()
            }
            for service, expected_name in expected_container_names.items():
                actual_name = model["services"][service].get("container_name")
                if actual_name != expected_name:
                    raise RuntimeError(
                        f"Isolation guard failed: {service} container name "
                        f"{actual_name!r} is not this run's unique name {expected_name!r}"
                    )
            volume_name = model.get("volumes", {}).get("pgdata", {}).get("name", "")
            if not volume_name.startswith(PROJECT + "_"):
                raise RuntimeError(f"Isolation guard failed: unexpected database volume {volume_name!r}")
            print(f"[PASS] Isolated container names and database volume ({volume_name})")

            run(compose + ["up", "-d", "--build"], timeout=900)
            wait_ready(gateway)

            products = get_products(gateway)
            baseline_orders = get_orders(gateway)
            if baseline_orders:
                raise RuntimeError("Fresh isolated database unexpectedly contains orders")

            # 1. Real successful checkout and exact stock decrement.
            first = products[0]
            pid = int(first["id"])
            before = stock_of(gateway, pid)
            if before < 1:
                raise RuntimeError("Seed product has no stock for the success-path test")
            status, created = create_order(gateway, [{"product_id": pid, "quantity": 1}], "success")
            expect(status == 201 and isinstance(created, dict) and created.get("id"),
                   "Successful checkout creates an order (HTTP 201)")
            order_id = int(created["id"])
            after = stock_of(gateway, pid)
            expect(after == before - 1, f"Stock decremented exactly once ({before} -> {after})")

            status, persisted = http(gateway, f"/api/orders/{order_id}")
            expect(status == 200 and isinstance(persisted, dict)
                   and int(persisted["items"][0]["quantity"]) == 1,
                   "Created order and line item can be retrieved")

            # 2. Restart both stateful DB and order service; record must survive.
            print("[CHECK] Restarting isolated PostgreSQL and order-service")
            run(compose + ["restart", "postgres", "order-service"], timeout=120)
            wait_ready(gateway, timeout=180)
            status, persisted_after_restart = http(gateway, f"/api/orders/{order_id}")
            expect(status == 200 and isinstance(persisted_after_restart, dict),
                   "Order survives PostgreSQL and order-service container restarts")

            # 3. Unknown product must not reserve stock or persist an order.
            current_orders = get_orders(gateway)
            before = stock_of(gateway, pid)
            status, _ = create_order(gateway, [{"product_id": 2147483647, "quantity": 1}], "missing-product")
            expect(status == 404, "Unknown product is rejected with HTTP 404")
            expect(stock_of(gateway, pid) == before and len(get_orders(gateway)) == len(current_orders),
                   "Unknown product leaves stock and order count unchanged")

            # 4. Insufficient stock must not create an order or mutate stock.
            available = stock_of(gateway, pid)
            current_orders = get_orders(gateway)
            status, _ = create_order(gateway, [{"product_id": pid, "quantity": available + 1}], "insufficient")
            expect(status == 409, "Insufficient stock is rejected with HTTP 409")
            expect(stock_of(gateway, pid) == available and len(get_orders(gateway)) == len(current_orders),
                   "Insufficient-stock failure leaves stock and order count unchanged")

            # 5. Multi-item reservation failure compensates the earlier reservation.
            second = products[1]
            pid2 = int(second["id"])
            stock1, stock2 = stock_of(gateway, pid), stock_of(gateway, pid2)
            current_orders = get_orders(gateway)
            status, _ = create_order(gateway, [
                {"product_id": pid, "quantity": 1},
                {"product_id": pid2, "quantity": stock2 + 1},
            ], "multi-rollback")
            expect(status == 409, "Multi-item checkout fails when a later item is out of stock")
            expect(stock_of(gateway, pid) == stock1 and stock_of(gateway, pid2) == stock2
                   and len(get_orders(gateway)) == len(current_orders),
                   "Earlier stock reservation is compensated; no partial order remains")

            # 6. Force order INSERT failure after stock reservation, then verify compensation.
            sql = ("CREATE OR REPLACE FUNCTION nimbus_it_reject_order_insert() RETURNS trigger "
                   "LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'intentional Nimbus integration test failure'; "
                   "END; $$; CREATE TRIGGER nimbus_it_reject_order_insert BEFORE INSERT ON orders "
                   "FOR EACH ROW EXECUTE FUNCTION nimbus_it_reject_order_insert();")
            run(compose + ["exec", "-T", "postgres", "psql", "-v", "ON_ERROR_STOP=1", "-U", "store", "-d", "storedb", "-c", sql])
            trigger_installed = True
            before = stock_of(gateway, pid)
            current_orders = get_orders(gateway)
            status, _ = create_order(gateway, [{"product_id": pid, "quantity": 1}], "db-rollback")
            expect(status == 500, "Forced database insert failure is surfaced as HTTP 500")
            expect(stock_of(gateway, pid) == before and len(get_orders(gateway)) == len(current_orders),
                   "Database failure compensates reserved stock and persists no partial order")

            print("\nNIMBUS INTEGRATION PASSED — checkout, stock, persistence and rollback verified in an isolated stack.")
            return 0
        finally:
            if trigger_installed:
                drop_sql = ("DROP TRIGGER IF EXISTS nimbus_it_reject_order_insert ON orders; "
                            "DROP FUNCTION IF EXISTS nimbus_it_reject_order_insert();")
                run(compose + ["exec", "-T", "postgres", "psql", "-v", "ON_ERROR_STOP=1", "-U", "store", "-d", "storedb", "-c", drop_sql], check=False)
            if os.getenv("NIMBUS_IT_KEEP_STACK") == "1":
                print(f"[INFO] Keeping isolated test stack {PROJECT} as requested.")
            else:
                print(f"[CLEANUP] Removing only disposable project {PROJECT} and its project-scoped test volume.")
                result = subprocess.run(compose + ["down", "-v", "--remove-orphans"], cwd=ROOT,
                                        text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=180)
                if result.returncode:
                    print(f"[WARN] Isolated test cleanup failed; inspect project {PROJECT}:\n{result.stdout}", file=sys.stderr)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (RuntimeError, subprocess.SubprocessError, OSError, json.JSONDecodeError) as exc:
        print(f"\nNIMBUS INTEGRATION FAILED: {exc}", file=sys.stderr)
        raise SystemExit(1)
