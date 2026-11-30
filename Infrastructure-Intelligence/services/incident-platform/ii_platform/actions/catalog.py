"""The action allowlist (shared/constants/actions.json). Nothing that is not declared there can be requested.

Validation is strict: unknown action type, unknown/extra parameter, wrong type, out-of-bounds number, or a target outside the action's own
allowlist are all rejected BEFORE anything is stored. Defaults declared in the schema are applied so the stored parameters are complete."""
from __future__ import annotations
import json
import re
from functools import lru_cache

from jsonschema import Draft202012Validator

from ii_shared import contracts
from ..incident.service import PlatformError

SERVICE_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,62}$")      # also what a container name must look like: never starts with '-'


class ActionError(PlatformError):
    code, http_status = "ACTION_ERROR", 409


class UnknownActionType(ActionError):
    code, http_status = "UNKNOWN_ACTION_TYPE", 400


class InvalidActionParameters(ActionError):
    code, http_status = "INVALID_ACTION_PARAMETERS", 400


class TargetNotAllowed(ActionError):
    code, http_status = "ACTION_TARGET_NOT_ALLOWED", 400


@lru_cache(maxsize=None)
def catalog() -> dict:
    return json.loads((contracts.shared_dir() / "constants" / "actions.json").read_text(encoding="utf-8"))


def spec(action_type: str) -> dict:
    s = catalog()["actions"].get(action_type) if isinstance(action_type, str) else None
    if s is None:
        raise UnknownActionType(f"unknown action type {action_type!r}; allowed: {', '.join(sorted(catalog()['actions']))}", allowed=sorted(catalog()["actions"]))
    return s


def validate(action_type: str, parameters) -> tuple[dict, dict]:
    """-> (complete validated parameters, action spec). Raises ActionError subclasses (HTTP 400)."""
    s = spec(action_type)
    if not isinstance(parameters, dict):
        raise InvalidActionParameters("parameters must be a JSON object")
    errors = sorted(Draft202012Validator(s["parameters_schema"]).iter_errors(parameters), key=lambda e: list(e.path))
    if errors:
        raise InvalidActionParameters("invalid parameters: " + "; ".join(f"{'/'.join(map(str, e.path)) or 'parameters'}: {e.message}" for e in errors[:5]),
                                      errors=[{"path": list(e.path), "message": e.message} for e in errors[:10]])
    clean = dict(parameters)
    for k, prop in s["parameters_schema"]["properties"].items():
        if k not in clean and "default" in prop:
            clean[k] = prop["default"]
    sid = clean["service_id"]
    if not SERVICE_RE.match(sid) or sid not in s["targets"]:
        raise TargetNotAllowed(f"{sid!r} is not an allowed target for {action_type} (allowed: {', '.join(s['targets'])})", allowed_targets=list(s["targets"]))
    return clean, s


def public_catalog() -> dict:
    c = catalog()
    return {"version": c["version"], "limits": c["limits"], "actions": [
        {"action_type": k, **{f: v[f] for f in ("title", "description", "risk_level", "read_only", "approval_ttl_seconds", "execution_timeout_seconds", "reversible", "reversal", "targets", "parameters_schema")},
         "approval": "none (read-only, auto-approved by policy)" if v["risk_level"] == "low" else "a different admin must approve"} for k, v in c["actions"].items()]}
