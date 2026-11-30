"""Stage 22 - security controls: per-identity rate limiting, HMAC request signing + replay protection, size/shape limits, WebSocket limits, security observability.
Every control has a positive test (legitimate traffic still works), negative tests, a concurrency test, and a restart test (state lives in PostgreSQL, not in the process)."""
import json, logging, threading
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from api_helpers import GOLDEN, K, ROOT, TOK, U, assert_error, call, new_incident
from ii_platform.api.app import Settings, create_app
from ii_platform.api.auth import Principal, load_tokens
from ii_platform.security import SecurityConfig, signing

T0 = (datetime.now(timezone.utc) + timedelta(days=1)).replace(hour=12, minute=0, second=30, microsecond=0)   # injected clock; always in the FUTURE of the database clock so nonce expiry (compared with now() in SQL) never lapses mid-suite                      # 30 s into a 60 s window: a test never straddles a boundary by accident
SECRET1, SECRET2 = "k1-" + "a" * 40, "k2-" + "b" * 40
VERA, ALICE, BOB = TOK["viewer"], TOK["responder"], TOK["responder2"]
ENGINE, OPS = "tok-engine-signed-00000", "tok-ops-signed-000000000"
BASE = {VERA: Principal("vera", "viewer"), ALICE: Principal("alice", "responder"), BOB: Principal("bob", "responder"), TOK["admin"]: Principal("root", "admin"),
        ENGINE: Principal("intelligence-engine", "service", (("k1", SECRET1), ("k2", SECRET2))), OPS: Principal("ops", "admin", (("o1", SECRET1),))}


class Clock:
    def __init__(self, t=T0): self.t = t
    def __call__(self): return self.t
    def advance(self, s): self.t += timedelta(seconds=s)


def app_for(pg_url, clock=None, tokens=None, **sec):
    sec.setdefault("rate_enabled", False)
    return create_app(Settings(database_url=pg_url, tokens=tokens or BASE, clock=clock or Clock(), security=SecurityConfig(**sec)))


def client(pg_url, **kw):
    return TestClient(app_for(pg_url, **kw), raise_server_exceptions=False)


def audit_rows(db, action):
    return db.execute("SELECT actor, target, details FROM audit_log WHERE action=%s ORDER BY created_at, id", (action,)).fetchall()


# =============================================================== defaults
def test_default_configuration_has_rate_limiting_on_and_documented_limits(monkeypatch):
    for k in ("II_RATE_LIMIT", "II_RATE_READ", "II_RATE_WRITE", "II_RATE_HEAVY", "II_RATE_INGEST", "II_RATE_WS", "II_RATE_AUTHFAIL", "II_REQUIRE_SIGNED_ROLES", "II_MAX_BODY_BYTES"):
        monkeypatch.delenv(k, raising=False)
    c = SecurityConfig()
    assert c.rate_enabled and c.window_s == 60 and c.limits == {"read": 600, "write": 120, "ingest": 1200, "heavy": 30, "ws": 300, "authfail": 20}
    assert c.max_body_bytes == 1_048_576 and c.max_json_depth == 32 and c.signature_tolerance_s == 300 and c.require_signing_roles == () and c.trust_forwarded_for is False


def test_normal_workflow_works_with_every_control_on_and_reports_rate_headers(db, pg_url):
    with client(pg_url, rate_enabled=True) as api:
        iid = new_incident(api)["incident_id"]
        r = call(api, "PATCH", f"/api/incidents/{iid}/status", "responder", {"status": "ACKNOWLEDGED"}, key=K()); assert r.status_code == 200
        r = call(api, "GET", f"/api/incidents/{iid}", "viewer"); assert r.status_code == 200
        assert r.headers["x-ratelimit-limit"] == "600" and int(r.headers["x-ratelimit-remaining"]) < 600 and 1 <= int(r.headers["x-ratelimit-reset"]) <= 60


# =============================================================== rate limiting
def test_limit_exhaustion_returns_429_with_retry_after_and_counts_down(db, pg_url):
    with client(pg_url, rate_enabled=True, limits={"read": 5, "write": 5, "ingest": 5, "heavy": 5, "ws": 5, "authfail": 5}) as api:
        rem = [int(call(api, "GET", "/api/incidents", "viewer").headers["x-ratelimit-remaining"]) for _ in range(5)]
        assert rem == [4, 3, 2, 1, 0]
        r = call(api, "GET", "/api/incidents", "viewer"); assert_error(r, 429, "RATE_LIMITED")
        assert r.headers["retry-after"] == "30" and r.headers["x-ratelimit-remaining"] == "0" and r.json()["error"]["details"] == {"bucket": "read", "limit": 5, "window_s": 60, "retry_after_s": 30}


