"""Validation against the shared, versioned JSON-Schema contracts in shared/.

Every event/model leaving this engine must pass through validate()/validate_event().
"""
from __future__ import annotations
import json, os
from functools import lru_cache
from pathlib import Path
from jsonschema import Draft202012Validator
from referencing import Registry, Resource

BASE = "https://infrastructure-intelligence.local/contracts/"


class ContractViolation(ValueError):
    def __init__(self, schema: str, errors: list[str]):
        self.schema, self.errors = schema, errors
        super().__init__(f"{schema}: " + "; ".join(errors))


def shared_dir() -> Path:
    env = os.environ.get("II_SHARED_DIR")
    return Path(env) if env else Path(__file__).resolve().parents[2]


@lru_cache(maxsize=None)
def _registry(shared: str) -> tuple[Registry, dict]:
    reg, ids = Registry(), {}
    root = Path(shared)
    for p in sorted(list((root / "contracts").rglob("*.schema.json")) + list((root / "schemas").glob("*.schema.json"))):
        doc = json.loads(p.read_text(encoding="utf-8"))
        reg = reg.with_resource(doc["$id"], Resource.from_contents(doc))
        ids[doc["$id"][len(BASE):]] = doc
    return reg, ids


def schema_names() -> list[str]:
    return sorted(_registry(str(shared_dir()))[1])


def validate(name: str, instance) -> None:
    """name is a path relative to contracts/, e.g. 'topology/topology_snapshot.schema.json'."""
    reg, ids = _registry(str(shared_dir()))
    if name not in ids:
        raise KeyError(f"unknown contract {name!r}")
    errs = sorted(Draft202012Validator(ids[name], registry=reg).iter_errors(instance), key=lambda e: list(e.path))
    if errs:
        raise ContractViolation(name, [f"{'/'.join(map(str, e.path)) or '<root>'}: {e.message}" for e in errs])


EVENT_PAYLOAD_SCHEMAS = {
    "INCIDENT_CREATED": "events/incident_created.schema.json",
    "INCIDENT_STATUS_CHANGED": "events/incident_status_changed.schema.json",
    "TASK_CREATED": "events/task_created.schema.json",
    "TASK_UPDATED": "events/task_updated.schema.json",
    "COMMENT_ADDED": "events/comment_added.schema.json",
    "EVIDENCE_ADDED": "events/evidence_added.schema.json",
    "ANOMALY_DETECTED": "events/anomaly_detected.schema.json",
    "CORRELATION_RESULT": "events/correlation_result.schema.json",
    "RCA_RESULT": "events/rca_result.schema.json",
    "IMPACT_RESULT": "events/impact_result.schema.json",
    "RECOVERY_EVIDENCE": "events/recovery_evidence.schema.json",
    "ACTION_REQUESTED": "events/action_requested.schema.json",
    "ACTION_APPROVED": "events/action_approved.schema.json",
    "ACTION_REJECTED": "events/action_rejected.schema.json",
    "ACTION_EXECUTED": "events/action_executed.schema.json",
    "ACTION_EXPIRED": "events/action_expired.schema.json",
}


def validate_event(event: dict) -> None:
    """Envelope first, then the payload schema for that event_type (when one is frozen)."""
    validate("events/event_envelope.schema.json", event)
    payload_schema = EVENT_PAYLOAD_SCHEMAS.get(event["event_type"])
    if payload_schema:
        validate(payload_schema, event["payload"])
