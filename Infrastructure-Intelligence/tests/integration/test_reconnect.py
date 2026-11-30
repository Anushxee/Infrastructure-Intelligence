"""Stage 12 - reconnect / catch-up / idempotency / stale versions, and GATE G:
'Reconnect restores EXACT server state without missing/duplicate events.' Real server, real Redis, real WebSocket clients, real Chromium."""
import json, random, threading, time, urllib.request
import pytest
from api_helpers import TOK, U
from test_realtime import (HAVE_REDIS, RedisProc, _PW, chromium, expect, expect_close, http, needs_redis, new_incident, page, recv, recv_events, redis_proc,  # noqa: F401
                           server, start_server, wait_redis, ws)
from websockets.exceptions import ConnectionClosed


def evidence_event(iid, note="x"):
    """A REAL evidence event, built by the engine's own builder + pipeline helper (valid against the contract)."""
    from ii_intel.evidence import builders as B
    from ii_intel.rca import build_evidence_event
    ev = B.from_topology_edge({"edge_id": f"{note}->db:5432", "source": note, "target": "db", "remote_port": 5432, "status": "ACTIVE", "observed_connections": 3, "last_seen_at": "2026-10-03T08:00:00Z"})
    return build_evidence_event(ev, incident_id=iid, correlation_id=U(), occurred_at="2026-10-03T08:00:00Z")


def timeline(url, iid):
    return http(url, "GET", f"/api/incidents/{iid}/timeline?limit=1000", "viewer")[1]["events"]


def drive(url, iid):
    """status change, task, comment, ingested event - the four kinds of change of the Stage 12 scenario. Returns number of events produced."""
    http(url, "PATCH", f"/api/incidents/{iid}/status", "responder", {"status": "ACKNOWLEDGED"})
    http(url, "POST", f"/api/incidents/{iid}/tasks", "responder", {"title": "t1", "assignee": "bob"}, key="key-" + U())
    http(url, "POST", f"/api/incidents/{iid}/comments", "responder", {"body": "c1"}, key="key-" + U())
    code, body = http(url, "POST", "/api/events", "service", evidence_event(iid), ok=False)
    assert code in (200, 201), body
    return 4


# ================================================================ protocol level
@needs_redis
def test_stage12_scenario_two_clients_disconnect_one_change_everything_reconnect_catches_up_exactly(server):
    inc = new_incident(server); iid = inc["incident_id"]
    a, b = ws(server, f"/ws/incidents/{iid}", "viewer"), ws(server, f"/ws/incidents/{iid}", "viewer")                       # 1. open two clients
    for c in (a, b): recv(c)
    got_a, got_b = recv_events(a, 1), recv_events(b, 1)
    b.close()                                                                                                              # 2. disconnect one
    n = drive(server, iid)                                                                                                 # 3-6. status, task, comment, event
    got_a += recv_events(a, n)                                                                                             # the connected client got them live
    cursor = got_b[-1]["sequence"]
    b2 = ws(server, f"/ws/incidents/{iid}?after_sequence={cursor}", "viewer"); hello = recv(b2)                           # 7. reconnect with its cursor
    assert hello["after_sequence"] == cursor and hello["last_sequence"] == 1 + n
    got_b += recv_events(b2, n)                                                                                            # 8. catch up
    srv = timeline(server, iid)
    seqs = lambda evs: [e["sequence"] for e in evs]
    assert seqs(got_b) == seqs(srv) == list(range(1, n + 2))                                                               # 9. order exact
    assert [e["event_id"] for e in got_b] == [e["event_id"] for e in srv] and got_a == got_b                               # 10. no duplicates, identical to server and to the other client
    assert len({e["event_id"] for e in got_b}) == len(got_b)
    b2.close(); a.close()


@needs_redis
def test_reconnect_from_every_possible_cursor_returns_exactly_the_missing_suffix(server):
    inc = new_incident(server); iid = inc["incident_id"]; drive(server, iid)
    srv = timeline(server, iid); last = len(srv)
    for cursor in range(0, last + 1):
        c = ws(server, f"/ws/incidents/{iid}?after_sequence={cursor}", "viewer"); h = recv(c)
        assert h["last_sequence"] == last
        got = recv_events(c, last - cursor) if last > cursor else []
        assert [e["sequence"] for e in got] == list(range(cursor + 1, last + 1))
        assert got == srv[cursor:]                                                                                         # whole event bodies identical to the timeline
        c.close()


