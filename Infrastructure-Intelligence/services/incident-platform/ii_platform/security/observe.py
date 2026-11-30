"""Security observability: one audit row (durable, admin-readable) + one structured log line per security event.
NEVER recorded: bearer tokens, signing keys, signatures, request bodies. Recorded: who (actor / address), what rule fired, which endpoint, and the rule's own numbers."""
from __future__ import annotations

import hashlib, logging

from ..incident.service import audit

log = logging.getLogger("ii_platform.security")
EVENTS = ("RATE_LIMITED", "AUTH_LOCKOUT", "SIGNATURE_REQUIRED", "SIGNATURE_INVALID", "SIGNATURE_STALE", "REPLAY_REJECTED", "AUTHZ_DENIED", "REQUEST_REJECTED")


def addr_tag(ip: str) -> str:
    """Stable short tag for an address, so the audit log can group by source without storing the raw address."""
    return hashlib.sha256(ip.encode()).hexdigest()[:12]


def record(conn, actor: str, action: str, result: str, *, target: str | None = None, ip: str | None = None, details: dict | None = None) -> None:
    d = {**(details or {})}
    if ip: d["source"] = addr_tag(ip)
    log.warning("security event %s actor=%s target=%s details=%s", action, actor, target, d)
    audit(conn, actor, action, result, target=target, details=d)
