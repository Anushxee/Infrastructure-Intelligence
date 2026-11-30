"""HMAC-SHA256 request signing for service-to-service callers (the intelligence producers). Browsers never sign: a browser cannot keep a long-lived secret,
so human clients use their bearer token (+ rate limits); signing is for machine principals that can protect a key.

Canonical string (version II-HMAC-SHA256-V1), joined with "\\n":
    II-HMAC-SHA256-V1 | METHOD | PATH | CANONICAL_QUERY | TIMESTAMP | NONCE | SHA256_HEX(BODY)
  * PATH is the request path exactly as received (percent-encoding untouched); CANONICAL_QUERY = key=value pairs, percent-encoded, sorted by (key, value), joined with &.
  * TIMESTAMP is integer unix seconds; NONCE is 16-64 chars of [A-Za-z0-9_-], unique per request.
Headers: X-II-Key-Id, X-II-Timestamp, X-II-Nonce, X-II-Signature (lowercase hex). The bearer token still identifies the caller; the signature binds the exact method, path, query and body
to a key only that caller holds, and the nonce makes each signed request usable once (replay protection, stored in PostgreSQL).
Rotation: a principal may hold several keys at once; add the new key, move callers over, then remove the old one."""
from __future__ import annotations

import hashlib, hmac, re, secrets, time
from urllib.parse import parse_qsl, quote

from .config import SecurityConfig

VERSION = "II-HMAC-SHA256-V1"
_NONCE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")
_HEX = re.compile(r"^[0-9a-f]{64}$")
MIN_SECRET_LEN = 32


def canonical_query(query: str) -> str:
    pairs = sorted(parse_qsl(query, keep_blank_values=True))
    return "&".join(f"{quote(k, safe='')}={quote(v, safe='')}" for k, v in pairs)


def canonical_string(method: str, path: str, query: str, timestamp: int, nonce: str, body: bytes) -> str:
    return "\n".join((VERSION, method.upper(), path, canonical_query(query), str(int(timestamp)), nonce, hashlib.sha256(body).hexdigest()))


def sign(secret: str, method: str, path: str, query: str, timestamp: int, nonce: str, body: bytes) -> str:
    return hmac.new(secret.encode(), canonical_string(method, path, query, timestamp, nonce, body).encode(), hashlib.sha256).hexdigest()


def sign_request(key_id: str, secret: str, method: str, path: str, *, query: str = "", body: bytes = b"", now: float | None = None, nonce: str | None = None) -> dict:
    """Headers a client must send. `now`/`nonce` are injectable for tests; production callers leave them out."""
    ts = int(now if now is not None else time.time())
    nonce = nonce or secrets.token_urlsafe(24)
    return {"X-II-Key-Id": key_id, "X-II-Timestamp": str(ts), "X-II-Nonce": nonce, "X-II-Signature": sign(secret, method, path, query, ts, nonce, body)}


class SignatureError(Exception):
    def __init__(self, code: str, reason: str):
        super().__init__(reason)
        self.code, self.reason = code, reason


def verify(keys: tuple, headers, method: str, path: str, query: str, body: bytes, now: float, cfg: SecurityConfig) -> tuple[str, int, str]:
    """Check headers + signature. Returns (key_id, timestamp, nonce). Raises SignatureError(code, reason). Does NOT consume the nonce (the caller does, after this passes)."""
    kid, ts_s, nonce, sig = (headers.get(h) for h in ("x-ii-key-id", "x-ii-timestamp", "x-ii-nonce", "x-ii-signature"))
    if not (kid and ts_s and nonce and sig):
        raise SignatureError("SIGNATURE_REQUIRED", "missing signature headers")
    if not re.fullmatch(r"[0-9]{1,12}", ts_s) or not _NONCE.match(nonce) or not _HEX.match(sig):
        raise SignatureError("SIGNATURE_INVALID", "malformed signature headers")
    ts = int(ts_s)
    if abs(now - ts) > cfg.signature_tolerance_s:
        raise SignatureError("SIGNATURE_STALE", f"timestamp outside the +/-{cfg.signature_tolerance_s}s tolerance")
    secret = dict(keys).get(kid)
    expected = sign(secret or "x" * MIN_SECRET_LEN, method, path, query, ts, nonce, body)          # always compute: unknown key costs the same as a wrong signature
    if secret is None or not hmac.compare_digest(expected, sig):
        raise SignatureError("SIGNATURE_INVALID", "unknown key id" if secret is None else "signature mismatch")
    return kid, ts, nonce
