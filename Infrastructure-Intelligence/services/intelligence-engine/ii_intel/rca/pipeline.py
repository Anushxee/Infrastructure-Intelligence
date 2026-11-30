"""RCA -> events, in the ORDER the platform requires: an EVIDENCE_ADDED for every evidence a hypothesis cites, then RCA_RESULT.
The platform refuses an RCA_RESULT whose evidence it cannot resolve, so the producer must publish the evidence first."""
from __future__ import annotations
import uuid

from .. import contracts
from ..evidence import EvidenceGraph
from .engine import analyze
from .models import RCA_NS, RcaResult


def build_evidence_event(e, *, incident_id: str, correlation_id: str, occurred_at: str, producer: str = "intelligence-engine") -> dict:
    ev = {"event_id": str(uuid.uuid5(RCA_NS, f"evidence-event|{incident_id}|{e.evidence_id}")), "event_type": "EVIDENCE_ADDED", "schema_version": 1,
          "occurred_at": occurred_at, "producer": producer, "correlation_id": correlation_id, "incident_id": incident_id, "payload": e.to_dict()}
    contracts.validate_event(ev)
    return ev


def build_rca_event(result: RcaResult, *, incident_id: str, correlation_id: str, occurred_at: str, producer: str = "intelligence-engine") -> dict:
    """event_id is a function of the full result content and its occurred_at: re-running on unchanged evidence yields the same event (idempotent);
    any change in ranking, scores, suspect or evidence yields a new one."""
    p = result.payload
    key = "|".join([incident_id, occurred_at, str(p["primary_suspect"]), p["confidence_state"],
                    *(f"{h['entity_id']}:{h['score']}:{h['confidence']}:{','.join(h['evidence_refs'])}" for h in p["hypotheses"])])
    ev = {"event_id": str(uuid.uuid5(RCA_NS, "rca-event|" + key)), "event_type": "RCA_RESULT", "schema_version": 1, "occurred_at": occurred_at,
          "producer": producer, "correlation_id": correlation_id, "incident_id": incident_id, "payload": p}
    contracts.validate_event(ev)
    return ev


def rca_and_emit(graph: EvidenceGraph, correlation: dict, *, incident_id: str, config: dict | None = None) -> tuple[RcaResult, list[dict]]:
    """Run the deterministic RCA and return (result, [EVIDENCE_ADDED..., RCA_RESULT]). occurred_at = the correlation window end (else the latest cited evidence time), never the wall clock."""
    result = analyze(graph, correlation, config)
    cid = correlation["incident_candidate_id"]
    cited = sorted({r for h in result.payload["hypotheses"] for r in h["evidence_refs"]})
    at = correlation.get("window_end") or max((graph.get(r).observed_at for r in cited), default=None)   # window_end is optional in the contract
    if at is None:
        raise ValueError("no hypothesis and no window_end: there is nothing to publish")
    events = [build_evidence_event(graph.get(r), incident_id=incident_id, correlation_id=cid, occurred_at=graph.get(r).observed_at) for r in cited]   # stable per evidence: re-runs under a later window re-send identical events
    events.append(build_rca_event(result, incident_id=incident_id, correlation_id=cid, occurred_at=at))
    return result, events
