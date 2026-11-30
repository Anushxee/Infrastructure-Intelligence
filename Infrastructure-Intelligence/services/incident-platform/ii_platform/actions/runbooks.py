"""Contextual runbook GUIDANCE. Matching is generic and uses ONLY the incident's stored data (primary suspect, anomalous metrics) and the
declared service kinds in shared/constants/runbooks.json - never a scenario id. Suggested actions are pre-filled requests for a human; every
one is validated against the action allowlist right here, and an invalid suggestion is shown as invalid (with the reason), not hidden."""
from __future__ import annotations
import json
from functools import lru_cache

from ii_shared import contracts
from ..incident.service import get_incident
from . import catalog
from .catalog import ActionError


@lru_cache(maxsize=None)
def runbook_defs() -> dict:
    return json.loads((contracts.shared_dir() / "constants" / "runbooks.json").read_text(encoding="utf-8"))


def _suggestion(act: dict, suspect: str | None, open_actions: list[dict]) -> dict:
    atype = act["action_type"]
    out = {"action_type": atype, "parameters": None, "valid": False, "problem": None, "risk_level": None, "approval": None, "open_action": None}
    try:
        s = catalog.spec(atype)
        out["risk_level"] = s["risk_level"]
        out["approval"] = "none (read-only, auto-approved by policy)" if s["risk_level"] == "low" else "a different admin must approve"
        params = {}
        for k, src in act.get("parameters_from", {}).items():
            if src != "primary_suspect":
                raise ActionError(f"unsupported parameter source {src!r}")
            if not suspect:
                raise ActionError("the incident has no primary suspect yet, so the target is unknown")
            params[k] = suspect
        clean, _ = catalog.validate(atype, params)
        out.update(parameters=clean, valid=True)
        hit = next((a for a in open_actions if a["action_type"] == atype and a["parameters"] == clean), None)
        if hit:
            out["open_action"] = {"action_id": str(hit["id"]), "status": hit["status"]}
    except ActionError as e:
        out["problem"] = e.message
    return out


def runbooks_for_incident(conn, incident_id: str) -> dict:
    inc = get_incident(conn, incident_id)
    defs = runbook_defs()
    suspect = inc["primary_suspect"]
    kind = defs["service_kinds"].get(suspect) if suspect else None
    metrics = sorted({r["metric"] for r in conn.execute("SELECT DISTINCT metric FROM anomalies WHERE incident_id=%s", (incident_id,)).fetchall()})
    open_actions = conn.execute("SELECT id, action_type, parameters, status FROM actions WHERE incident_id=%s AND status IN ('PENDING_APPROVAL','APPROVED','EXECUTING')", (incident_id,)).fetchall()
    matched = []
    for rb in defs["runbooks"]:
        aw = rb["applies_when"]
        if not aw:
            continue
        why = []
        if kind and kind in aw.get("suspect_kinds", []):
            why.append(f"primary suspect {suspect} is declared as kind '{kind}'")
        hit = sorted(set(metrics) & set(aw.get("metrics_any", [])))
        if hit:
            why.append("the incident has anomalies on " + ", ".join(hit))
        if why:
            matched.append((len(why), rb, why))
    if not matched:
        matched = [(0, rb, ["no specific runbook matched this incident's suspect or metrics; showing generic triage"]) for rb in defs["runbooks"] if not rb["applies_when"]]
    matched.sort(key=lambda t: -t[0])
    books = []
    for _, rb, why in matched:
        steps = []
        for st in rb["steps"]:
            step = {"step_id": st["step_id"], "kind": st["kind"], "text": st["text"], "suggested_action": None}
            if st["kind"] == "action":
                step["suggested_action"] = _suggestion(st["action"], suspect, open_actions)
            steps.append(step)
        books.append({"runbook_id": rb["runbook_id"], "title": rb["title"], "match_reasons": why, "steps": steps})
    return {"incident_id": incident_id, "primary_suspect": suspect, "suspect_kind": kind, "anomalous_metrics": metrics, "runbooks": books,
            "note": "Guidance only. A suggested action is not executed: a human must submit it, it is validated against the allowlist, and risky ones need another admin's approval."}