def test_one_users_exhaustion_never_affects_another_user(db, pg_url):
    with client(pg_url, rate_enabled=True, limits={"read": 3, "write": 3, "ingest": 3, "heavy": 3, "ws": 3, "authfail": 3}) as api:
        for _ in range(3): assert call(api, "GET", "/api/incidents", "viewer").status_code == 200
        assert call(api, "GET", "/api/incidents", "viewer").status_code == 429
        assert call(api, "GET", "/api/incidents", "responder").status_code == 200 and call(api, "GET", "/api/incidents", "admin").status_code == 200


def test_the_budget_belongs_to_the_actor_not_the_token(db, pg_url):
    toks = {"tok-alice-one-0000000": Principal("alice", "responder"), "tok-alice-two-0000000": Principal("alice", "responder"), "tok-carol-0000000000": Principal("carol", "responder")}
    with client(pg_url, tokens=toks, rate_enabled=True, limits={"read": 2, "write": 2, "ingest": 2, "heavy": 2, "ws": 2, "authfail": 9}) as api:
        h = lambda t: {"Authorization": "Bearer " + t}
        assert [api.get("/api/incidents", headers=h(t)).status_code for t in ("tok-alice-one-0000000", "tok-alice-two-0000000", "tok-alice-one-0000000")] == [200, 200, 429]
        assert api.get("/api/incidents", headers=h("tok-carol-0000000000")).status_code == 200


def test_buckets_are_independent_and_classify_by_method_and_path(db, pg_url):
    from ii_platform.security.ratelimit import bucket_for
    assert bucket_for("GET", "/api/incidents") == "read" and bucket_for("POST", "/api/incidents") == "write" and bucket_for("POST", "/api/events") == "ingest"
    assert bucket_for("POST", "/api/scenarios/F01/runs") == "heavy" and bucket_for("POST", "/api/incidents/x/investigate") == "heavy" and bucket_for("GET", "/api/evaluations/summary") == "heavy"
    assert bucket_for("GET", "/api/incidents/x/replay") == "heavy" and bucket_for("GET", "/api/incidents/x/timeline") == "read"
    with client(pg_url, rate_enabled=True, limits={"read": 2, "write": 50, "ingest": 50, "heavy": 50, "ws": 50, "authfail": 50}) as api:
        for _ in range(3): call(api, "GET", "/api/incidents", "responder")
        assert call(api, "GET", "/api/incidents", "responder").status_code == 429
        assert call(api, "POST", "/api/incidents", "responder", {"title": "still writable", "priority": "LOW"}, key=K()).status_code == 201


def test_the_window_resets(db, pg_url):
    clk = Clock()
    with client(pg_url, clock=clk, rate_enabled=True, limits={"read": 2, "write": 2, "ingest": 2, "heavy": 2, "ws": 2, "authfail": 2}) as api:
        for _ in range(2): call(api, "GET", "/api/incidents", "viewer")
        assert call(api, "GET", "/api/incidents", "viewer").status_code == 429
        clk.advance(29); assert call(api, "GET", "/api/incidents", "viewer").status_code == 429                 # still the same window
        clk.advance(2);  assert call(api, "GET", "/api/incidents", "viewer").status_code == 200                 # next window


def test_concurrent_requests_cannot_exceed_the_limit(db, pg_url):
    with client(pg_url, rate_enabled=True, limits={"read": 10, "write": 10, "ingest": 10, "heavy": 10, "ws": 10, "authfail": 10}) as api:
        codes, lock = [], threading.Lock()
        def go():
            c = call(api, "GET", "/api/incidents", "viewer").status_code
            with lock: codes.append(c)
        ts = [threading.Thread(target=go) for _ in range(40)]; [t.start() for t in ts]; [t.join(60) for t in ts]
        assert sorted(codes) == [200] * 10 + [429] * 30, sorted(codes)


