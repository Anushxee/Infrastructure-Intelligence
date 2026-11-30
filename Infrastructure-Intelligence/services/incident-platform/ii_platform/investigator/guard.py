"""The guard sits between ANY provider and the user. A claim survives only if it cites at least one ref that exists in the incident's context.
Confidence is derived from the RCA state and can never be raised by a provider. Only runbook-suggested, allowlisted actions pass, and they never execute."""
from __future__ import annotations

CONF = {"CONFIDENT": "high", "PLAUSIBLE": "medium", "UNCERTAIN": "low"}


def ground(proposal: dict, ctx: dict, kind: str, provider: str) -> dict:
    facts = ctx["facts"]
    kept, rejected = [], []
    for c in proposal.get("claims") or []:
        refs = [r for r in (c.get("evidence_refs") or []) if isinstance(r, str)]
        bad = [r for r in refs if r not in facts]
        if not refs:
            rejected.append({"text": str(c.get("text"))[:300], "reason": "no evidence reference cited"})
        elif bad:
            rejected.append({"text": str(c.get("text"))[:300], "reason": "cites evidence that does not exist for this incident: " + ", ".join(bad[:3])})
        else:
            kept.append({"text": str(c["text"]), "evidence_refs": refs})
    suggested = {(f["data"]["suggested_action"]["action_type"], repr(f["data"]["suggested_action"]["parameters"])): ref
                 for ref, f in facts.items() if f["kind"] == "runbook" and f["data"]["suggested_action"] and f["data"]["suggested_action"]["valid"]}
    actions, dropped = [], []
    for a in proposal.get("safe_actions") or []:
        ref = suggested.get((a.get("action_type"), repr(a.get("parameters"))))
        (actions if ref else dropped).append({"action_type": a.get("action_type"), "parameters": a.get("parameters"), "fact_ref": ref, "executes": False,
                                             "requires": "a human must submit it; risky actions need a different admin's approval"} if ref else
                                            {"action_type": a.get("action_type"), "reason": "not a valid runbook-suggested allowlisted action for this incident"})
    state = (ctx["rca"] or {}).get("confidence_state")
    conf = CONF.get(state, "low")
    refs = sorted({r for c in kept for r in c["evidence_refs"]})
    grounded = bool(kept) or kind in ("similar_incidents",) and not rejected
    return {"question_kind": kind, "provider": provider, "answer": proposal.get("answer") if kept or not rejected else "No grounded answer could be produced from the recorded evidence.",
            "claims": kept, "rejected_claims": rejected, "evidence_refs": refs, "missing_evidence": list(proposal.get("missing_evidence") or []),
            "next_checks": list(proposal.get("next_checks") or []) if kept else [], "safe_actions": actions, "rejected_actions": dropped,
            "confidence": {"level": conf, "basis": f"RCA confidence state {state}" if state else "no RCA result recorded", "capped_by_rca": True},
            "grounded": grounded, "executes_anything": False,
            "notice": "AI assistance over stored evidence. It is not a source of truth and it never executes actions."}
