"""CORRELATION_RESULT EventEnvelope construction (validated against the frozen contract)."""
from __future__ import annotations
import uuid

from .. import contracts
from .models import CORR_NS


def build_correlation_event(result: dict, *, producer: str = "intelligence-engine") -> dict:
    """event_id depends on the group's exact membership: re-emitting an unchanged group yields the same event_id (idempotent);
    a group that grew yields a new event. correlation_id = incident_candidate_id, the key the platform attaches by."""
    key = "|".join([result["incident_candidate_id"], *result["anomaly_ids"], *result.get("topology_changes", []), str(len(result["links"]))])
    ev = {"event_id": str(uuid.uuid5(CORR_NS, "event|" + key)), "event_type": "CORRELATION_RESULT", "schema_version": 1, "occurred_at": result["window_end"],
          "producer": producer, "correlation_id": result["incident_candidate_id"], "incident_id": None, "payload": result}
    contracts.validate_event(ev)
    return ev