@needs_redis
def test_reconnect_storm_during_a_stream_of_writes_never_misses_or_duplicates(server):
    inc = new_incident(server); iid = inc["incident_id"]
    stop, errors = threading.Event(), []

    def writer():
        for i in range(25):
            try: http(server, "POST", f"/api/incidents/{iid}/comments", "responder", {"body": f"c{i}"}, key="key-" + U())
            except Exception as e: errors.append(e)                                                                         # noqa: BLE001
            time.sleep(random.random() * 0.03)
        stop.set()
    th = threading.Thread(target=writer); th.start()
    state, cursor = [], 0                                                                                                   # the client: applies events, reconnects at random
    while not (stop.is_set() and cursor >= http(server, "GET", f"/api/incidents/{iid}", "viewer")[1]["incident"]["last_sequence"]):
        c = ws(server, f"/ws/incidents/{iid}?after_sequence={cursor}", "viewer"); recv(c)
        t_end = time.time() + random.random() * 0.4
        while time.time() < t_end:
            try: m = json.loads(c.recv(timeout=0.1))
            except TimeoutError: continue
            if m["type"] == "event":
                assert m["event"]["sequence"] == cursor + 1, (m["event"]["sequence"], cursor)                              # never skipped, never repeated
                state.append(m["event"]); cursor = m["event"]["sequence"]
        c.close()
    th.join(); assert not errors
    srv = timeline(server, iid)
    assert state == srv and len(srv) == 26


@needs_redis
def test_cursor_ahead_of_server_is_told_to_resync_not_silently_ignored(server):
    inc = new_incident(server)
    expect_close(ws(server, f"/ws/incidents/{inc['incident_id']}?after_sequence=999", "viewer"), 4409)


# ================================================================ duplicate protection / idempotency / stale versions
@needs_redis
def test_duplicate_event_ingest_is_stored_and_broadcast_once(server):
    inc = new_incident(server); iid = inc["incident_id"]
    c = ws(server, f"/ws/incidents/{iid}", "viewer"); recv(c); recv_events(c, 1)
    ev = evidence_event(iid)
    c1, b1 = http(server, "POST", "/api/events", "service", ev, ok=False); c2, b2 = http(server, "POST", "/api/events", "service", ev, ok=False)
    assert c1 in (200, 201) and c2 == 200 and b2["outcome"] == "DUPLICATE"
    assert len(recv_events(c, 1)) == 1
    from test_realtime import nothing_for; nothing_for(c, 1.2)                                                              # the replay produced no second event
    assert len(timeline(server, iid)) == 2
    c.close()