def test_rate_state_survives_an_api_restart(db, pg_url):
    clk, lim = Clock(), {"read": 3, "write": 3, "ingest": 3, "heavy": 3, "ws": 3, "authfail": 3}
    with client(pg_url, clock=clk, rate_enabled=True, limits=lim) as a1:
        for _ in range(3): assert call(a1, "GET", "/api/incidents", "viewer").status_code == 200
    with client(pg_url, clock=clk, rate_enabled=True, limits=lim) as a2:                                        # a fresh process, same database
        assert call(a2, "GET", "/api/incidents", "viewer").status_code == 429                                  # the budget was NOT reset by the restart
        clk.advance(60); assert call(a2, "GET", "/api/incidents", "viewer").status_code == 200


def test_health_and_ui_are_never_rate_limited(db, pg_url):
    with client(pg_url, rate_enabled=True, limits={"read": 1, "write": 1, "ingest": 1, "heavy": 1, "ws": 1, "authfail": 1}) as api:
        for _ in range(5): assert api.get("/health").status_code == 200 and api.get("/ui/").status_code == 200


def test_repeated_failed_authentication_locks_the_address_out_even_for_a_valid_token(db, pg_url):
    clk = Clock()
    with client(pg_url, clock=clk, rate_enabled=True, limits={"read": 50, "write": 50, "ingest": 50, "heavy": 50, "ws": 50, "authfail": 3}) as api:
        bad = {"Authorization": "Bearer wrong-token-wrong-token"}
        assert [api.get("/api/incidents", headers=bad).status_code for _ in range(3)] == [401, 401, 401]
        r = call(api, "GET", "/api/incidents", "viewer"); assert_error(r, 429, "RATE_LIMITED")                  # locked out, valid credential or not
        assert r.json()["error"]["details"]["bucket"] == "authfail"
        spoof = api.get("/api/incidents", headers={"Authorization": "Bearer " + VERA, "X-Forwarded-For": "203.0.113.9"}); assert spoof.status_code == 429     # cannot dodge it by naming another address
        clk.advance(60); assert call(api, "GET", "/api/incidents", "viewer").status_code == 200
    assert len(audit_rows(db, "AUTH_LOCKOUT")) == 1


def test_forwarded_for_is_honoured_only_when_explicitly_trusted(db, pg_url):
    with client(pg_url, rate_enabled=True, trust_forwarded_for=True, limits={"read": 50, "write": 50, "ingest": 50, "heavy": 50, "ws": 50, "authfail": 2}) as api:
        for _ in range(2): api.get("/api/incidents", headers={"Authorization": "Bearer nope-nope-nope-nope", "X-Forwarded-For": "198.51.100.1"})
        assert api.get("/api/incidents", headers={"Authorization": "Bearer " + VERA, "X-Forwarded-For": "198.51.100.1"}).status_code == 429
        assert api.get("/api/incidents", headers={"Authorization": "Bearer " + VERA, "X-Forwarded-For": "198.51.100.2"}).status_code == 200


# =============================================================== request signing
def signed(api, method, path, body=None, *, key=("k1", SECRET1), token=ENGINE, now=None, nonce=None, query="", extra=None, content=None):
    raw = json.dumps(body).encode() if body is not None else (content or b"")
    h = {"Authorization": "Bearer " + token, "Content-Type": "application/json", **signing.sign_request(key[0], key[1], method, path, query=query, body=raw, now=now if now is not None else T0.timestamp(), nonce=nonce)}
    h.update(extra or {})
    return api.request(method, path + ("?" + query if query else ""), content=raw, headers=h)


def test_signing_vector_is_frozen():
    assert signing.canonical_string("post", "/api/events", "b=2&a=1&c=%20", 1700000000, "N" * 20, b'{"x":1}') == \
        "II-HMAC-SHA256-V1\nPOST\n/api/events\na=1&b=2&c=%20\n1700000000\nNNNNNNNNNNNNNNNNNNNN\n5041bf1f713df204784353e82f6a4a535931cb64f1f4b4a5aeaffcb720918b22"
    assert signing.sign("S" * 40, "POST", "/api/events", "b=2&a=1", 1700000000, "N" * 20, b'{"x":1}') == "8b5eab7e82d0f4a883fce953c9aa9459bbfc91539a4d587a144dfc5fc1e76c14"


def event(i=0):
    e = GOLDEN(); e["event_id"] = U(); e["correlation_id"] = U(); return e


def test_a_correctly_signed_request_is_accepted_and_the_body_arrives_intact(db, pg_url):
    with client(pg_url) as api:
        e = event(); r = signed(api, "POST", "/api/events", e)
        assert r.status_code in (200, 201), r.text
        assert db.execute("SELECT count(*) c FROM incident_events WHERE event_id=%s", (e["event_id"],)).fetchone()["c"] == 1


