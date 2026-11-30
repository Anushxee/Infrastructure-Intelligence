"""Security configuration. Every limit is explicit, bounded and documented in docs/security/README.md.

Defaults are deliberately generous for a controlled lab (they stop abuse and runaway clients, not normal use). `require_signing_roles` defaults to NONE so the local demo works
without key management; set II_REQUIRE_SIGNED_ROLES=service in any shared deployment - the app then REFUSES TO START if a principal of that role has no signing key."""
from __future__ import annotations

import os
from dataclasses import dataclass, field


def _env_roles() -> tuple[str, ...]:
    return tuple(r.strip() for r in os.environ.get("II_REQUIRE_SIGNED_ROLES", "").split(",") if r.strip())


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


@dataclass
class SecurityConfig:
    rate_enabled: bool = field(default_factory=lambda: os.environ.get("II_RATE_LIMIT", "1") != "0")
    window_s: int = 60
    limits: dict = field(default_factory=lambda: {                  # requests per window, per authenticated actor
        "read": _env_int("II_RATE_READ", 600), "write": _env_int("II_RATE_WRITE", 120), "ingest": _env_int("II_RATE_INGEST", 1200),
        "heavy": _env_int("II_RATE_HEAVY", 30), "ws": _env_int("II_RATE_WS", 300),
        "authfail": _env_int("II_RATE_AUTHFAIL", 20)})              # failed authentications per window, per client address (lockout)
    max_body_bytes: int = field(default_factory=lambda: _env_int("II_MAX_BODY_BYTES", 1_048_576))
    max_json_depth: int = 32
    ws_max_message_bytes: int = 65_536
    ws_max_messages_per_10s: int = 50
    signature_tolerance_s: int = 300
    require_signing_roles: tuple = field(default_factory=_env_roles)
    trust_forwarded_for: bool = False                               # only behind a proxy you control; otherwise a client could choose its own "address"

    def limit(self, bucket: str) -> int:
        return int(self.limits[bucket])
