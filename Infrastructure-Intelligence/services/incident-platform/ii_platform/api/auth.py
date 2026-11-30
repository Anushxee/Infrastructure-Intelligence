"""Authentication (bearer token -> actor+role) and authorization (RBAC matrix in shared/constants/rbac.json).

The ACTOR always comes from the token, never from the request body: nobody can act or comment "as" someone else.
Denied-but-authenticated attempts are audited (AUTHZ_DENIED). No token configuration => the app refuses to start."""
from __future__ import annotations
import hmac, json, os, re
from dataclasses import dataclass, field
from functools import lru_cache

from ii_shared import contracts
from ..incident.service import audit
from .errors import ApiError

_ACTOR = re.compile(r"^[A-Za-z0-9_.@-]{1,64}$")


@dataclass(frozen=True)
class Principal:
    actor: str
    role: str
    signing_keys: tuple = field(default=(), repr=False, compare=False)       # ((key_id, secret), ...) - never printed, never logged


@lru_cache(maxsize=None)
def rbac() -> dict:
    return json.loads((contracts.shared_dir() / "constants" / "rbac.json").read_text(encoding="utf-8"))


def load_tokens(raw: str | None = None) -> dict[str, Principal]:
    raw = raw if raw is not None else os.environ.get("II_API_TOKENS")
    if not raw:
        raise RuntimeError("II_API_TOKENS is not set: refusing to start without authentication (see .env.example)")
    out = {}
    for token, v in json.loads(raw).items():
        if len(token) < 16:
            raise RuntimeError("API tokens must be at least 16 characters")
        if v.get("role") not in rbac()["roles"] or not _ACTOR.match(str(v.get("actor", ""))):
            raise RuntimeError(f"invalid token entry for actor {v.get('actor')!r} / role {v.get('role')!r}")
        keys = v.get("signing_keys") or {}
        if not isinstance(keys, dict) or len(keys) > 3:
            raise RuntimeError(f"signing_keys for actor {v['actor']!r} must be an object of at most 3 keys")
        for kid, secret in keys.items():
            if not re.fullmatch(r"[A-Za-z0-9_.-]{1,32}", str(kid)) or not isinstance(secret, str) or len(secret) < 32:
                raise RuntimeError(f"signing key {kid!r} for actor {v['actor']!r}: id must match [A-Za-z0-9_.-]{{1,32}} and the secret must be at least 32 characters")
        out[token] = Principal(v["actor"], v["role"], tuple(keys.items()))
    return out


def authenticate(tokens: dict[str, Principal], authorization: str | None) -> Principal:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise ApiError(401, "UNAUTHENTICATED", "missing bearer token", headers={"WWW-Authenticate": "Bearer"})
    presented, found = authorization[7:].strip(), None
    for token, principal in tokens.items():                      # constant-time comparison, no early exit
        if hmac.compare_digest(token.encode(), presented.encode()):
            found = principal
    if found is None:
        raise ApiError(401, "UNAUTHENTICATED", "invalid bearer token", headers={"WWW-Authenticate": "Bearer"})
    return found


def authorize(conn, principal: Principal, permission: str, *, target: str | None = None) -> None:
    allowed = rbac()["permissions"][permission]
    if principal.role not in allowed:
        audit(conn, principal.actor, "AUTHZ_DENIED", "DENIED", target=target, details={"permission": permission, "role": principal.role})
        raise ApiError(403, "FORBIDDEN", f"role '{principal.role}' is not permitted to perform {permission}")
