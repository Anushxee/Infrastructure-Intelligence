"""Per-request security checks that need the authenticated principal: rate limit -> signature -> replay protection. Called from the `perm` dependency (HTTP) and, for the
rate limit, from the WebSocket handshake. Order matters: the rate limit comes first so a flood of bad signatures is bounded; the nonce is consumed only AFTER the signature
verified, so an attacker cannot burn a legitimate caller's nonces."""
from __future__ import annotations

import random
from datetime import datetime, timezone

from ..api.errors import ApiError
from . import ratelimit, signing
from .config import SecurityConfig
from .observe import record


def client_ip(request, cfg: SecurityConfig) -> str:
    if cfg.trust_forwarded_for:
        xf = request.headers.get("x-forwarded-for")
        if xf: return xf.split(",")[0].strip()[:64]
    return (request.client.host if request.client else "unknown")[:64]


def consume_nonce(conn, actor: str, nonce: str, ts: int, cfg: SecurityConfig) -> bool:
    """True exactly once per (actor, nonce): the primary key decides a race between concurrent replays."""
    expires = datetime.fromtimestamp(ts + 2 * cfg.signature_tolerance_s, timezone.utc)
    ok = conn.execute("INSERT INTO request_nonces(actor, nonce, expires_at) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING", (actor, nonce, expires)).rowcount == 1
    if random.random() < 0.01:
        conn.execute("DELETE FROM request_nonces WHERE expires_at < now()")
    return ok


def purge_nonces(conn) -> int:
    return conn.execute("DELETE FROM request_nonces WHERE expires_at < now()").rowcount


def check(conn, request, principal, cfg: SecurityConfig, now: float) -> None:
    """Raise ApiError (429 / 401) or return; stashes rate-limit numbers for the response headers on request.state."""
    method, path = request.method, request.url.path
    ip = client_ip(request, cfg)
    if cfg.rate_enabled:
        limit, remaining, reset = ratelimit.enforce(conn, principal.actor, method, path, now, cfg, ip)
        request.state.rate = (limit, remaining, reset)
    keys = getattr(principal, "signing_keys", ())
    must = principal.role in cfg.require_signing_roles
    if not keys:
        if must:                                                                          # configuration error normally caught at startup; fail closed regardless
            record(conn, principal.actor, "SIGNATURE_REQUIRED", "DENIED", target=f"{method} {path}", ip=ip, details={"reason": "no signing key configured for a role that must sign"})
            raise ApiError(401, "SIGNATURE_REQUIRED", "this principal must sign its requests but has no signing key configured", headers={"WWW-Authenticate": "Bearer"})
        return
    body_hash_present = getattr(request.state, "body", None)
    body = body_hash_present if body_hash_present is not None else b""
    try:
        kid, ts, nonce = signing.verify(keys, request.headers, method, path, request.scope.get("query_string", b"").decode("latin-1"), body, now, cfg)
    except signing.SignatureError as e:
        record(conn, principal.actor, e.code, "DENIED", target=f"{method} {path}", ip=ip, details={"reason": e.reason})
        raise ApiError(401, e.code, "request signature rejected", headers={"WWW-Authenticate": "Bearer"})
    if not consume_nonce(conn, principal.actor, nonce, ts, cfg):
        record(conn, principal.actor, "REPLAY_REJECTED", "DENIED", target=f"{method} {path}", ip=ip, details={"key_id": kid})
        raise ApiError(401, "REPLAY_REJECTED", "this signed request was already used", headers={"WWW-Authenticate": "Bearer"})
    request.state.signed_by = kid