def test_a_principal_with_keys_must_sign_every_request(db, pg_url):
    with client(pg_url) as api:
        r = api.post("/api/events", json=event(), headers={"Authorization": "Bearer " + ENGINE}); assert_error(r, 401, "SIGNATURE_REQUIRED")
        h = {"Authorization": "Bearer " + ENGINE, "X-II-Signature": "0" * 64}; assert_error(api.post("/api/events", json=event(), headers=h), 401, "SIGNATURE_REQUIRED")


@pytest.mark.parametrize("what", ["body", "path", "query", "method", "wrong-secret", "unknown-key", "other-principals-key"])
def test_signature_binds_body_path_query_method_and_key(db, pg_url, what):
    with client(pg_url) as api:
        e = event(); raw = json.dumps(e).encode()
        sig = signing.sign_request("k1", SECRET1, "POST", "/api/events", query="a=1", body=raw, now=T0.timestamp(), nonce="n" * 24)
        h = {"Authorization": "Bearer " + ENGINE, "Content-Type": "application/json", **sig}
        path, query, content, method = "/api/events", "a=1", raw, "POST"
        if what == "body": content = json.dumps({**e, "event_id": U()}).encode()
        if what == "path": h.update(signing.sign_request("k1", SECRET1, "POST", "/api/other-endpoint", query="a=1", body=raw, now=T0.timestamp(), nonce="m" * 24))          # valid signature, but for another path
        if what == "query": query = "a=2"
        if what == "wrong-secret": h.update(signing.sign_request("k1", "z" * 40, "POST", "/api/events", query="a=1", body=raw, now=T0.timestamp(), nonce="m" * 24))
        if what == "unknown-key": h.update(signing.sign_request("k9", SECRET1, "POST", "/api/events", query="a=1", body=raw, now=T0.timestamp(), nonce="m" * 24))
        if what == "other-principals-key": h.update(signing.sign_request("o1", SECRET1, "POST", "/api/events", query="a=1", body=raw, now=T0.timestamp(), nonce="m" * 24))
        r = api.request("POST" if what != "method" else "PUT", path + "?" + query, content=content, headers=h)
        assert r.status_code in (401, 404, 405), r.text
        if what != "method": assert_error(r, 401, "SIGNATURE_INVALID")
        assert db.execute("SELECT count(*) c FROM incident_events WHERE event_id=%s", (e["event_id"],)).fetchone()["c"] == 0


def test_query_parameter_order_does_not_matter(db, pg_url):
    with client(pg_url) as api:
        r = signed(api, "GET", "/api/incidents", token=OPS, key=("o1", SECRET1), query="limit=5&status=DETECTED", nonce="q" * 24)
        assert r.status_code == 200, r.text
        h = {"Authorization": "Bearer " + OPS, **signing.sign_request("o1", SECRET1, "GET", "/api/incidents", query="status=DETECTED&limit=5", now=T0.timestamp(), nonce="r" * 24)}
        assert api.get("/api/incidents?limit=5&status=DETECTED", headers=h).status_code == 200


@pytest.mark.parametrize("skew,ok", [(0, True), (299, True), (-299, True), (301, False), (-301, False), (86400, False)])
def test_timestamp_tolerance(db, pg_url, skew, ok):
    with client(pg_url) as api:
        r = signed(api, "POST", "/api/events", event(), now=T0.timestamp() + skew)
        assert (r.status_code in (200, 201)) == ok, r.text
        if not ok: assert_error(r, 401, "SIGNATURE_STALE")


@pytest.mark.parametrize("hdr,val", [("X-II-Timestamp", "abc"), ("X-II-Timestamp", "-5"), ("X-II-Nonce", "short"), ("X-II-Nonce", "bad nonce with spaces!!"), ("X-II-Signature", "XYZ"), ("X-II-Signature", "A" * 64)])
def test_malformed_signature_headers_are_rejected_cleanly(db, pg_url, hdr, val):
    with client(pg_url) as api:
        r = signed(api, "POST", "/api/events", event(), extra={hdr: val}); assert r.status_code == 401 and r.json()["error"]["code"] == "SIGNATURE_INVALID", r.text


