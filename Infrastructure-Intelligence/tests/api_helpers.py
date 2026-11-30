"""Shared helpers for HTTP API tests."""
import json, uuid
from pathlib import Path
import pytest
from fastapi.testclient import TestClient
from ii_platform.api.app import Settings, create_app
from ii_platform.api.auth import Principal
from ii_platform.security import SecurityConfig

ROOT = Path(__file__).resolve().parents[1]
TOK = {"viewer": "tok-viewer-0000000000", "responder": "tok-alice-00000000000", "responder2": "tok-bob-000000000000", "admin": "tok-admin-0000000000", "admin2": "tok-admin2-000000000", "service": "tok-engine-00000000"}
PRINCIPALS = {TOK["viewer"]: Principal("vera", "viewer"), TOK["responder"]: Principal("alice", "responder"), TOK["responder2"]: Principal("bob", "responder"),
              TOK["admin"]: Principal("root", "admin"), TOK["admin2"]: Principal("grace", "admin"), TOK["service"]: Principal("intelligence-engine", "service")}
K = lambda: "key-" + uuid.uuid4().hex
U = lambda: str(uuid.uuid4())
GOLDEN = lambda: json.loads((ROOT / "shared/contracts/examples/golden/anomaly_detected.golden.json").read_text())


def make_client(pg_url, **settings):
    """Rate limiting is OFF here so tests that fire hundreds of requests as one user (fuzzing, sweeps) measure what they mean to; the Stage 22 tests pass an explicit SecurityConfig."""
    settings.setdefault("security", SecurityConfig(rate_enabled=False))
    return TestClient(create_app(Settings(database_url=pg_url, tokens=PRINCIPALS, **settings)), raise_server_exceptions=False)


def call(c, method, path, role="responder", json=None, key=None, headers=None):
    h = {"Authorization": f"Bearer {TOK[role]}"} if role else {}
    if key: h["Idempotency-Key"] = key
    h.update(headers or {})
    return c.request(method, path, json=json, headers=h)


def assert_error(r, status, code):
    assert r.status_code == status, (r.status_code, r.text)
    b = r.json()
    assert set(b) == {"error"} and set(b["error"]) == {"code", "message", "details"} and b["error"]["code"] == code, b
    assert "Traceback" not in r.text


def new_incident(c, title="Checkout slow", priority="HIGH", role="responder", **extra):
    r = call(c, "POST", "/api/incidents", role, {"title": title, "priority": priority, **extra}, key=K())
    assert r.status_code == 201, r.text
    return r.json()["incident"]
