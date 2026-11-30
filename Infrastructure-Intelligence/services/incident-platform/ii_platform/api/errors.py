"""Stable error model. Every non-2xx response is:  {"error": {"code": "...", "message": "...", "details": {...}|null}}

400 = the request itself is invalid (malformed/validation/contract violation/bad idempotency key)
401 = unauthenticated        403 = authenticated but not permitted (audited)
404 = unknown resource       409 = valid request that conflicts with CURRENT STATE
                                   (stale version, invalid/guarded transition, idempotency reuse)
"""
from __future__ import annotations
from ..incident.collab import TaskTransitionError
from ..incident.service import NotFound, PlatformError, VersionConflict
from ..incident.state import InvalidTransition  # noqa: F401  (re-exported for app.py)
from ..actions.catalog import ActionError
from ..scenarios.service import RunError
from ..investigator.service import UnsupportedQuestion
from ..ingestion import EventRejected, IdempotencyConflict


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, details: dict | None = None, headers: dict | None = None):
        super().__init__(message)
        self.status, self.code, self.message, self.details, self.headers = status, code, message, details, headers or {}


def body(code: str, message: str, details: dict | None = None) -> dict:
    return {"error": {"code": code, "message": message, "details": details}}


def translate(e: Exception) -> tuple[int, dict] | None:
    """Domain exception -> (status, body). None for anything unexpected (those become 500 and roll back)."""
    if isinstance(e, ApiError):
        return e.status, body(e.code, e.message, e.details)
    if isinstance(e, NotFound):
        return 404, body("NOT_FOUND", e.message)
    if isinstance(e, VersionConflict):
        return 409, body("VERSION_CONFLICT", e.message, {"current_version": e.extra.get("current_version")})
    if isinstance(e, InvalidTransition):
        status = 400 if e.code == "UNKNOWN_STATUS" else (422 if e.code == "REASON_REQUIRED" else 409)
        return status, body(e.code, e.message, {"from_status": e.from_status, "to_status": e.to_status})
    if isinstance(e, TaskTransitionError):
        return 409, body("INVALID_TASK_TRANSITION", e.message, {k: e.extra.get(k) for k in ("from_status", "to_status")})
    if isinstance(e, (ActionError, RunError)):
        return e.http_status, body(e.code, e.message, e.extra or None)
    if isinstance(e, UnsupportedQuestion):
        return 400, body(e.code, e.message, e.extra or None)
    if isinstance(e, EventRejected):
        return 400, body(e.extra.get("code", "EVENT_REJECTED"), e.message)
    if isinstance(e, IdempotencyConflict):
        return 409, body("IDEMPOTENCY_CONFLICT", e.message)
    return None