def test_a_replayed_signed_request_is_rejected_and_stored_once(db, pg_url):
    with client(pg_url) as api:
        e = event(); raw = json.dumps(e).encode()
        h = {"Authorization": "Bearer " + ENGINE, "Content-Type": "application/json", **signing.sign_request("k1", SECRET1, "POST", "/api/events", body=raw, now=T0.timestamp(), nonce="p" * 24)}
        assert api.post("/api/events", content=raw, headers=h).status_code in (200, 201)
        r = api.post("/api/events", content=raw, headers=h); assert_error(r, 401, "REPLAY_REJECTED")
        assert signed(api, "POST", "/api/events", e).status_code in (200, 201)                                   # a fresh nonce for the same event is the idempotent redelivery path
        assert db.execute("SELECT count(*) c FROM incident_events WHERE event_id=%s", (e["event_id"],)).fetchone()["c"] == 1


def test_concurrent_replays_of_one_signed_request_succeed_exactly_once(db, pg_url):
    with client(pg_url) as api:
        e = event(); raw = json.dumps(e).encode()
        h = {"Authorization": "Bearer " + ENGINE, "Content-Type": "application/json", **signing.sign_request("k1", SECRET1, "POST", "/api/events", body=raw, now=T0.timestamp(), nonce="c" * 24)}
        codes, lock = [], threading.Lock()
        def go():
            r = api.post("/api/events", content=raw, headers=h)
            with lock: codes.append((r.status_code, r.json().get("error", {}).get("code")))
        ts = [threading.Thread(target=go) for _ in range(20)]; [t.start() for t in ts]; [t.join(60) for t in ts]
        assert sum(1 for s, _ in codes if s in (200, 201)) == 1 and sum(1 for s, c in codes if (s, c) == (401, "REPLAY_REJECTED")) == 19, codes


def test_replay_protection_survives_an_api_restart(db, pg_url):
    e = event(); raw = json.dumps(e).encode()
    h = {"Authorization": "Bearer " + ENGINE, "Content-Type": "application/json", **signing.sign_request("k1", SECRET1, "POST", "/api/events", body=raw, now=T0.timestamp(), nonce="s" * 24)}
    with client(pg_url) as a1: assert a1.post("/api/events", content=raw, headers=h).status_code in (200, 201)
    with client(pg_url) as a2: assert_error(a2.post("/api/events", content=raw, headers=h), 401, "REPLAY_REJECTED")


def test_a_rejected_signature_does_not_consume_the_nonce(db, pg_url):
    with client(pg_url) as api:
        e = event(); raw = json.dumps(e).encode(); nonce = "d" * 24
        bad = {"Authorization": "Bearer " + ENGINE, "Content-Type": "application/json", **signing.sign_request("k1", "w" * 40, "POST", "/api/events", body=raw, now=T0.timestamp(), nonce=nonce)}
        assert_error(api.post("/api/events", content=raw, headers=bad), 401, "SIGNATURE_INVALID")
        good = {"Authorization": "Bearer " + ENGINE, "Content-Type": "application/json", **signing.sign_request("k1", SECRET1, "POST", "/api/events", body=raw, now=T0.timestamp(), nonce=nonce)}
        assert api.post("/api/events", content=raw, headers=good).status_code in (200, 201)


def test_nonces_are_per_actor_and_expired_ones_are_purged_at_startup(db, pg_url):
    with client(pg_url) as api:
        signed(api, "GET", "/api/incidents", token=OPS, key=("o1", SECRET1), nonce="z" * 24)
        assert signed(api, "POST", "/api/events", event(), nonce="z" * 24).status_code in (200, 201)             # same nonce string, different actor: independent
        assert db.execute("SELECT count(*) c FROM request_nonces").fetchone()["c"] == 2
    db.execute("UPDATE request_nonces SET expires_at = now() - interval '1 hour' WHERE actor='ops'")
    with client(pg_url): pass
    assert [r["actor"] for r in db.execute("SELECT actor FROM request_nonces").fetchall()] == ["intelligence-engine"]


def test_key_rotation_old_and_new_keys_work_together_then_the_old_one_is_retired(db, pg_url):
    with client(pg_url) as api:                                                                                   # both keys configured: rollout window
        assert signed(api, "POST", "/api/events", event(), key=("k1", SECRET1)).status_code in (200, 201)
        assert signed(api, "POST", "/api/events", event(), key=("k2", SECRET2)).status_code in (200, 201)
    only_new = {**BASE, ENGINE: Principal("intelligence-engine", "service", (("k2", SECRET2),))}
    with client(pg_url, tokens=only_new) as api:                                                                  # k1 removed: retired
        assert_error(signed(api, "POST", "/api/events", event(), key=("k1", SECRET1)), 401, "SIGNATURE_INVALID")
        assert signed(api, "POST", "/api/events", event(), key=("k2", SECRET2)).status_code in (200, 201)


