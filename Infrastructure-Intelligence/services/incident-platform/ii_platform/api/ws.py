"""WebSocket endpoints. Auth = first message {"type":"auth","token":...} (a token in the URL would leak into logs/history).
Events are ALWAYS read from PostgreSQL in sequence order from a per-connection cursor, so a client sees every committed event exactly once, in order,
whether it was woken by Redis, by the DB poll fallback, or by reconnecting with ?after_sequence=<last sequence it has>."""
from __future__ import annotations
import asyncio, json, uuid
from datetime import datetime, timezone

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from ..incident import service
from .auth import authenticate, authorize
from .errors import ApiError
from ..security import ratelimit
from ..security.guard import client_ip
from .routes import event_out

router = APIRouter()
BATCH = 500
AUTH_TIMEOUT = 5.0


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


async def _db(app, fn, *a):
    def run():
        with app.state.pool.connection() as c:
            return fn(c, *a)
    return await asyncio.to_thread(run)


async def _authenticate(ws: WebSocket, permission: str, target: str):
    cfg, app = ws.app.state.security, ws.app
    now = lambda: app.state.clock().timestamp()
    ip = (ws.client.host if ws.client else "unknown")[:64]
    if cfg.trust_forwarded_for and ws.headers.get("x-forwarded-for"): ip = ws.headers["x-forwarded-for"].split(",")[0].strip()[:64]
    if cfg.rate_enabled:
        try:
            await _db(app, lambda c: ratelimit.check_auth_lockout(c, ip, now(), cfg))
        except ApiError:
            await _close(ws, 4429, "too many failed authentication attempts"); return None
    try:
        raw = await asyncio.wait_for(ws.receive_text(), AUTH_TIMEOUT)
        if len(raw) > cfg.ws_max_message_bytes: raise ValueError
        msg = json.loads(raw)
        if msg.get("type") != "auth" or not isinstance(msg.get("token"), str):
            raise ValueError
    except (asyncio.TimeoutError, ValueError, WebSocketDisconnect):
        await _close(ws, 4401, "first message must be {type:'auth', token}")
        return None
    try:
        principal = authenticate(ws.app.state.tokens, "Bearer " + msg["token"])
    except ApiError as e:
        if cfg.rate_enabled: await _db(app, lambda c: ratelimit.note_auth_failure(c, ip, now(), cfg, e.message))
        await _close(ws, 4401, e.code)
        return None
    try:
        await _db(app, lambda c: authorize(c, principal, permission, target=target))
        if cfg.rate_enabled:                                               # connection attempts count against the same per-identity budget model ('ws' bucket)
            def lim(c):
                n, limit, reset = ratelimit.hit(c, principal.actor, "ws", now(), cfg)
                if n > limit:
                    if n == limit + 1:
                        from ..security.observe import record
                        record(c, principal.actor, "RATE_LIMITED", "DENIED", target=target, ip=ip, details={"bucket": "ws", "limit": limit, "window_s": cfg.window_s})
                    raise ratelimit.too_many(limit, reset, "ws", cfg)
            await _db(app, lim)
    except ApiError as e:
        await _close(ws, 4429 if e.status == 429 else (4401 if e.status == 401 else 4403), e.code)
        return None
    return principal


async def _close(ws: WebSocket, code: int, reason: str):
    try: await ws.close(code=code, reason=reason)
    except Exception: pass                                                # noqa: BLE001


