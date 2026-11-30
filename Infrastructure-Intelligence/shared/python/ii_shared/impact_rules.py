"""Semantic rules for an IMPACT_RESULT payload that JSON Schema cannot express. Pure, shared by the intelligence engine (before emitting)
and the incident platform (on ingestion). Resolving evidence refs is separate (engine: EvidenceGraph, platform: the incident's evidence rows)."""
from __future__ import annotations
import json

from . import contracts


class ImpactInvalid(ValueError):
    def __init__(self, problems: list[str]):
        self.problems = problems
        super().__init__("; ".join(problems))


def _targets() -> dict:
    return json.loads((contracts.shared_dir() / "constants" / "priority.json").read_text(encoding="utf-8"))["response_target_minutes"]


def check(payload: dict) -> list[str]:
    """Problems (empty = consistent). Assumes the payload already passed impact_result.schema.json."""
    out: list[str] = []
    want = _targets()[payload["priority"]]
    if payload["response_target_minutes"] != want:
        out.append(f"response_target_minutes {payload['response_target_minutes']} does not match priority {payload['priority']} (target is {want})")
    if payload["priority"] != "LOW" and not payload.get("observed_impact"):
        out.append(f"priority {payload['priority']} requires OBSERVED impact with evidence; predicted impact alone cannot raise priority above LOW")
    if not payload["affected_services"]:
        out.append("affected_services is empty: there is no impact to assess")
    if payload["affected_services"] != sorted(set(payload["affected_services"])):
        out.append("affected_services must be unique and sorted")
    if payload["business_capability"] is None and payload["customer_path"]:
        out.append("customer_path is set but business_capability is null")
    if payload["business_capability"] is not None and not payload["customer_path"]:
        out.append("business_capability is named but customer_path is empty")
    for i, p in enumerate(payload.get("predicted_impact", [])):
        if not p["basis"].strip():
            out.append(f"predicted_impact[{i}] has a blank basis")
        if not p["description"].strip():
            out.append(f"predicted_impact[{i}] has a blank description")
    for i, o in enumerate(payload.get("observed_impact", [])):
        if not o["description"].strip():
            out.append(f"observed_impact[{i}] has a blank description")
    if any(not r.strip() for r in payload["priority_rationale"]):
        out.append("priority_rationale has a blank line")
    return out


def validate(payload: dict) -> None:
    p = check(payload)
    if p:
        raise ImpactInvalid(p)
