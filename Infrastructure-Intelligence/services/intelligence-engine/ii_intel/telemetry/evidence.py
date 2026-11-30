"""Telemetry -> Evidence (shared/contracts/evidence/evidence.schema.json).

Every statement is generated from the metric's own fields (no free-form claims). Provenance follows the
source: simulation => 'simulated'; everything else => 'observed'. Telemetry can never be 'predicted'.
Missing telemetry is NOT evidence; it is reported as `missing_evidence` strings (see store.Freshness).
"""
from __future__ import annotations
import uuid

from .models import Metric

EVIDENCE_NS = uuid.UUID("c9b7a2f4-18de-4b27-8c0b-5d3a9e6f1b22")


def metric_to_evidence(m: Metric) -> dict:
    return {
        "evidence_id": str(uuid.uuid5(EVIDENCE_NS, m.metric_id)),
        "evidence_type": "metric",
        "source_ref": m.metric_id,
        "provenance": m.provenance,
        "summary": f"{m.metric} = {m.value:g} {m.unit} on {m.service_id} at {m.timestamp} (source: {m.source})",
        "observed_at": m.timestamp,
        "weight": None,
        "confidence": None,
        "payload": m.to_dict(),
    }
