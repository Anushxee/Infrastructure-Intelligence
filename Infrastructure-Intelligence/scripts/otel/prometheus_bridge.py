#!/usr/bin/env python3
"""Scrape the six demo services and forward observations as OTLP/JSON.

This small bridge intentionally uses only the Python standard library so the demo
stack does not depend on a heavyweight agent runtime. It emits OTLP JSON gauges;
the Incident Platform validates, normalizes, and persists every sample.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import math
import os
import re
import secrets
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit
from datetime import datetime, timezone

LOG = logging.getLogger("ii.otel_bridge")
SCRAPE_INTERVAL = max(5, int(os.getenv("II_OTEL_SCRAPE_INTERVAL", "15")))
REQUEST_TIMEOUT = max(1.0, float(os.getenv("II_OTEL_TIMEOUT", "3")))
API_URL = os.getenv("II_OTEL_API_URL", "http://api:8000/v1/metrics")
TOKEN = os.getenv("II_OTEL_TOKEN", "")
SIGNING_KEY_ID = os.getenv("II_OTEL_SIGNING_KEY_ID", "")
SIGNING_SECRET = os.getenv("II_OTEL_SIGNING_SECRET", "")

# Target service IDs are stable topology identifiers, not container display names.
TARGETS = (
    ("ii-product-service", "http://nimbus-store-product-service:4001/metrics"),
    ("ii-order-service", "http://nimbus-store-order-service:4002/metrics"),
    ("ii-api-gateway", "http://nimbus-store-api-gateway:8080/metrics"),
    ("taskflow-auth-service", "http://pm-auth-service:8001/metrics"),
    ("taskflow-task-service", "http://pm-task-service:8002/metrics"),
    ("taskflow-api-gateway", "http://pm-api-gateway:8000/metrics"),
)
METRIC_MAP = {
    "ii_app_request_latency_ms": ("request_latency_ms", "ms"),
    "ii_app_error_rate_ratio": ("http_5xx_rate", "ratio"),
    "ii_app_request_failure_rate_ratio": ("error_rate", "ratio"),
    "ii_app_connection_error_rate_ratio": ("connection_error_rate", "ratio"),
    "ii_app_requests_total": ("request_count", "count"),
    "ii_app_cpu_percent": ("cpu_percent", "percent"),
    "ii_app_memory_percent": ("memory_percent", "percent"),
}
_METRIC_LINE = re.compile(r'^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{(.*)\})?\s+([^\s]+)(?:\s+\d+)?$')
_LABEL = re.compile(r'([a-zA-Z_][a-zA-Z0-9_]*)="((?:\\.|[^"\\])*)"')


def _unescape(value: str) -> str:
    return value.replace(r'\n', '\n').replace(r'\"', '"').replace(r'\\', '\\')


def parse_prometheus(text: str) -> list[dict]:
    """Parse finite Prometheus samples; HELP/TYPE/comments and malformed lines are ignored."""
    out = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = _METRIC_LINE.match(line)
        if not match:
            continue
        name, label_text, raw_value = match.groups()
        if name not in METRIC_MAP:
            continue
        try:
            value = float(raw_value)
        except ValueError:
            continue
        if not math.isfinite(value):
            continue
        labels = {key: _unescape(value) for key, value in _LABEL.findall(label_text or "")}
        labels.pop("service_id", None)
        metric, unit = METRIC_MAP[name]
        out.append({"metric": metric, "unit": unit, "value": value, "labels": labels})
    return out


def build_otlp_document(service_id: str, samples: list[dict], timestamp_ns: int | None = None) -> dict:
    now_ns = int(timestamp_ns if timestamp_ns is not None else time.time_ns())
    metrics = []
    for sample in samples:
        attrs = [{"key": str(k), "value": {"stringValue": str(v)}} for k, v in sorted(sample["labels"].items())]
        metrics.append({"name": sample["metric"], "unit": sample["unit"], "gauge": {
            "dataPoints": [{"timeUnixNano": str(now_ns), "asDouble": float(sample["value"]), "attributes": attrs}]
        }})
    return {"resourceMetrics": [{
        "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": service_id}}]},
        "scopeMetrics": [{"scope": {"name": "infrastructure-intelligence.prometheus-bridge", "version": "1.0"}, "metrics": metrics}],
    }]} if metrics else {"resourceMetrics": []}


def signing_headers(method: str, url: str, body: bytes, *, key_id: str, secret: str,
                    timestamp: int | None = None, nonce: str | None = None) -> dict:
    """Match the platform's II-HMAC-SHA256-V1 canonical request format."""
    from urllib.parse import parse_qsl, quote
    ts = int(timestamp if timestamp is not None else time.time())
    nonce = nonce or secrets.token_urlsafe(24)
    parsed = urlsplit(url)
    query = "&".join(f"{quote(k, safe='')}={quote(v, safe='')}" for k, v in sorted(parse_qsl(parsed.query, keep_blank_values=True)))
    canonical = "\n".join(("II-HMAC-SHA256-V1", method.upper(), parsed.path, query, str(ts), nonce, hashlib.sha256(body).hexdigest()))
    signature = hmac.new(secret.encode(), canonical.encode(), hashlib.sha256).hexdigest()
    return {"X-II-Key-Id": key_id, "X-II-Timestamp": str(ts), "X-II-Nonce": nonce, "X-II-Signature": signature}