def test_humans_are_not_asked_to_sign_and_roles_can_be_required_to_sign(db, pg_url):
    with client(pg_url) as api:
        assert call(api, "GET", "/api/incidents", "viewer").status_code == 200                                    # browser path: bearer token only
    with pytest.raises(RuntimeError, match="signing_keys"):                                                      # policy says services must sign but one has no key: refuse to start
        app_for(pg_url, tokens={**BASE, "tok-engine-unsigned-000": Principal("engine2", "service")}, require_signing_roles=("service",))
    with client(pg_url, require_signing_roles=("service",)) as api:
        assert call(api, "GET", "/api/incidents", "viewer").status_code == 200
        assert signed(api, "POST", "/api/events", event()).status_code in (200, 201)


def test_signing_configuration_is_validated_and_never_echoes_a_secret():
    ok = {"tok-service-0000000000": {"actor": "svc", "role": "service", "signing_keys": {"k1": "s" * 32}}}
    assert load_tokens(json.dumps(ok))["tok-service-0000000000"].signing_keys == (("k1", "s" * 32),)
    for bad in ({"k1": "short"}, {"bad id!": "s" * 32}, {"a": "s" * 32, "b": "t" * 32, "c": "u" * 32, "d": "v" * 32}, ["k1"]):
        with pytest.raises(RuntimeError) as ei: load_tokens(json.dumps({"tok-service-0000000000": {"actor": "svc", "role": "service", "signing_keys": bad}}))
        assert "short" not in str(ei.value) or bad == {"k1": "short"}
        assert "s" * 32 not in str(ei.value)
    assert "s" * 32 not in repr(load_tokens(json.dumps(ok))["tok-service-0000000000"])


# =============================================================== size and shape limits
def test_oversized_bodies_are_413_by_declared_length_and_while_streaming(db, pg_url):
    with client(pg_url, max_body_bytes=2000) as api:
        h = {"Authorization": "Bearer " + TOK["responder"], "Content-Type": "application/json", "Idempotency-Key": K()}
        r = api.post("/api/incidents", content=json.dumps({"title": "x", "padding": "p" * 5000}).encode(), headers=h); assert_error(r, 413, "REQUEST_TOO_LARGE")
        gen = (b"x" * 500 for _ in range(10))                                                                      # no Content-Length: chunked
        r = api.post("/api/incidents", content=gen, headers=h); assert_error(r, 413, "REQUEST_TOO_LARGE")
        ok = api.post("/api/incidents", content=json.dumps({"title": "fits", "priority": "LOW"}).encode(), headers=h); assert ok.status_code == 201


def test_json_nesting_bomb_is_a_clean_400_not_a_500_and_normal_nesting_is_unaffected(db, pg_url):
    with client(pg_url) as api:
        h = {"Authorization": "Bearer " + TOK["responder"], "Content-Type": "application/json", "Idempotency-Key": K()}
        for body in (b"[" * 200_000, b'{"a":' * 5000 + b"1" + b"}" * 5000):
            r = api.post("/api/incidents", content=body, headers=h); assert_error(r, 400, "VALIDATION_ERROR"); assert "nesting" in r.json()["error"]["message"]
        assert "nesting" not in api.post("/api/incidents", content=b'{"title":"x","priority":"LOW","a":' + b"[" * 20 + b"]" * 20 + b"}", headers={**h, "Idempotency-Key": K()}).text
        tricky = json.dumps({"title": "[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[[", "priority": "LOW"})                # brackets inside a string are not nesting
        assert api.post("/api/incidents", content=tricky.encode(), headers={**h, "Idempotency-Key": K()}).status_code == 201


def test_websocket_rejects_oversized_messages_and_floods(db, pg_url):
    from starlette.websockets import WebSocketDisconnect
    with client(pg_url, ws_max_message_bytes=200, ws_max_messages_per_10s=5) as api:
        iid = new_incident(api)["incident_id"]
        with pytest.raises(WebSocketDisconnect) as ei:
            with api.websocket_connect(f"/ws/incidents/{iid}") as ws:
                ws.send_json({"type": "auth", "token": VERA})
                ws.send_text("x" * 500)
                for _ in range(5): ws.receive_json()
        assert ei.value.code == 1009
        with pytest.raises(WebSocketDisconnect) as ei:
            with api.websocket_connect(f"/ws/incidents/{iid}") as ws:
                ws.send_json({"type": "auth", "token": VERA})
                for _ in range(20): ws.send_json({"type": "ping"})
                for _ in range(40): ws.receive_json()
        assert ei.value.code == 4429


