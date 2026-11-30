"""Stage 11 - realtime collaboration: WebSockets + Redis Pub/Sub fan-out, PostgreSQL stays the source of truth.
Real uvicorn server, real Redis (a throw-away redis-server process), real WebSocket clients, real Chromium for the two-browser test."""
import json, os, re, shutil, socket, subprocess, threading, time, urllib.request
import pytest
from api_helpers import PRINCIPALS, TOK, U
from ii_platform.api.app import Settings, create_app
from websockets.sync.client import connect
from websockets.exceptions import ConnectionClosed

HAVE_REDIS = shutil.which("redis-server") is not None
needs_redis = pytest.mark.skipif(not HAVE_REDIS and os.environ.get("II_REQUIRE_REDIS") != "1", reason="redis-server not installed")


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0)); return s.getsockname()[1]


class RedisProc:
    def __init__(self, port=None):
        self.port = port or free_port(); self.p = None
    def start(self):
        assert HAVE_REDIS, "redis-server missing"
        self.p = subprocess.Popen(["redis-server", "--port", str(self.port), "--bind", "127.0.0.1", "--save", "", "--appendonly", "no"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(100):
            try:
                with socket.create_connection(("127.0.0.1", self.port), 0.2): return self
            except OSError: time.sleep(0.05)
        raise RuntimeError("redis did not start")
    def stop(self):
        if self.p: self.p.kill(); self.p.wait(); self.p = None
    @property
    def url(self): return f"redis://127.0.0.1:{self.port}/0"


@pytest.fixture
def redis_proc():
    if not HAVE_REDIS:
        if os.environ.get("II_REQUIRE_REDIS") == "1": pytest.fail("redis-server missing")
        pytest.skip("redis-server not installed")
    r = RedisProc().start(); yield r; r.stop()


def start_server(pg_url, redis_url, poll=30.0, max_clients=200):
    import uvicorn
    port = free_port()
    s = uvicorn.Server(uvicorn.Config(create_app(Settings(database_url=pg_url, tokens=PRINCIPALS, redis_url=redis_url, ws_poll_seconds=poll, ws_max_clients=max_clients)),
                                      host="127.0.0.1", port=port, log_level="error"))
    th = threading.Thread(target=s.run, daemon=True); th.start()
    for _ in range(100):
        if s.started: break
        time.sleep(0.1)
    assert s.started
    return s, th, f"http://127.0.0.1:{port}"


@pytest.fixture
def server(db, pg_url, redis_proc):
    s, th, url = start_server(pg_url, redis_proc.url, poll=30.0)             # poll 30 s: anything received sooner than that CAME THROUGH REDIS
    wait_redis(url); yield url
    s.should_exit = True; th.join(10)


def http(url, method, path, role="responder", body=None, key=None, ok=True):
    h = {"Authorization": f"Bearer {TOK[role]}", "Content-Type": "application/json"}
    if key: h["Idempotency-Key"] = key
    req = urllib.request.Request(url + path, method=method, headers=h, data=None if body is None else json.dumps(body).encode())
    try:
        with urllib.request.urlopen(req, timeout=15) as r: return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        if ok: raise
        return e.code, json.loads(e.read())


def wait_redis(url, want=True, timeout=8):
    end = time.time() + timeout
    while time.time() < end:
        if http(url, "GET", "/api/meta/realtime", "viewer")[1]["redis_connected"] == want: return
        time.sleep(0.1)
    raise AssertionError(f"redis_connected never became {want}")


def new_incident(url, title="rt"):
    return http(url, "POST", "/api/incidents", body={"title": title, "priority": "HIGH", "affected_services": ["svc-a"]}, key="key-" + U())[1]["incident"]


def ws(url, path, role="viewer", token=None, auth=True):
    c = connect(url.replace("http", "ws") + path, open_timeout=5)
    if auth:
        try: c.send(json.dumps({"type": "auth", "token": token or TOK[role]}))
        except ConnectionClosed: pass                                      # the server may already have closed (bad path) - the close code is asserted by the caller
    return c


def recv(c, timeout=5):
    return json.loads(c.recv(timeout=timeout))


def recv_events(c, n, timeout=6):
    """n 'event' messages (skips hello/heartbeat)."""
    got, end = [], time.time() + timeout
    while len(got) < n:
        left = end - time.time()
        assert left > 0, f"only {len(got)}/{n} events: {got}"
        m = recv(c, left)
        if m["type"] == "event": got.append(m["event"])
    return got


def nothing_for(c, seconds):
    end = time.time() + seconds
    while time.time() < end:
        try: m = json.loads(c.recv(timeout=max(0.05, end - time.time())))
        except TimeoutError: return
        assert m["type"] in ("hello", "heartbeat", "pong"), f"unexpected {m}"


def expect_close(c, code):
    try:
        while True: c.recv(timeout=5)
    except ConnectionClosed as e:
        assert e.rcvd.code == code, e.rcvd
        return


# ================================================================ auth / protocol
@needs_redis
def test_ws_requires_auth_first_message_and_rejects_bad_input(server):
    inc = new_incident(server)
    c = ws(server, f"/ws/incidents/{inc['incident_id']}", token="x" * 24); expect_close(c, 4401)               # unknown token
    c = connect(server.replace("http", "ws") + f"/ws/incidents/{inc['incident_id']}"); c.send("not json"); expect_close(c, 4401)
    expect_close(ws(server, "/ws/incidents/not-a-uuid"), 4400)
    expect_close(ws(server, f"/ws/incidents/{U()}"), 4404)
    c = ws(server, f"/ws/incidents/{inc['incident_id']}", "viewer"); h = recv(c); assert h["type"] == "hello" and h["last_sequence"] == inc["last_sequence"]; c.close()


@needs_redis
def test_machine_role_without_read_permission_is_refused_and_denial_is_audited(server, db):
    inc = new_incident(server)
    expect_close(ws(server, f"/ws/incidents/{inc['incident_id']}", "service"), 4403)       # 'service' may ingest but not read
    expect_close(ws(server, "/ws/feed", "service"), 4403)
    n = db.execute("SELECT count(*) c FROM audit_log WHERE action='AUTHZ_DENIED' AND target LIKE 'WS %'").fetchone()["c"]
    assert n == 2


@needs_redis
def test_unauthenticated_connection_that_never_authenticates_is_closed(server, monkeypatch):
    import ii_platform.api.ws as wsmod
    monkeypatch.setattr(wsmod, "AUTH_TIMEOUT", 1.0)
    inc = new_incident(server)
    c = connect(server.replace("http", "ws") + f"/ws/incidents/{inc['incident_id']}")        # no auth message at all
    t0 = time.time(); expect_close(c, 4401); assert time.time() - t0 < 4


# ================================================================ Stage 11 core
@needs_redis
def test_browser_a_changes_incident_client_b_receives_it_via_redis_not_polling(server):
    inc = new_incident(server); iid = inc["incident_id"]
    b = ws(server, f"/ws/incidents/{iid}", "viewer"); assert recv(b)["type"] == "hello"
    got = recv_events(b, 1)                                                                    # catch-up of the creation event
    assert got[0]["event_type"] == "INCIDENT_CREATED" and got[0]["sequence"] == 1
    t0 = time.time()
    http(server, "PATCH", f"/api/incidents/{iid}/status", "responder", {"status": "ACKNOWLEDGED"})
    ev = recv_events(b, 1, timeout=4)[0]
    assert time.time() - t0 < 4 < 30                                                           # poll interval is 30 s => this was pushed
    assert ev["event_type"] == "INCIDENT_STATUS_CHANGED" and ev["payload"]["to_status"] == "ACKNOWLEDGED" and ev["sequence"] == 2 and ev["actor"] == "alice"
    tl = http(server, "GET", f"/api/incidents/{iid}/timeline", "viewer")[1]["events"]           # persisted: the pushed event is already durable and identical
    assert [e for e in tl if e["sequence"] == 2][0]["event_id"] == ev["event_id"]
    b.close()


@needs_redis
def test_two_clients_see_the_same_gapless_ordered_stream_for_status_task_comment_and_evidence(server):
    inc = new_incident(server); iid = inc["incident_id"]
    a, b = ws(server, f"/ws/incidents/{iid}", "viewer"), ws(server, f"/ws/incidents/{iid}", "admin")
    for c in (a, b): assert recv(c)["type"] == "hello"
    ra, rb = [], []
    ra += recv_events(a, 1); rb += recv_events(b, 1)
    http(server, "PATCH", f"/api/incidents/{iid}/status", "responder", {"status": "ACKNOWLEDGED"})
    t = http(server, "POST", f"/api/incidents/{iid}/tasks", "responder", {"title": "restart", "assignee": "bob"}, key="key-" + U())[1]["task"]
    http(server, "PATCH", f"/api/tasks/{t['task_id']}", "responder", {"status": "IN_PROGRESS", "expected_version": t["version"]})
    http(server, "POST", f"/api/incidents/{iid}/comments", "responder", {"body": "looking"}, key="key-" + U())
    from test_reconnect import evidence_event
    code, body = http(server, "POST", "/api/events", "service", evidence_event(iid), ok=False)
    assert code in (200, 201), body                                                              # live evidence updates are really exercised
    n_more = 5
    ra += recv_events(a, n_more); rb += recv_events(b, n_more)
    assert [e["sequence"] for e in ra] == list(range(1, len(ra) + 1)) and ra == rb                # gapless, ordered, identical for both browsers
    kinds = [e["event_type"] for e in ra]
    for k in ("INCIDENT_STATUS_CHANGED", "TASK_CREATED", "TASK_UPDATED", "COMMENT_ADDED", "EVIDENCE_ADDED"): assert k in kinds, kinds
    assert len({e["event_id"] for e in ra}) == len(ra)                                          # no duplicates
    a.close(); b.close()


@needs_redis
def test_failed_command_broadcasts_nothing_because_nothing_committed(server):
    inc = new_incident(server); iid = inc["incident_id"]
    c = ws(server, f"/ws/incidents/{iid}", "viewer"); recv(c); recv_events(c, 1)
    code, _ = http(server, "PATCH", f"/api/incidents/{iid}/status", "responder", {"status": "RESOLVED"}, ok=False)    # illegal edge DETECTED->RESOLVED
    assert code == 409
    code, _ = http(server, "PATCH", f"/api/incidents/{iid}/status", "viewer", {"status": "ACKNOWLEDGED"}, ok=False); assert code == 403
    nothing_for(c, 1.5)
    assert http(server, "GET", f"/api/incidents/{iid}", "viewer")[1]["incident"]["last_sequence"] == 1
    c.close()


@needs_redis
def test_redis_message_is_only_a_wakeup_it_cannot_inject_or_forge_events(server, redis_proc):
    import redis
    inc = new_incident(server); iid = inc["incident_id"]
    c = ws(server, f"/ws/incidents/{iid}", "viewer"); recv(c); recv_events(c, 1)
    r = redis.Redis.from_url(redis_proc.url)
    r.publish(f"ii:incident:{iid}", json.dumps({"type": "event", "event": {"sequence": 99, "event_type": "FORGED"}}))
    r.publish(f"ii:incident:{U()}", "1"); r.publish("ii:feed", "garbage")
    nothing_for(c, 1.5)                                                                           # client state is unchanged: data only ever comes from PostgreSQL
    c.close()


@needs_redis
def test_catch_up_with_after_sequence_returns_only_missing_events_in_order(server):
    inc = new_incident(server); iid = inc["incident_id"]
    http(server, "PATCH", f"/api/incidents/{iid}/status", "responder", {"status": "ACKNOWLEDGED"})
    http(server, "POST", f"/api/incidents/{iid}/comments", "responder", {"body": "c1"}, key="key-" + U())
    http(server, "POST", f"/api/incidents/{iid}/comments", "responder", {"body": "c2"}, key="key-" + U())
    c = ws(server, f"/ws/incidents/{iid}?after_sequence=2", "viewer"); h = recv(c)
    assert h["after_sequence"] == 2 and h["last_sequence"] == 4
    assert [e["sequence"] for e in recv_events(c, 2)] == [3, 4]
    nothing_for(c, 1.0); c.close()


@needs_redis
def test_feed_announces_new_and_changed_incidents(server):
    f = ws(server, "/ws/feed", "viewer"); assert recv(f)["type"] == "hello"
    inc = new_incident(server, "fresh")
    seen = {}
    end = time.time() + 5
    while time.time() < end and inc["incident_id"] not in seen:
        m = recv(f, 5)
        if m["type"] in ("snapshot", "change"): seen[m["incident"]["incident_id"]] = m["incident"]
    assert seen[inc["incident_id"]]["title"] == "fresh" and seen[inc["incident_id"]]["last_sequence"] == 1
    http(server, "PATCH", f"/api/incidents/{inc['incident_id']}/status", "responder", {"status": "ACKNOWLEDGED"})
    while True:
        m = recv(f, 5)
        if m["type"] == "change" and m["incident"]["incident_id"] == inc["incident_id"]:
            assert m["incident"]["status"] == "ACKNOWLEDGED"; break
    f.close()


def test_connection_cap_is_enforced(db, pg_url, redis_proc):
    s, th, url = start_server(pg_url, redis_proc.url, max_clients=2)
    try:
        inc = new_incident(url); iid = inc["incident_id"]
        a, b = ws(url, f"/ws/incidents/{iid}"), ws(url, f"/ws/incidents/{iid}")
        recv(a); recv(b)
        c = ws(url, f"/ws/incidents/{iid}"); recv(c); expect_close(c, 4429)
        a.close(); b.close()
    finally:
        s.should_exit = True; th.join(10)


# ================================================================ Redis interruption
@needs_redis
def test_redis_outage_never_breaks_or_loses_durable_changes_and_clients_recover_via_db_poll(db, pg_url, redis_proc):
    s, th, url = start_server(pg_url, redis_proc.url, poll=1.0)
    try:
        wait_redis(url)
        inc = new_incident(url); iid = inc["incident_id"]
        c = ws(url, f"/ws/incidents/{iid}", "viewer"); recv(c); recv_events(c, 1)
        redis_proc.stop()                                                                        # ---- Redis dies
        wait_redis(url, False)
        t0 = time.time()
        code, body = http(url, "PATCH", f"/api/incidents/{iid}/status", "responder", {"status": "ACKNOWLEDGED"})
        assert code == 200 and body["incident"]["status"] == "ACKNOWLEDGED"                      # the command still succeeds
        code, _ = http(url, "POST", f"/api/incidents/{iid}/comments", "responder", {"body": "during outage"}, key="key-" + U()); assert code == 201
        assert time.time() - t0 < 8                                                              # a dead Redis does not stall requests
        row = db.execute("SELECT status, last_sequence FROM incidents WHERE id=%s", (iid,)).fetchone()
        assert row["status"] == "ACKNOWLEDGED" and row["last_sequence"] == 3                       # durable in PostgreSQL
        evs = recv_events(c, 2, timeout=8)                                                       # the connected client still gets them (DB poll fallback)
        assert [e["sequence"] for e in evs] == [2, 3]
        m = http(url, "GET", "/api/meta/realtime", "viewer")[1]
        assert m["mode"] == "db-poll-fallback" and m["publish_failures"] >= 1 and m["redis_connected"] is False
        fresh = ws(url, f"/ws/incidents/{iid}?after_sequence=1", "viewer"); recv(fresh)           # a NEW client can connect and catch up during the outage
        assert [e["sequence"] for e in recv_events(fresh, 2)] == [2, 3]; fresh.close()
        redis_proc.start()                                                                        # ---- Redis returns
        wait_redis(url, True, timeout=10)
        assert http(url, "GET", "/api/meta/realtime", "viewer")[1]["mode"] == "push"
        http(url, "POST", f"/api/incidents/{iid}/comments", "responder", {"body": "after"}, key="key-" + U())
        assert recv_events(c, 1, timeout=6)[0]["sequence"] == 4                                  # stream continues with no gap and no duplicate
        c.close()
    finally:
        s.should_exit = True; th.join(10)


def test_works_with_no_redis_configured_at_all(db, pg_url):
    s, th, url = start_server(pg_url, None, poll=0.5)
    try:
        inc = new_incident(url); iid = inc["incident_id"]
        c = ws(url, f"/ws/incidents/{iid}", "viewer"); recv(c); recv_events(c, 1)
        http(url, "PATCH", f"/api/incidents/{iid}/status", "responder", {"status": "ACKNOWLEDGED"})
        assert recv_events(c, 1, timeout=5)[0]["sequence"] == 2
        assert http(url, "GET", "/api/meta/realtime", "viewer")[1]["redis_configured"] is False
        c.close()
    finally:
        s.should_exit = True; th.join(10)


def test_publish_never_raises_and_circuit_breaks_when_redis_is_unreachable():
    from ii_platform.realtime import Bus
    b = Bus("redis://127.0.0.1:1/0")
    t0 = time.time()
    for _ in range(50): b.publish(["a"])
    assert b.publish_failures == 50 and b.published == 0 and time.time() - t0 < 3, (b.publish_failures, time.time() - t0)
    Bus(None).publish(["a"])                                                                      # disabled bus: no-op


def test_hub_notify_wakes_only_matching_waiters_and_enforces_cap():
    import asyncio
    from ii_platform.realtime import Hub
    async def go():
        h = Hub(max_clients=2)
        a, f = h.register("i1"), h.register(None)
        assert h.register("i2") is None
        h.notify("i2"); assert not a.is_set() and f.is_set()                                      # feed hears everything, i1 only its own
        h.notify("i1"); assert a.is_set()
        h.unregister("i1", a); assert h.clients == 1
    asyncio.run(go())


# ================================================================ two real browsers
try:
    from playwright.sync_api import expect, sync_playwright
    _PW = True
except Exception:                                                                # noqa: BLE001
    _PW = False


@pytest.fixture
def chromium():
    if not _PW:
        pytest.skip("playwright not installed")
    with sync_playwright() as p:
        try: b = p.chromium.launch(args=["--no-sandbox"])
        except Exception as e: pytest.skip(f"chromium unavailable: {e}")        # noqa: BLE001
        yield b; b.close()


def page(browser, url, iid, role, hash_="incident"):
    ctx = browser.new_context(viewport={"width": 1300, "height": 900})
    ctx.add_init_script(f"try{{sessionStorage.setItem('ii.token','{TOK[role]}')}}catch(e){{}}")
    pg = ctx.new_page(); pg.errors = []
    pg.on("pageerror", lambda e: pg.errors.append(str(e)))
    pg.on("console", lambda m: pg.errors.append(m.text) if m.type == "error" else None)
    pg.goto(f"{url}/ui/#/{hash_}/{iid}" if iid else f"{url}/ui/#/incidents"); return ctx, pg


@needs_redis
def test_browser_a_acts_browser_b_updates_without_refresh_status_task_comment(server, chromium):
    inc = new_incident(server); iid = inc["incident_id"]
    ca, a = page(chromium, server, iid, "responder"); cb, b = page(chromium, server, iid, "viewer")
    for p in (a, b):
        p.wait_for_selector("#inc-title"); expect(p.locator("#live-state")).to_have_text("Live")                    # CSP allows the same-origin WebSocket
    b.evaluate("window.__marker = 'same-page-instance'")                                                              # proves B is never reloaded
    a.click("button[data-to=ACKNOWLEDGED]")
    expect(b.locator(".step.now")).to_have_text("ACKNOWLEDGED", timeout=4000)
    a.fill("#task-title", "restart db"); a.fill("#task-assignee", "bob"); a.click("text=Add task")
    expect(b.locator("#tasks li")).to_have_count(1, timeout=4000); assert "bob" in b.locator("#tasks").inner_text()
    a.fill("#comment-body", "hello from A"); a.click("text=Post comment")
    expect(b.locator("#comments li")).to_have_count(1, timeout=4000); assert "hello from A" in b.inner_text("#comments")
    assert b.evaluate("window.__marker") == "same-page-instance"
    assert a.errors == [] and b.errors == [], (a.errors, b.errors)
    ca.close(); cb.close()


@needs_redis
def test_incident_list_updates_live_when_another_user_creates_an_incident(server, chromium):
    cx, pg = page(chromium, server, None, "viewer")
    pg.wait_for_selector("#incident-list")
    new_incident(server, "created elsewhere")
    expect(pg.locator("#incident-list")).to_contain_text("created elsewhere", timeout=5000)
    cx.close()


def test_browser_survives_redis_outage_then_reconnect_catches_up(db, pg_url, redis_proc, chromium):
    s, th, url = start_server(pg_url, redis_proc.url, poll=1.0)
    try:
        wait_redis(url)
        inc = new_incident(url); iid = inc["incident_id"]
        cx, pg = page(chromium, url, iid, "viewer"); pg.wait_for_selector("#inc-title"); expect(pg.locator("#live-state")).to_have_text("Live")
        redis_proc.stop()
        http(url, "PATCH", f"/api/incidents/{iid}/status", "responder", {"status": "ACKNOWLEDGED"})                    # durable although Redis is down
        expect(pg.locator(".step.now")).to_have_text("ACKNOWLEDGED", timeout=8000)                                    # browser still updates (DB poll fallback)
        http(url, "POST", f"/api/incidents/{iid}/comments", "responder", {"body": "x"}, key="key-" + U())
        expect(pg.locator("#comments li")).to_have_count(1, timeout=8000)
        redis_proc.start(); wait_redis(url, True, 10)
        http(url, "PATCH", f"/api/incidents/{iid}/status", "responder", {"status": "TRIAGED"})
        expect(pg.locator(".step.now")).to_have_text("TRIAGED", timeout=6000)
        cx.close()
    finally:
        s.should_exit = True; th.join(10)
