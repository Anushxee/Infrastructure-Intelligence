"""Per-identity fixed-window rate limiting. Counters live in PostgreSQL (table rate_counters): atomic upsert, shared by all workers, preserved across restarts.
The identity is the AUTHENTICATED actor (two users never share a budget; one user's tokens share one). Failed authentication is counted per client address and locks that address out
for the rest of the window. A fixed window allows up to 2x the limit across a window boundary; that is accepted and documented."""
from __future__ import annotations

import random

from ..api.errors import ApiError
from .config import SecurityConfig
from .observe import record

READ_METHODS = ("GET", "HEAD", "OPTIONS")
HEAVY_WRITE = ("/runs", "/recover", "/investigate")                      # start/recover a scenario run, ask the investigator
HEAVY_READ = ("/replay", "/postmortem", "/similar", "/handoff")           # whole-incident folds / similarity scans


def bucket_for(method: str, path: str) -> str:
    if method == "POST" and path == "/api/events":
        return "ingest"
    if method in READ_METHODS:
        return "heavy" if path.startswith("/api/evaluations") or path.endswith(HEAVY_READ) else "read"
    return "heavy" if path.endswith(HEAVY_WRITE) else "write"


def _window(now: float, cfg: SecurityConfig) -> tuple[int, int]:
    start = int(now) // cfg.window_s * cfg.window_s
    return start, start + cfg.window_s


def hit(conn, identity: str, bucket: str, now: float, cfg: SecurityConfig) -> tuple[int, int, int]:
    """Count one request. -> (count_including_this, limit, seconds_until_reset)."""
    start, end = _window(now, cfg)
    n = conn.execute("INSERT INTO rate_counters(identity, bucket, window_start, count) VALUES (%s,%s,%s,1) ON CONFLICT (identity, bucket, window_start) "
                     "DO UPDATE SET count = rate_counters.count + 1 RETURNING count", (identity, bucket, start)).fetchone()["count"]
    if random.random() < 0.01:                                           # opportunistic cleanup of finished windows
        conn.execute("DELETE FROM rate_counters WHERE window_start < %s", (start - 2 * cfg.window_s,))
    return n, cfg.limit(bucket), max(1, int(end - now))


def peek(conn, identity: str, bucket: str, now: float, cfg: SecurityConfig) -> int:
    start, _ = _window(now, cfg)
    r = conn.execute("SELECT count FROM rate_counters WHERE identity=%s AND bucket=%s AND window_start=%s", (identity, bucket, start)).fetchone()
    return r["count"] if r else 0


def purge(conn, now: float, cfg: SecurityConfig) -> int:
    return conn.execute("DELETE FROM rate_counters WHERE window_start < %s", (int(now) - 2 * cfg.window_s,)).rowcount


def too_many(limit: int, retry: int, bucket: str, cfg: SecurityConfig) -> ApiError:
    return ApiError(429, "RATE_LIMITED", f"rate limit exceeded for '{bucket}' requests; retry in {retry}s", {"bucket": bucket, "limit": limit, "window_s": cfg.window_s, "retry_after_s": retry},
                    headers={"Retry-After": str(retry), "X-RateLimit-Limit": str(limit), "X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(retry)})


def enforce(conn, actor: str, method: str, path: str, now: float, cfg: SecurityConfig, ip: str) -> tuple[int, int, int]:
    """Raise RATE_LIMITED (429, audited once per identity/bucket/window) or return (limit, remaining, reset_s) for the response headers."""
    bucket = bucket_for(method, path)
    n, limit, reset = hit(conn, actor, bucket, now, cfg)
    if n > limit:
        if n == limit + 1:                                               # the first rejected request of this window: one audit row, not one per rejection
            record(conn, actor, "RATE_LIMITED", "DENIED", target=f"{method} {path}", ip=ip, details={"bucket": bucket, "limit": limit, "window_s": cfg.window_s})
        raise too_many(limit, reset, bucket, cfg)
    return limit, limit - n, reset


def check_auth_lockout(conn, ip: str, now: float, cfg: SecurityConfig) -> None:
    """Before trying a credential: an address that already failed too often this window is refused outright."""
    limit = cfg.limit("authfail")
    if peek(conn, f"ip:{ip}", "authfail", now, cfg) >= limit:
        _, end = _window(now, cfg)
        raise too_many(limit, max(1, int(end - now)), "authfail", cfg)


def note_auth_failure(conn, ip: str, now: float, cfg: SecurityConfig, reason: str) -> None:
    n, limit, _ = hit(conn, f"ip:{ip}", "authfail", now, cfg)
    if n == limit:                                                       # the failure that triggers the lockout is audited once
        record(conn, f"ip:{ip}", "AUTH_LOCKOUT", "DENIED", ip=ip, details={"failures": n, "window_s": cfg.window_s, "last_reason": reason})
