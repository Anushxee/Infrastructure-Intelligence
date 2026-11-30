"""Pure-ASGI request guard (runs before routing):
  * body size cap (413): by Content-Length up front, and by counting bytes for chunked bodies - the body is never read past the cap;
  * JSON nesting-depth cap (400): bounds parser work (a 1 MiB body of '[' would otherwise recurse the JSON parser into a 500);
  * the buffered body is kept on request.state.body (signature verification needs the exact bytes) and replayed to the application;
  * rate-limit headers computed later by the `perm` dependency are attached to the response here."""
from __future__ import annotations

import json, logging

from .config import SecurityConfig

log = logging.getLogger("ii_platform.security")


def _err(status: int, code: str, message: str) -> tuple[int, bytes]:
    return status, json.dumps({"error": {"code": code, "message": message, "details": None}}).encode()


def depth_exceeds(body: bytes, limit: int) -> bool:
    if body.count(b"[") + body.count(b"{") <= limit:
        return False                                                     # cannot possibly nest deeper than the number of openers
    d = m = 0; in_str = esc = False
    for c in body:
        if in_str:
            if esc: esc = False
            elif c == 0x5C: esc = True
            elif c == 0x22: in_str = False
            continue
        if c == 0x22: in_str = True
        elif c in (0x5B, 0x7B):
            d += 1
            if d > m: m = d
            if m > limit: return True
        elif c in (0x5D, 0x7D): d -= 1
    return False


class RequestGuard:
    def __init__(self, app, cfg: SecurityConfig):
        self.app, self.cfg = app, cfg

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        scope.setdefault("state", {})
        headers = {k.lower(): v for k, v in scope["headers"]}
        cl = headers.get(b"content-length")
        try:
            declared = int(cl) if cl is not None else 0
        except ValueError:
            return await self._reply(send, *_err(400, "VALIDATION_ERROR", "invalid Content-Length"))
        if declared > self.cfg.max_body_bytes:
            return await self._reply(send, *_err(413, "REQUEST_TOO_LARGE", f"request body exceeds {self.cfg.max_body_bytes} bytes"))
        chunks, size = [], 0
        while True:
            msg = await receive()
            if msg["type"] == "http.disconnect":
                return
            chunk = msg.get("body", b"")
            size += len(chunk)
            if size > self.cfg.max_body_bytes:
                return await self._reply(send, *_err(413, "REQUEST_TOO_LARGE", f"request body exceeds {self.cfg.max_body_bytes} bytes"))
            chunks.append(chunk)
            if not msg.get("more_body"):
                break
        body = b"".join(chunks)
        if body and headers.get(b"content-type", b"").startswith(b"application/json") and depth_exceeds(body, self.cfg.max_json_depth):
            return await self._reply(send, *_err(400, "VALIDATION_ERROR", f"JSON nesting deeper than {self.cfg.max_json_depth} levels"))
        scope["state"]["body"] = body
        sent = False

        async def replay():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        async def wrapped_send(message):
            if message["type"] == "http.response.start":
                rate = scope["state"].get("rate")
                if rate:
                    hs = list(message.get("headers", []))
                    hs += [(b"x-ratelimit-limit", str(rate[0]).encode()), (b"x-ratelimit-remaining", str(rate[1]).encode()), (b"x-ratelimit-reset", str(rate[2]).encode())]
                    message = {**message, "headers": hs}
            await send(message)

        await self.app(scope, replay, wrapped_send)

    async def _reply(self, send, status, body):
        log.warning("request rejected before routing: %s", json.loads(body)["error"]["code"])
        await send({"type": "http.response.start", "status": status, "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()), (b"connection", b"close")]})
        await send({"type": "http.response.body", "body": body})