def test_websocket_connection_attempts_are_rate_limited_per_identity_and_failures_lock_out(db, pg_url):
    from starlette.websockets import WebSocketDisconnect
    with client(pg_url, rate_enabled=True, limits={"read": 99, "write": 99, "ingest": 99, "heavy": 99, "ws": 2, "authfail": 2}) as api:
        iid = new_incident(api, role="responder")["incident_id"]
        for _ in range(2):
            with api.websocket_connect(f"/ws/incidents/{iid}") as ws:
                ws.send_json({"type": "auth", "token": VERA}); assert ws.receive_json()
        with pytest.raises(WebSocketDisconnect) as ei:
            with api.websocket_connect(f"/ws/incidents/{iid}") as ws:
                ws.send_json({"type": "auth", "token": VERA}); ws.receive_json()
        assert ei.value.code == 4429
        for _ in range(2):
            with pytest.raises(WebSocketDisconnect):
                with api.websocket_connect(f"/ws/incidents/{iid}") as ws:
                    ws.send_json({"type": "auth", "token": "wrong-token-wrong-token"}); ws.receive_json()
        with pytest.raises(WebSocketDisconnect) as ei:                                                              # locked out: even a valid token is refused now
            with api.websocket_connect(f"/ws/incidents/{iid}") as ws:
                ws.send_json({"type": "auth", "token": ALICE}); ws.receive_json()
        assert ei.value.code == 4429


# =============================================================== observability
def test_security_events_are_audited_once_listed_for_admins_only_and_leak_no_credentials(db, pg_url, caplog):
    caplog.set_level(logging.WARNING, logger="ii_platform.security")
    with client(pg_url, rate_enabled=True, limits={"read": 2, "write": 50, "ingest": 50, "heavy": 50, "ws": 50, "authfail": 50}) as api:
        for _ in range(6): call(api, "GET", "/api/incidents", "viewer")                                             # 4 rejected requests ...
        assert len(audit_rows(db, "RATE_LIMITED")) == 1                                                            # ... but ONE audit row for the window
        raw = json.dumps(event()).encode()
        bad = {"Authorization": "Bearer " + ENGINE, "Content-Type": "application/json", **signing.sign_request("k1", "w" * 40, "POST", "/api/events", body=raw, now=T0.timestamp(), nonce="e" * 24)}
        api.post("/api/events", content=raw, headers=bad)
        api.get("/api/incidents", headers={"Authorization": "Bearer secret-attempt-should-not-be-logged"})
        feed = call(api, "GET", "/api/security/events", "admin"); assert feed.status_code == 200
        kinds = {x["action"] for x in feed.json()["items"]}
        assert {"RATE_LIMITED", "SIGNATURE_INVALID"} <= kinds
        assert [x["action"] for x in call(api, "GET", "/api/security/events?action=RATE_LIMITED", "admin").json()["items"]] == ["RATE_LIMITED"]
        assert call(api, "GET", "/api/security/events", "viewer").status_code in (403, 429)
    dump = json.dumps([dict(r, created_at=str(r["created_at"]), id=str(r["id"]), incident_id=str(r["incident_id"])) for r in db.execute("SELECT * FROM audit_log").fetchall()]) + caplog.text
    for secret in (SECRET1, SECRET2, "w" * 40, "secret-attempt-should-not-be-logged", VERA, ENGINE, raw.decode()[:60]):
        assert secret not in dump, secret[:12]
    assert "k1" in dump or "SIGNATURE_INVALID" in dump                                                                # the event itself is recorded, just not the credential


def test_authorization_denials_are_in_the_security_feed(db, pg_url):
    with client(pg_url) as api:
        assert call(api, "POST", "/api/scenarios/F01/runs", "responder", {"parameters": {}, "reason": "x"}, key=K()).status_code == 403
        items = call(api, "GET", "/api/security/events?action=AUTHZ_DENIED", "admin").json()["items"]
        assert items and items[0]["actor"] == "alice"


