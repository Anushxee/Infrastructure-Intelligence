"""Providers PROPOSE answers as structured JSON: {answer, claims:[{text, evidence_refs}], missing_evidence, next_checks, safe_actions:[{action_type, parameters, fact_ref}], confidence}.
The default provider is deterministic (rules over the citable context): no external LLM, no network, free. A future LLM provider must return the same shape and goes through the same guard."""
from __future__ import annotations

QUESTIONS = {
    "what_is_happening": "What is happening?",
    "why_probably": "Why is it probably happening?",
    "supporting_evidence": "What evidence supports that?",
    "missing_evidence": "What evidence is missing?",
    "investigate_next": "What should I investigate next?",
    "similar_incidents": "What similar incidents happened before?",
    "safe_action": "What safe action is recommended?",
}
_KEYWORDS = [("similar_incidents", ("similar", "before", "previous", "history", "happened before")), ("missing_evidence", ("missing", "unknown", "don't know", "gap")),
             ("supporting_evidence", ("evidence", "support", "prove", "why do you think")), ("safe_action", ("action", "fix", "mitigat", "restart", "recommend")),
             ("investigate_next", ("next", "investigate", "check", "look at")), ("why_probably", ("why", "cause", "root")), ("what_is_happening", ("what is happening", "what's happening", "happening", "going on", "status", "summar"))]


def classify_question(text: str) -> str | None:
    t = (text or "").strip().lower()
    if t in QUESTIONS:
        return t
    for kind, q in QUESTIONS.items():
        if t == q.lower().rstrip("?"):
            return kind
    for kind, words in _KEYWORDS:
        if any(w in t for w in words):
            return kind
    return None


def _claim(ctx, text, *refs):
    return {"text": text, "evidence_refs": [r for r in refs if r]}


class DeterministicProvider:
    name = "deterministic-rules-v1"

    def propose(self, kind: str, ctx: dict) -> dict:
        f, r, rca = ctx["facts"], ctx["refs"], ctx["rca"]
        claims, missing, checks, actions, answer = [], [], [], [], ""
        if kind == "what_is_happening":
            if r["created"]: claims.append(_claim(ctx, f["event:" + r["created"].split(":")[1]]["text"], r["created"]))
            if r["anomalies"]: claims.append(_claim(ctx, f"{len(r['anomalies'])} anomalies are recorded on this incident.", *r["anomalies"][:5]))
            if r["corr"]: claims.append(_claim(ctx, f[r["corr"]]["text"], r["corr"]))
            if r["impact"]: claims.append(_claim(ctx, f[r["impact"]]["text"], r["impact"]))
            if r["recovery"]: claims.append(_claim(ctx, f[r["recovery"]]["text"], r["recovery"]))
            answer = "Summary of the recorded state of this incident." if claims else "Nothing is recorded for this incident yet."
        elif kind in ("why_probably", "supporting_evidence"):
            if rca and r["rca"]:
                claims.append(_claim(ctx, f[r["rca"]]["text"], r["rca"]))
                if kind == "why_probably":
                    claims += [_claim(ctx, f"Reason recorded by the RCA: {x}", r["rca"]) for x in rca["reasons"][:4]]
                    if rca["confidence_state"] != "CONFIDENT": claims.append(_claim(ctx, "This is a hypothesis, not a confirmed root cause: the RCA confidence state is not CONFIDENT.", r["rca"]))
                else:
                    cited = [x for x in rca["evidence_refs"] if x in f] or []
                    pool = cited or r["evidence"][:8]
                    claims += [_claim(ctx, f[x]["text"], x) for x in pool[:8]]
                    if not pool: missing.append("The RCA's evidence references are not stored as evidence rows for this incident.")
                answer = "Grounded in the latest RCA result." if claims else "No grounded explanation is available."
            else:
                answer = "No RCA result is recorded yet, so no cause can be proposed."; missing.append("RCA has not produced a result for this incident.")
        elif kind == "missing_evidence":
            if rca and r["rca"]:
                missing += list(rca["missing_evidence"])
                claims.append(_claim(ctx, f"The RCA itself lists {len(rca['missing_evidence'])} piece(s) of missing evidence.", r["rca"]))
                answer = "Missing evidence as declared by the RCA." if missing else "The RCA declares no missing evidence (that does not prove none exists)."
            else:
                missing.append("RCA has not run, so what is missing cannot be stated."); answer = "RCA has not run."
            if ctx["recovery"]["blocking"]: missing += [f"Recovery: {b}" for b in ctx["recovery"]["blocking"]]
        elif kind == "investigate_next":
            if rca and r["rca"]:
                claims += [_claim(ctx, f"Obtain: {m}", r["rca"]) for m in rca["missing_evidence"]]
            claims += [_claim(ctx, f"Runbook check: {f[x]['text']}", x) for x in r["checks"][:5]]
            if r["recovery"]:
                claims += [_claim(ctx, f"Recovery blocker: {m}", r["recovery"]) for m in ctx["recovery"]["blocking"]]
            checks = [c["text"] for c in claims]
            answer = "Suggested next checks, each tied to the recorded fact that motivates it." if claims else "No grounded next checks are available."
        elif kind == "similar_incidents":
            claims = [_claim(ctx, f[x]["text"], x) for x in r["similar"]]
            if claims: answer = f"{len(claims)} past incident(s) are structurally similar; each is shown with why."
            else: answer = "No past incident is similar enough to claim a match."; missing.append("No stored incident reached the similarity threshold (historical memory may simply be small).")
        elif kind == "safe_action":
            for x in r["actions"]:
                a = f[x]["data"]["suggested_action"]
                actions.append({"action_type": a["action_type"], "parameters": a["parameters"], "fact_ref": x})
                claims.append(_claim(ctx, f"Runbook suggests {a['action_type']} on {a['parameters']} (risk {a['risk_level']}; approval: {a['approval']}).", x))
            answer = "Suggestions only. A human must submit and (if risky) another admin must approve; nothing is executed." if claims else "The runbook has no valid action to suggest for this incident."
        return {"answer": answer, "claims": claims, "missing_evidence": missing, "next_checks": checks, "safe_actions": actions}
