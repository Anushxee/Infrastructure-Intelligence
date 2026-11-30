"""Semantic rules for an RCA_RESULT payload that JSON Schema cannot express. Pure (no DB, no evidence graph), so BOTH the
intelligence engine (before emitting) and the incident platform (on ingestion) apply exactly the same checks.

Resolving evidence refs against actual evidence is separate: the engine checks them against its EvidenceGraph, the platform against the
incident's evidence table. This module only checks internal consistency and the 'never force a root cause' rules."""
from __future__ import annotations

TOL = 1e-9


class RcaInvalid(ValueError):
    def __init__(self, problems: list[str]):
        self.problems = problems
        super().__init__("; ".join(problems))


def check(payload: dict) -> list[str]:
    """Return a list of problems (empty = consistent). Assumes the payload already passed the RCA_RESULT JSON schema."""
    out: list[str] = []
    hyps, state, suspect = payload["hypotheses"], payload["confidence_state"], payload["primary_suspect"]
    listed = {e["ref"] for e in payload["evidence"]}
    seen_entities: set[str] = set()
    for i, h in enumerate(hyps):
        tag = f"hypothesis[{i}] ({h['entity_id']})"
        if not h["evidence_refs"]:
            out.append(f"{tag}: has no evidence_refs")
        if h["entity_id"] in seen_entities:
            out.append(f"{tag}: duplicate entity")
        seen_entities.add(h["entity_id"])
        if h["confidence"] > h["score"] + TOL:
            out.append(f"{tag}: confidence {h['confidence']} exceeds score {h['score']} (confidence is score x completeness penalties, so it cannot be higher)")
        missing = [r for r in h["evidence_refs"] if r not in listed]
        if missing:
            out.append(f"{tag}: evidence_refs {missing} are not listed in payload.evidence")
        if i and hyps[i - 1]["score"] < h["score"] - TOL:
            out.append(f"{tag}: hypotheses are not ranked by descending score")
    if state == "UNCERTAIN":
        if suspect is not None:
            out.append("UNCERTAIN result must not name a primary_suspect")
    else:
        if suspect is None:
            out.append(f"{state} result must name a primary_suspect")
        elif not hyps or hyps[0]["entity_id"] != suspect:
            out.append("primary_suspect must be the top-ranked hypothesis")
    if suspect is not None and not any(h["entity_id"] == suspect for h in hyps):
        out.append("primary_suspect has no hypothesis")
    if state == "CONFIDENT" and payload["missing_evidence"] and any("topology" in m and ("stale" in m or "unavailable" in m) for m in payload["missing_evidence"]):
        out.append("CONFIDENT is not allowed while topology is stale or unavailable")
    return out


def validate(payload: dict) -> None:
    p = check(payload)
    if p:
        raise RcaInvalid(p)