def test_no_signing_secret_or_token_appears_in_tracked_files():
    import subprocess
    files = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True).stdout.split()
    for f in files:
        if f.endswith(("env.example", "README.md", ".md")) or "docs" in f:
            t = (ROOT / f).read_text(errors="ignore")
            assert SECRET1 not in t and SECRET2 not in t


def test_an_oversized_declared_length_is_refused_without_reading_the_body():
    import asyncio
    from ii_platform.security.middleware import RequestGuard
    sent = []
    async def app(scope, receive, send): raise AssertionError("must not reach the application")
    async def receive(): raise AssertionError("must not read the body")
    async def send(m): sent.append(m)
    scope = {"type": "http", "method": "POST", "path": "/api/incidents", "headers": [(b"content-length", b"999999999"), (b"content-type", b"application/json")]}
    asyncio.run(RequestGuard(app, SecurityConfig(max_body_bytes=1000))(scope, receive, send))
    assert sent[0]["status"] == 413 and b"REQUEST_TOO_LARGE" in sent[1]["body"]


def test_the_demo_client_signs_against_a_real_server_that_requires_signatures(db, pg_url, monkeypatch):
    import importlib.util, socket, time, uvicorn
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app_for(pg_url, clock=lambda: datetime.now(timezone.utc), require_signing_roles=("service",), rate_enabled=True), host="127.0.0.1", port=port, log_level="warning"))
    th = threading.Thread(target=server.run, daemon=True); th.start()
    for _ in range(100):
        if server.started: break
        time.sleep(0.1)
    try:
        spec = importlib.util.spec_from_file_location("seed_incident_room", ROOT / "scripts/demo/seed_incident_room.py"); m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
        url = f"http://127.0.0.1:{port}"
        monkeypatch.delenv("II_SIGNING_KEY_ID", raising=False); monkeypatch.delenv("II_SIGNING_KEY", raising=False)
        with pytest.raises(SystemExit, match="SIGNATURE_REQUIRED"): m.call(url, ENGINE, "POST", "/api/events", event())
        monkeypatch.setenv("II_SIGNING_KEY_ID", "k1"); monkeypatch.setenv("II_SIGNING_KEY", SECRET1)
        assert m.call(url, ENGINE, "POST", "/api/events", event())["outcome"] == "CREATED"
        assert db.execute("SELECT count(*) c FROM request_nonces WHERE actor='intelligence-engine'").fetchone()["c"] == 1
    finally:
        server.should_exit = True; th.join(timeout=10)


def test_the_whoami_endpoint_is_under_the_same_controls_as_every_other(db, pg_url):
    with client(pg_url, rate_enabled=True, limits={"read": 2, "write": 9, "ingest": 9, "heavy": 9, "ws": 9, "authfail": 2}) as api:
        assert [call(api, "GET", "/api/meta/me", "viewer").status_code for _ in range(3)] == [200, 200, 429]                  # rate limited
        assert_error(api.get("/api/meta/me", headers={"Authorization": "Bearer " + OPS}), 401, "SIGNATURE_REQUIRED")          # a principal with keys must sign here too
    with client(pg_url, rate_enabled=True, limits={"read": 99, "write": 9, "ingest": 9, "heavy": 9, "ws": 9, "authfail": 2}) as api:
        for _ in range(2): api.get("/api/meta/me", headers={"Authorization": "Bearer nope-nope-nope-nope"})
        assert_error(call(api, "GET", "/api/meta/me", "viewer"), 429, "RATE_LIMITED")                                         # failed-auth lockout applies


def test_every_route_except_health_is_behind_the_rate_limiter(db, pg_url):
    """With every budget at 0 a valid admin token must get 429 from EVERY documented route: none can bypass the controls (this is the check that caught /api/meta/me)."""
    zero = {"read": 0, "write": 0, "ingest": 0, "heavy": 0, "ws": 0, "authfail": 50}
    with client(pg_url, rate_enabled=True, limits=zero) as api:
        routes = [(m.upper(), p) for p, ops in api.app.openapi()["paths"].items() for m in ops if p != "/health"]
        assert len(routes) > 40
        free = []
        for method, path in routes:
            url = path.replace("{incident_id}", U()).replace("{task_id}", U()).replace("{action_id}", U()).replace("{scenario_id}", "F01").replace("{run_id}", U())
            r = api.request(method, url, json={} if method != "GET" else None, headers={"Authorization": "Bearer " + TOK["admin"], "Idempotency-Key": K()})
            if r.status_code != 429: free.append((method, path, r.status_code))
        assert not free, free
