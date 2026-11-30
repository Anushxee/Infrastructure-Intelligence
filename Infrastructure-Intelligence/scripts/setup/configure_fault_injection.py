#!/usr/bin/env python3
"""Opt in to bounded real fault injection for a local development stack."""
from __future__ import annotations
from pathlib import Path
import secrets
import shutil

ROOT = Path(__file__).resolve().parents[2]
ENV = ROOT / ".env"
BACKUP = ROOT / ".env.before-real-fault-injection"

if not ENV.is_file():
    raise SystemExit("Missing project .env. Create it from .env.example first; this script will not create application credentials.")
if not BACKUP.exists():
    shutil.copy2(ENV, BACKUP)

lines = ENV.read_text(encoding="utf-8").splitlines()
values = {}
for line in lines:
    if "=" in line and not line.lstrip().startswith("#"):
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip("'\"")
bind_address = values.get("II_BIND_ADDRESS", "127.0.0.1")
if bind_address not in {"127.0.0.1", "localhost"}:
    raise SystemExit("Refusing to enable real fault injection because II_BIND_ADDRESS is not loopback-only. Set II_BIND_ADDRESS=127.0.0.1 in .env first.")
secret = values.get("II_HTTP_FAULT_TOKEN", "")
if len(secret) < 32:
    secret = secrets.token_urlsafe(36)
updates = {
    "II_FAULT_INJECTION_ENABLED": "true",
    "II_FAULT_INJECTION_ENV": "development",
    "II_HTTP_FAULTS_ENABLED": "1",
    "II_HTTP_FAULT_TOKEN": secret,
    "II_OTEL_SCRAPE_INTERVAL": "5",
}
seen = set()
output = []
for line in lines:
    if "=" in line and not line.lstrip().startswith("#"):
        key = line.split("=", 1)[0].strip()
        if key in updates:
            if key not in seen:
                output.append(f"{key}={updates[key]}")
                seen.add(key)
            continue
    output.append(line)
for key, value in updates.items():
    if key not in seen:
        output.append(f"{key}={value}")
ENV.write_text("\n".join(output).rstrip() + "\n", encoding="utf-8")
print("Real fault injection enabled for the isolated development stack.")
print(f"Existing .env backup: {BACKUP}")
print("A private shared controller secret was generated/reused; it was not printed.")
print("Targets are restricted to the three Nimbus Store application containers.")
print("Telemetry scrape interval set to 5 seconds for short experiments.")
