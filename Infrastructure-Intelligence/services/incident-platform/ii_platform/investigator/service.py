from __future__ import annotations
from ..incident.service import PlatformError
from .context import build_context
from .guard import ground
from .provider import QUESTIONS, classify_question


class UnsupportedQuestion(PlatformError):
    code, http_status = "UNSUPPORTED_QUESTION", 400


def investigate(conn, incident_id: str, question: str, provider) -> dict:
    kind = classify_question(question)
    if kind is None:
        raise UnsupportedQuestion("this investigator answers a fixed set of questions about stored evidence", supported=QUESTIONS)
    ctx = build_context(conn, incident_id, with_similar=(kind == "similar_incidents"))
    out = ground(provider.propose(kind, ctx), ctx, kind, getattr(provider, "name", "unknown"))
    out["question"] = QUESTIONS[kind]
    out["cited_facts"] = [{"ref": r, "kind": ctx["facts"][r]["kind"], "text": ctx["facts"][r]["text"]} for r in out["evidence_refs"]]
    return out