async def _pump(ws: WebSocket, key, step, poll: float):
    """Generic loop: step() -> list of messages to send (advances its own cursor). Wakes on hub notification, client message, or poll timeout."""
    hub = ws.app.state.hub
    wake = hub.register(key)
    if wake is None:
        await _close(ws, 4429, "too many realtime connections"); return
    gone = asyncio.Event()

    async def reader():
        try:
            cfg, recent = ws.app.state.security, []
            while True:
                m = await ws.receive_text()
                t = asyncio.get_running_loop().time()
                recent = [x for x in recent if t - x < 10] + [t]
                if len(m) > cfg.ws_max_message_bytes:
                    await _close(ws, 1009, "message too big"); break
                if len(recent) > cfg.ws_max_messages_per_10s:
                    await _close(ws, 4429, "too many messages"); break
                if m and json.loads(m).get("type") == "ping":
                    await ws.send_text(json.dumps({"type": "pong", "server_time": _now()}))
        except (WebSocketDisconnect, ValueError, RuntimeError):
            pass
        finally:
            gone.set()
    rt = asyncio.create_task(reader())
    last_beat = 0.0
    try:
        while not gone.is_set():
            wake.clear()                                                  # clear BEFORE reading: a wake-up during the read is not lost
            while True:
                msgs = await _db(ws.app, step)
                for m in msgs:
                    await ws.send_text(json.dumps(m))
                if len(msgs) < BATCH: break
            loop = asyncio.get_running_loop()
            if loop.time() - last_beat > 10:
                last_beat = loop.time(); await ws.send_text(json.dumps({"type": "heartbeat", "server_time": _now()}))
            w = asyncio.create_task(wake.wait()); g = asyncio.create_task(gone.wait())
            await asyncio.wait({w, g}, timeout=poll, return_when=asyncio.FIRST_COMPLETED)
            for t in (w, g): t.cancel()
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        rt.cancel(); hub.unregister(key, wake)
        await _close(ws, 1000, "bye")


@router.websocket("/ws/incidents/{incident_id}")
async def ws_incident(ws: WebSocket, incident_id: str, after_sequence: int = 0):
    await ws.accept()
    try:
        iid = str(uuid.UUID(incident_id))
    except ValueError:
        return await _close(ws, 4400, "invalid incident id")
    if await _authenticate(ws, "incident:read", f"WS /ws/incidents/{iid}") is None:
        return
    try:
        last = (await _db(ws.app, lambda c: service.get_incident(c, iid)))["last_sequence"]
    except service.NotFound:
        return await _close(ws, 4404, "incident not found")
    cursor = {"seq": max(0, after_sequence)}
    if cursor["seq"] > last:                                              # the client claims to know the future (e.g. the server's DB was restored): it must resync, not wait
        return await _close(ws, 4409, f"cursor {cursor['seq']} is ahead of the server (last_sequence {last}); reload state")
    await ws.send_text(json.dumps({"type": "hello", "incident_id": iid, "last_sequence": last, "after_sequence": cursor["seq"], "server_time": _now(),
                                   "redis": ws.app.state.bus.connected}))

    def step(conn):
        rows = service.get_timeline(conn, iid, after_sequence=cursor["seq"], limit=BATCH)
        out = []
        for r in rows:
            if r["sequence"] <= cursor["seq"]:                           # defensive: never send a sequence twice or out of order
                continue
            cursor["seq"] = r["sequence"]; out.append({"type": "event", "event": event_out(r)})
        return out
    await _pump(ws, iid, step, ws.app.state.ws_poll)


@router.websocket("/ws/feed")
async def ws_feed(ws: WebSocket):
    """Cross-incident activity: {type:'snapshot'|'change', incident:{incident_id,title,status,priority,last_sequence}} for the incident list."""
    await ws.accept()
    if await _authenticate(ws, "incident:read", "WS /ws/feed") is None:
        return
    seen: dict[str, int] = {}
    first = {"v": True}

    def step(conn):
        rows = conn.execute("SELECT id, title, status, priority, last_sequence FROM incidents ORDER BY updated_at DESC, id LIMIT 200").fetchall()
        out = []
        for r in rows:
            iid = str(r["id"])
            if seen.get(iid) == r["last_sequence"] and not first["v"]: continue
            if seen.get(iid) == r["last_sequence"]: continue
            seen[iid] = r["last_sequence"]
            out.append({"type": "snapshot" if first["v"] else "change", "incident": {"incident_id": iid, "title": r["title"], "status": r["status"],
                                                                                     "priority": r["priority"], "last_sequence": r["last_sequence"]}})
        first["v"] = False
        return out
    await ws.send_text(json.dumps({"type": "hello", "server_time": _now(), "redis": ws.app.state.bus.connected}))
    await _pump(ws, None, step, ws.app.state.ws_poll)
