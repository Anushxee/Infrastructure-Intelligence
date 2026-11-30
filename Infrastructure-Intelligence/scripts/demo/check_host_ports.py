#!/usr/bin/env python3
"""Check the isolated host ports before starting the three Compose projects.

Reads the local .env without executing shell code. Bind checks are limited to the
configured loopback address, matching the Compose publication policy.
"""
from __future__ import annotations

import os
import socket
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PORT_KEYS = (
    "II_API_PORT", "II_POSTGRES_PORT", "II_REDIS_PORT",
    "NIMBUS_POSTGRES_PORT", "NIMBUS_PRODUCT_PORT", "NIMBUS_ORDER_PORT",
    "NIMBUS_GATEWAY_PORT", "NIMBUS_FRONTEND_PORT",
    "TASKFLOW_POSTGRES_PORT", "TASKFLOW_REDIS_PORT", "TASKFLOW_AUTH_PORT",
    "TASKFLOW_TASK_PORT", "TASKFLOW_NOTIFICATION_PORT", "TASKFLOW_GATEWAY_PORT",
    "TASKFLOW_FRONTEND_PORT",
)
DEFAULTS = {
    "II_API_PORT": 18000, "II_POSTGRES_PORT": 15434, "II_REDIS_PORT": 16380,
    "NIMBUS_POSTGRES_PORT": 15432, "NIMBUS_PRODUCT_PORT": 14001,
    "NIMBUS_ORDER_PORT": 14002, "NIMBUS_GATEWAY_PORT": 18080,
    "NIMBUS_FRONTEND_PORT": 13000, "TASKFLOW_POSTGRES_PORT": 15433,
    "TASKFLOW_REDIS_PORT": 16381, "TASKFLOW_AUTH_PORT": 18001,
    "TASKFLOW_TASK_PORT": 18002, "TASKFLOW_NOTIFICATION_PORT": 18003,
    "TASKFLOW_GATEWAY_PORT": 18010, "TASKFLOW_FRONTEND_PORT": 13010,
}


def load_env() -> None:
    path = ROOT / ".env"
    if not path.is_file():
        raise RuntimeError("Missing .env. Run: cp .env.example .env")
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


def check_ports() -> list[tuple[str, int, str]]:
    bind_host = os.getenv("II_BIND_ADDRESS", "127.0.0.1")
    configured: dict[int, str] = {}
    failures: list[tuple[str, int, str]] = []
    for key in PORT_KEYS:
        try:
            port = int(os.getenv(key, str(DEFAULTS[key])))
        except ValueError:
            failures.append((key, -1, "not an integer"))
            continue
        if not 1 <= port <= 65535:
            failures.append((key, port, "outside valid TCP port range"))
            continue
        if port in configured:
            failures.append((key, port, f"duplicates {configured[port]}"))
            continue
        configured[port] = key
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind((bind_host, port))
        except OSError as exc:
            failures.append((key, port, f"busy/unavailable on {bind_host}: {exc}"))
        finally:
            sock.close()
    return failures


def main() -> int:
    try:
        load_env()
        failures = check_ports()
    except Exception as exc:
        print(f"PORT CHECK: FAIL — {exc}", file=sys.stderr)
        return 1
    if failures:
        print("PORT CHECK: FAIL")
        for key, port, reason in failures:
            print(f"  {key}={port}: {reason}")
        print("Edit the corresponding values in .env, then rerun: make port-check")
        return 1
    print("PORT CHECK: PASS")
    for key in PORT_KEYS:
        print(f"  {key}={os.getenv(key, str(DEFAULTS[key]))}")
    print(f"All configured ports are currently available on {os.getenv('II_BIND_ADDRESS', '127.0.0.1')}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
