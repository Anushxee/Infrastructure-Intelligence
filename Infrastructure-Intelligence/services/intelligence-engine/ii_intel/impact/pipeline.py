"""Impact -> events, in the ORDER the platform requires: EVIDENCE_ADDED for every evidence the observed impact cites, then IMPACT_RESULT."""
from __future__ import annotations
import uuid

from .. import contracts
from ..evidence import EvidenceGraph
from ..rca.models import RCA_NS
from ..rca.pipeline import build_evidence_event
from .engine import ImpactResult, analyze


def build_impact_event(result: ImpactResult, *, incident_id: str, correlation_id: str, occurred_at: str, producer: str = "intelligence-engine") -> dict:
    p = result.payload
    key = "|".join([incident_id, occurred_at, p["priority"], str(p["blast_radius"]), *p["affected_services"], *(",".join(o["evidence_refs"]) for o in p["observed_impact"])])
    ev = {"event_id": str(uuid.uuid5(RCA_NS, "impact-event|" + key)), "event_type": "IMPACT_RESULT", "schema_version": 1, "occurred_at": occurred_at,
          "producer": producer, "correlation_id": correlation_id, "incident_id": incident_id, "payload": p}
    contracts.validate_event(ev)
    return ev


def impact_and_emit(graph: EvidenceGraph, correlation: dict, *, incident_id: str, rca: dict | None = None, **kw) -> tuple[ImpactResult, list[dict]]:
    """occurred_at = correlation window_end (else latest cited evidence time); never the wall clock."""
    result = analyze(graph, correlation, rca, **kw)
    cid = correlation["incident_candidate_id"]
    cited = sorted({r for o in result.payload["observed_impact"] for r in o["evidence_refs"]})
    at = correlation.get("window_end") or max((graph.get(r).observed_at for r in cited), default=None)
    if at is None:
        raise ValueError("no observed impact and no window_end: there is nothing to publish")
    events = [build_evidence_event(graph.get(r), incident_id=incident_id, correlation_id=cid, occurred_at=graph.get(r).observed_at) for r in cited]
    events.append(build_impact_event(result, incident_id=incident_id, correlation_id=cid, occurred_at=at))
    return result, events