def _request(url: str, *, token: str = "", body: bytes | None = None) -> bytes:
    headers = {"Accept": "text/plain"}
    method = "GET"
    if body is not None:
        method = "POST"
        headers["Content-Type"] = "application/json"
        headers["Accept"] = "application/json"
        headers["Authorization"] = f"Bearer {token}"
        if SIGNING_SECRET:
            if not SIGNING_KEY_ID:
                raise RuntimeError("II_OTEL_SIGNING_KEY_ID is required when II_OTEL_SIGNING_SECRET is set")
            headers.update(signing_headers(method, url, body, key_id=SIGNING_KEY_ID, secret=SIGNING_SECRET))
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as response:
        return response.read()


def scrape_once() -> dict:
    if not TOKEN:
        raise RuntimeError("II_OTEL_TOKEN is required; configure it with the service-role API token")
    summary = {"targets": 0, "samples": 0, "accepted": 0, "duplicates": 0, "rejected": 0, "failures": []}
    for service_id, url in TARGETS:
        summary["targets"] += 1
        try:
            body = _request(url)
            samples = parse_prometheus(body.decode("utf-8", errors="replace"))
            if not samples:
                continue
            summary["samples"] += len(samples)
            payload = json.dumps(build_otlp_document(service_id, samples), separators=(",", ":")).encode()
            result = json.loads(_request(API_URL, token=TOKEN, body=payload).decode("utf-8"))
            for key in ("accepted", "duplicates", "rejected"):
                summary[key] += int(result.get(key, 0))
            if result.get("rejected"):
                summary["failures"].append({"service": service_id, "reason": "some samples rejected", "count": result["rejected"]})
        except (OSError, ValueError, urllib.error.URLError, urllib.error.HTTPError) as exc:
            LOG.warning("scrape/export failed for %s: %s", service_id, type(exc).__name__)
            summary["failures"].append({"service": service_id, "reason": type(exc).__name__})
    return summary


def main() -> None:
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
    LOG.info("OTLP bridge started: %d targets, interval=%ss", len(TARGETS), SCRAPE_INTERVAL)
    while True:
        started = time.monotonic()
        try:
            result = scrape_once()
            LOG.info("scrape cycle: targets=%d samples=%d accepted=%d duplicates=%d rejected=%d failures=%d",
                     result["targets"], result["samples"], result["accepted"], result["duplicates"], result["rejected"], len(result["failures"]))
        except Exception as exc:  # bridge must keep running after a transient configuration/network error
            LOG.error("scrape cycle failed: %s", type(exc).__name__)
        time.sleep(max(0.0, SCRAPE_INTERVAL - (time.monotonic() - started)))


if __name__ == "__main__":
    main()