@needs_redis
def test_lost_response_retry_with_the_same_idempotency_key_creates_exactly_one_comment(server):
    inc = new_incident(server); iid = inc["incident_id"]; key = "key-" + U()
    s1, r1 = http(server, "POST", f"/api/incidents/{iid}/comments", "responder", {"body": "once"}, key=key)                   # "response lost" on the way back
    s2, r2 = http(server, "POST", f"/api/incidents/{iid}/comments", "responder", {"body": "once"}, key=key)                   # client retries after reconnecting
    assert (s1, s2) == (201, 201) and r1["comment"]["comment_id"] == r2["comment"]["comment_id"]
    assert len(http(server, "GET", f"/api/incidents/{iid}/comments", "viewer")[1]["items"]) == 1 and len(timeline(server, iid)) == 2
    code, body = http(server, "POST", f"/api/incidents/{iid}/comments", "responder", {"body": "different"}, key=key, ok=False)
    assert code == 409 and body["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"


@needs_redis
def test_concurrent_retries_of_one_command_produce_one_effect(server):
    inc = new_incident(server); iid = inc["incident_id"]; key = "key-" + U(); out = []
    def go(): out.append(http(server, "POST", f"/api/incidents/{iid}/comments", "responder", {"body": "race"}, key=key, ok=False)[0])
    ts = [threading.Thread(target=go) for _ in range(12)]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert set(out) <= {201, 409}, out                                                                                       # 409 = IDEMPOTENCY_IN_PROGRESS, safe to retry
    assert len(http(server, "GET", f"/api/incidents/{iid}/comments", "viewer")[1]["items"]) == 1
    assert [e["sequence"] for e in timeline(server, iid)] == [1, 2]


@needs_redis
def test_stale_versions_are_rejected_with_the_current_version_and_emit_nothing(server):
    inc = new_incident(server); iid = inc["incident_id"]
    c = ws(server, f"/ws/incidents/{iid}", "viewer"); recv(c); recv_events(c, 1)
    http(server, "PATCH", f"/api/incidents/{iid}/status", "responder", {"status": "ACKNOWLEDGED", "expected_version": inc["version"]})
    recv_events(c, 1)
    code, body = http(server, "PATCH", f"/api/incidents/{iid}/status", "admin", {"status": "TRIAGED", "expected_version": inc["version"]}, ok=False)    # admin acts on a stale view
    assert code == 409 and body["error"]["code"] == "VERSION_CONFLICT" and body["error"]["details"]["current_version"] == inc["version"] + 1
    t = http(server, "POST", f"/api/incidents/{iid}/tasks", "responder", {"title": "t", "assignee": "bob"}, key="key-" + U())[1]["task"]; recv_events(c, 1)
    http(server, "PATCH", f"/api/tasks/{t['task_id']}", "responder", {"status": "IN_PROGRESS", "expected_version": t["version"]}); recv_events(c, 1)
    code, body = http(server, "PATCH", f"/api/tasks/{t['task_id']}", "admin", {"status": "DONE", "expected_version": t["version"]}, ok=False)
    assert code == 409 and body["error"]["code"] == "VERSION_CONFLICT"
    from test_realtime import nothing_for; nothing_for(c, 1.2)
    assert len(timeline(server, iid)) == 4
    c.close()


# ================================================================ GATE G (real browsers)
class Flaky:
    """Per-page control of the WebSocket: lets us cut and restore ONE browser's connection while its REST calls keep working.
    (Playwright's sync API deadlocks if a route is closed from inside its own handler, so offline connects are parked and settled from the test thread.)"""
    def __init__(self, page_):
        self.offline, self.routes, self.urls, self.parked, self.answer_4409_once = False, [], [], [], False
        page_.route_web_socket("**/ws/incidents/**", self.handle)
    def handle(self, route):
        self.urls.append(route.url)
        if self.offline or self.answer_4409_once:
            self.parked.append(route); return                                  # a hung connect: exactly what a dead network looks like
        route.connect_to_server(); self.routes.append(route)
    def cut(self):
        self.offline = True
        for r in self.routes:
            try: r.close(code=4500, reason="cut")
            except Exception: pass                                                                                          # noqa: BLE001
        self.routes.clear()
    def restore(self):
        self.offline = False
        for r in self.parked: r.close(code=4500, reason="half-open connection dies when the network returns")   # the client then reconnects for real, with its cursor
        self.parked.clear()
    def release_4409(self):
        self.answer_4409_once = False
        for r in self.parked: r.close(code=4409, reason="cursor ahead")
        self.parked.clear()


def dom_state(pg):
    return {"status": pg.locator(".step.now").inner_text(), "seqs": [int(x) for x in pg.locator("#timeline li").evaluate_all("els => els.map(e => e.getAttribute('data-seq'))")],
            "tasks": pg.locator("#tasks li").count(), "comments": pg.locator("#comments li").count()}


@needs_redis
def test_GATE_G_browser_reconnect_restores_exact_server_state_without_missing_or_duplicate_events(server, chromium):
    inc = new_incident(server); iid = inc["incident_id"]
    ca, a = page(chromium, server, iid, "responder"); cb, b = page(chromium, server, iid, "viewer")
    fb = Flaky(b); b.reload()
    for p in (a, b): p.wait_for_selector("#inc-title"); expect(p.locator("#live-state")).to_have_text("Live")
    b.evaluate("window.__marker = 1")                                                                                       # B is never reloaded from here on
    fb.cut()                                                                                                                # 2. disconnect browser B
    expect(b.locator("#live-state")).to_contain_text("Reconnecting", timeout=5000)
    a.click("button[data-to=ACKNOWLEDGED]")                                                                                 # 3. change status (browser A, through the UI)
    a.fill("#task-title", "restart db"); a.fill("#task-assignee", "bob"); a.click("text=Add task")                          # 4. add task
    a.fill("#comment-body", "from A"); a.click("text=Post comment")                                                         # 5. add comment
    code, _ = http(server, "POST", "/api/events", "service", evidence_event(iid), ok=False); assert code in (200, 201)      # 6. add event
    expect(a.locator("#timeline li")).to_have_count(5, timeout=5000)
    assert dom_state(b)["status"] == "DETECTED" and dom_state(b)["tasks"] == 0                                              # B really is stale while cut
    time.sleep(1.5)
    fb.restore()                                                                                                            # 7. reconnect
    expect(b.locator("#live-state")).to_have_text("Live", timeout=10000)
    expect(b.locator("#timeline li")).to_have_count(5, timeout=8000)                                                        # 8. catch up
    srv = timeline(server, iid); inc_now = http(server, "GET", f"/api/incidents/{iid}", "viewer")[1]["incident"]
    for pg in (a, b):                                                                                                       # 9-10. order, no duplicates, EXACT state
        s = dom_state(pg)
        assert s["seqs"] == [e["sequence"] for e in srv] == [1, 2, 3, 4, 5], s
        assert s["status"] == inc_now["status"] == "ACKNOWLEDGED" and s["tasks"] == 1 and s["comments"] == 1
        assert "bob" in pg.inner_text("#tasks") and "from A" in pg.inner_text("#comments")
    assert dom_state(a) == dom_state(b)
    n = b.locator("#live-state")
    assert n.get_attribute("data-duplicates") == "0" and n.get_attribute("data-gaps") == "0"                                # the stream itself was clean
    assert int(n.get_attribute("data-cursor")) == inc_now["last_sequence"] == 5
    assert fb.urls[-1].endswith("after_sequence=1") and b.evaluate("window.__marker") == 1                          # it asked for a catch-up, from its cursor, without a page reload
    ca.close(); cb.close()


@needs_redis
def test_browser_acting_on_a_stale_view_gets_a_visible_version_conflict_and_then_the_true_state(server, chromium):
    inc = new_incident(server); iid = inc["incident_id"]
    ca, a = page(chromium, server, iid, "responder"); cb, b = page(chromium, server, iid, "responder")
    fb = Flaky(b); b.reload()
    for p in (a, b): p.wait_for_selector("#inc-title"); expect(p.locator("#live-state")).to_have_text("Live")
    a.click("button[data-to=ACKNOWLEDGED]"); expect(b.locator(".step.now")).to_have_text("ACKNOWLEDGED", timeout=4000)
    fb.cut(); expect(b.locator("#live-state")).to_contain_text("Reconnecting", timeout=5000)
    a.click("button[data-to=TRIAGED]"); expect(a.locator(".step.now")).to_have_text("TRIAGED")
    assert dom_state(b)["status"] == "ACKNOWLEDGED"                                                                         # B is stale and still offers TRIAGED
    b.click("button[data-to=TRIAGED]")                                                                                      # B acts on stale data
    expect(b.locator(".toast.error")).to_contain_text("VERSION_CONFLICT", timeout=5000)
    expect(b.locator(".step.now")).to_have_text("TRIAGED", timeout=5000)                                                    # and its screen is corrected from the server
    assert len([e for e in timeline(server, iid) if e["event_type"] == "INCIDENT_STATUS_CHANGED"]) == 2                     # no phantom second change
    ca.close(); cb.close()


@needs_redis
def test_browser_told_its_cursor_is_ahead_reloads_full_state_and_resumes(server, chromium):
    """The server answers a reconnect with 4409 (cursor ahead of server, e.g. DB restored from backup): the UI must reload and resume, not hang."""
    inc = new_incident(server); iid = inc["incident_id"]
    cb, b = page(chromium, server, iid, "viewer"); fb = Flaky(b); b.reload()
    b.wait_for_selector("#inc-title"); expect(b.locator("#live-state")).to_have_text("Live")
    fb.answer_4409_once = True; fb.cut(); fb.offline = False                                                               # drop the socket; the next connect is answered with 4409
    for _ in range(100):
        if fb.parked: break
        b.wait_for_timeout(100)                                                                                            # (pumps Playwright events; time.sleep would not)
    assert fb.parked
    fb.release_4409()
    expect(b.locator("#live-state")).to_have_attribute("data-resyncs", "1", timeout=10000)
    expect(b.locator("#live-state")).to_have_text("Live", timeout=10000)
    http(server, "POST", f"/api/incidents/{iid}/comments", "responder", {"body": "after resync"}, key="key-" + U())
    expect(b.locator("#comments li")).to_have_count(1, timeout=6000)                                                       # stream resumed
    assert dom_state(b)["seqs"] == [e["sequence"] for e in timeline(server, iid)]
    cb.close()


@needs_redis
def test_live_update_does_not_wipe_what_the_user_is_typing(server, chromium):
    inc = new_incident(server); iid = inc["incident_id"]
    ca, a = page(chromium, server, iid, "responder"); cb, b = page(chromium, server, iid, "viewer")
    for p in (a, b): p.wait_for_selector("#inc-title"); expect(p.locator("#live-state")).to_have_text("Live")
    a.click("#comment-body"); a.keyboard.type("half-written comment")
    b_http = http(server, "POST", f"/api/incidents/{iid}/comments", "admin", {"body": "from someone else"}, key="key-" + U())      # a live event arrives while A is typing
    expect(a.locator("#comments li")).to_have_count(1, timeout=5000)
    assert a.input_value("#comment-body") == "half-written comment"                                                               # draft survived the redraw
    assert a.evaluate("document.activeElement.id") == "comment-body"                                                              # and so did the focus
    a.keyboard.type("!"); assert a.input_value("#comment-body") == "half-written comment!"
    ca.close(); cb.close()


class Tamper:
    """A man-in-the-middle for one browser's WebSocket: can duplicate or drop server->client event messages, to prove the client's own integrity checks."""
    def __init__(self, page_):
        self.dup_seq, self.drop_seq, self.dropped = None, None, False
        page_.route_web_socket("**/ws/incidents/**", self.handle)
    def handle(self, route):
        srv = route.connect_to_server()
        route.on_message(lambda m: srv.send(m))
        def down(m):
            try: d = json.loads(m)
            except Exception: d = {}                                                                                          # noqa: BLE001
            if d.get("type") == "event":
                if d["event"]["sequence"] == self.drop_seq and not self.dropped:
                    self.dropped = True; return                                                                               # lose this message on the wire (once)
                route.send(m)
                if d["event"]["sequence"] == self.dup_seq: route.send(m)                                                      # deliver this one twice
            else:
                route.send(m)
        srv.on_message(down)


@needs_redis
def test_client_drops_duplicate_events_and_recovers_from_a_gap_on_the_wire(server, chromium):
    inc = new_incident(server); iid = inc["incident_id"]
    cb, b = page(chromium, server, iid, "viewer"); t = Tamper(b); t.dup_seq, t.drop_seq = 2, 4; b.reload()
    b.wait_for_selector("#inc-title"); expect(b.locator("#live-state")).to_have_text("Live")
    http(server, "PATCH", f"/api/incidents/{iid}/status", "responder", {"status": "ACKNOWLEDGED"})                                  # seq 2 - delivered twice
    http(server, "POST", f"/api/incidents/{iid}/comments", "responder", {"body": "c3"}, key="key-" + U())                          # seq 3
    http(server, "POST", f"/api/incidents/{iid}/comments", "responder", {"body": "c4"}, key="key-" + U())                          # seq 4 - lost on the wire
    http(server, "POST", f"/api/incidents/{iid}/comments", "responder", {"body": "c5"}, key="key-" + U())                          # seq 5 - arrives; client sees the hole
    expect(b.locator("#comments li")).to_have_count(3, timeout=8000)
    n = b.locator("#live-state")
    expect(n).to_have_attribute("data-cursor", "5", timeout=8000)
    assert int(n.get_attribute("data-duplicates")) >= 1 and int(n.get_attribute("data-gaps")) >= 1                                  # both anomalies were DETECTED
    assert dom_state(b)["seqs"] == [e["sequence"] for e in timeline(server, iid)] == [1, 2, 3, 4, 5]                               # and the final state is still exact
    cb.close()
