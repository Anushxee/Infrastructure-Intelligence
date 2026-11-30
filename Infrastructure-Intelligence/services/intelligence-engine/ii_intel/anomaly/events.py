"""Anomaly -> ANOMALY_DETECTED EventEnvelope (validated against the frozen contracts before it leaves the engine)."""
from __future__ import annotations
import uuid

from .. import contracts
from .base import Anomaly
from .zscore import ANOMALY_NS


def build_event(a: Anomaly, *, correlation_id: str | None = None, producer: str = "intelligence-engine") -> dict:
    """event_id is deterministic from anomaly_id: re-emitting the same anomaly produces the SAME event_id, so the
    platform's idempotency can recognise the duplicate."""
    ev = {"event_id": str(uuid.uuid5(ANOMALY_NS, f"event|{a.anomaly_id}")), "event_type": "ANOMALY_DETECTED", "schema_version": 1,
          "occurred_at": a.window_end, "producer": producer,
          "correlation_id": correlation_id or str(uuid.uuid5(ANOMALY_NS, f"corr|{a.anomaly_id}")),
          "incident_id": None, "payload": a.to_payload()}
    contracts.validate_event(ev)
    return ev
