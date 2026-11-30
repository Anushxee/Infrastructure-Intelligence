"""Postmortem + morning handoff (Stage 17). Built ONLY from stored incident data. Every fact carries its source (event sequence / table row); anything not recorded is
reported as not recorded - never filled in. Recommendations are rule-based follow-ups, each naming the recorded fact that triggered it; they are not findings."""
from __future__ import annotations
from datetime import datetime, timezone

from . import collab
from .recovery import recovery_state
from .service import get_incident

TERMINAL = ("RESOLVED", "FALSE_POSITIVE")


def _z(t) -> str | None:
    return None if t is None else t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _mins(a: datetime, b: datetime) -> float:
    return round((b - a).total_seconds() / 60, 1)


def _latest(events: list[dict], et: str) -> dict | None:
    xs = [e for e in events if e["event_type"] == et]
    return xs[-1] if xs else None


def build_postmortem(conn, incident_id: str, *, now: datetime) -> dict:
    inc = get_incident(conn, incident_id)
    ev = conn.execute("SELECT event_id, sequence, event_type, occurred_at, producer, actor, payload FROM incident_events WHERE incident_id=%s ORDER BY sequence", (incident_id,)).fetchall()
    tasks, comments = collab.list_tasks(conn, incident_id), collab.list_comments(conn, incident_id)
    evidence = collab.list_evidence(conn, incident_id)
    actions = conn.execute("SELECT * FROM actions WHERE incident_id=%s ORDER BY requested_at", (incident_id,)).fetchall()
    anomalies = collab.list_anomalies(conn, incident_id)
    rca, imp, rec = _latest(ev, "RCA_RESULT"), _latest(ev, "IMPACT_RESULT"), recovery_state(conn, incident_id)
    corr = _latest(ev, "CORRELATION_RESULT")
    status_ev = [e for e in ev if e["event_type"] == "INCIDENT_STATUS_CHANGED"]
    ack = next((e for e in status_ev if e["payload"]["to_status"] == "ACKNOWLEDGED"), None)
    ended = inc["resolved_at"]
    first_anom = min((a["observed_at"] for a in anomalies), default=None)
    src = lambda e: {"event_id": str(e["event_id"]), "sequence": e["sequence"]}

    timing = {"detected_at": _z(inc["detected_at"]), "first_anomaly_observed_at": _z(first_anom), "first_response_at": _z(ack["occurred_at"]) if ack else None,
              "response_target_minutes": inc["response_target_minutes"], "response_deadline": _z(inc["response_deadline"]),
              "first_response_minutes": _mins(inc["detected_at"], ack["occurred_at"]) if ack else None,
              "first_response_met_target": (ack["occurred_at"] <= inc["response_deadline"]) if ack else None,
              "resolved_at": _z(ended), "duration_minutes": _mins(inc["detected_at"], ended) if ended else None,
              "ongoing": inc["status"] not in TERMINAL, "elapsed_minutes_so_far": _mins(inc["detected_at"], now) if inc["status"] not in TERMINAL else None,
              "reopen_count": inc["reopen_count"] if "reopen_count" in inc else None,
              "note": "Response targets are targets, not repair-time guarantees. Times are the recorded timestamps (scenario runs use the platform clock; their telemetry time basis is simulated)."}
    root = None
    if rca:
        p = rca["payload"]
        top = p["hypotheses"][0] if p["hypotheses"] else None
        root = {"primary_suspect": p["primary_suspect"], "confidence_state": p["confidence_state"], "top_score": top["score"] if top else None, "top_confidence": top["confidence"] if top else None,
                "established": p["confidence_state"] == "CONFIDENT",
                "statement": ("Likely root cause (not independently confirmed): " + p["primary_suspect"]) if p["primary_suspect"] else "No root cause established: the RCA abstained for lack of evidence.",
                "reasons": top["reasons"] if top else [], "alternatives": [{"entity_id": h["entity_id"], "score": h["score"]} for h in p["hypotheses"][1:4]],
                "missing_evidence": p["missing_evidence"], "source": src(rca)}
    ev_by_id = {str(e["id"]): e for e in evidence}
    refs = (rca["payload"]["hypotheses"][0]["evidence_refs"] if rca and rca["payload"]["hypotheses"] else [])
    supporting = [{"evidence_id": r["ref"] if isinstance(r, dict) else str(r), "type": r.get("type") if isinstance(r, dict) else None,
                   "in_incident": (r["ref"] if isinstance(r, dict) else str(r)) in ev_by_id} for r in refs]
    impact = None
    if imp:
        q = imp["payload"]
        impact = {"priority_from_analysis": q["priority"], "blast_radius": q["blast_radius"], "business_capability": q["business_capability"], "customer_path": q["customer_path"], "affected_services": q["affected_services"],
                  "observed": q["observed_impact"], "predicted_NOT_OBSERVED": q["predicted_impact"], "source": src(imp)}
    actions_out = [{"action_id": str(a["id"]), "action_type": a["action_type"], "risk_level": a["risk_level"], "status": a["status"], "requested_by": a["requested_by"], "approved_by": a["approved_by"],
                    "requested_at": _z(a["requested_at"]), "executed_at": _z(a["executed_at"]), "mode": (a["result"] or {}).get("mode"), "effects_applied": (a["result"] or {}).get("effects_applied"),
                    "summary": (a["result"] or {}).get("summary")} for a in actions]
    open_tasks = [t for t in tasks if t["status"] != "DONE"]
    recommendations = []
    add = lambda text, basis: recommendations.append({"kind": "suggested follow-up (rule-based; not a finding)", "text": text, "basis": basis})
    for t in open_tasks: add(f"Complete or close task: {t['title']}", f"task {t['id']} is {t['status']}" + ("" if t["assignee"] else " and unassigned"))
    if root and root["missing_evidence"]:
        for m in root["missing_evidence"]: add(f"Collect missing evidence: {m}", f"RCA event seq {root['source']['sequence']} listed it as missing")
    if root and not root["established"]: add("Treat the suspect as unconfirmed until more evidence is gathered", f"RCA confidence state is {root['confidence_state']}")
    if timing["first_response_met_target"] is False: add("Review how the incident reached a responder: first response exceeded the target", f"first response {timing['first_response_minutes']} min vs target {inc['response_target_minutes']} min")
    if ack is None and inc["status"] not in TERMINAL: add("Acknowledge the incident - nobody has responded yet", "no ACKNOWLEDGED status change recorded")
    if rec["phase"] in ("NOT_VERIFIED", "AWAITING_EVIDENCE"): add("Recovery is not verified - do not resolve", "; ".join(rec["blocking"]) or rec["phase"])
    if rec["phase"] == "REGRESSED": add("Recovery regressed after resolution - reopen and investigate", "a failed RECOVERY_EVIDENCE was recorded after RESOLVED")
    if impact and impact["predicted_NOT_OBSERVED"]: add("Watch the predicted (not yet observed) impacts", f"{len(impact['predicted_NOT_OBSERVED'])} predicted impact(s) in IMPACT_RESULT seq {impact['source']['sequence']}")
    for a in actions_out:
        if a["status"] in ("FAILED", "REJECTED", "EXPIRED"): add(f"Review why action {a['action_type']} ended {a['status']}", f"action {a['action_id']}")
    return {"incident_id": incident_id, "generated_at": _z(now), "draft": inc["status"] not in TERMINAL, "state": "DRAFT - incident still open; facts may change" if inc["status"] not in TERMINAL else f"FINAL - incident {inc['status']}",
            "sources": "incident row + durable incident_events + tasks/comments/evidence/actions tables; nothing inferred beyond them",
            "what_happened": {"title": inc["title"], "status": inc["status"], "priority": inc["priority"], "priority_source": inc["priority_source"], "priority_rationale": inc["priority_rationale"],
                              "affected_services": inc["affected_services"], "anomaly_count": len(anomalies),
                              "alerts": {"raw": corr["payload"]["alert_count_raw"], "grouped": corr["payload"]["alert_count_grouped"], "source": src(corr)} if corr else None,
                              "provenance": sorted({e["provenance"] for e in evidence}) if evidence else []},
            "timing": timing, "root_cause": root or {"recorded": False, "statement": "No RCA result has been recorded for this incident."},
            "supporting_evidence": {"recorded": bool(refs), "items": supporting, "evidence_total_in_incident": len(evidence)},
            "impact": impact or {"recorded": False, "statement": "No impact analysis has been recorded for this incident."},
            "status_history": [{"sequence": e["sequence"], "at": _z(e["occurred_at"]), "from": e["payload"]["from_status"], "to": e["payload"]["to_status"], "actor": e["payload"]["actor"], "reason": e["payload"]["reason"]} for e in status_ev],
            "response_actions": {"actions": actions_out, "comments": len(comments), "tasks_total": len(tasks), "tasks_done": len(tasks) - len(open_tasks)},
            "recovery": {"phase": rec["phase"], "verified": rec["can_resolve"] or rec["phase"] == "RESOLVED" and not rec["failed_checks"], "latest": rec["latest"], "failed_checks": rec["failed_checks"], "blocking": rec["blocking"]},
            "remaining_tasks": [{"task_id": str(t["id"]), "title": t["title"], "status": t["status"], "assignee": t["assignee"]} for t in open_tasks],
            "missing_evidence": root["missing_evidence"] if root else [], "recommendations": recommendations}


def to_markdown(pm: dict) -> str:
    w, t, r = pm["what_happened"], pm["timing"], pm["root_cause"]
    L = [f"# Postmortem: {w['title']}", f"_{pm['state']} · generated {pm['generated_at']}_", "", "## What happened",
         f"- Status **{w['status']}**, priority **{w['priority']}** ({w['priority_source']}); affected: {', '.join(w['affected_services']) or 'not recorded'}",
         f"- {w['anomaly_count']} anomalies" + (f", {w['alerts']['raw']} raw alerts grouped into {w['alerts']['grouped']}" if w["alerts"] else "")]
    L += ["", "## Timing", f"- Detected {t['detected_at']}; first response {t['first_response_at'] or 'none recorded'}"
          + (f" ({t['first_response_minutes']} min; target {t['response_target_minutes']} min: {'met' if t['first_response_met_target'] else 'MISSED'})" if t["first_response_at"] else ""),
          f"- Resolved {t['resolved_at']} (duration {t['duration_minutes']} min)" if t["resolved_at"] else f"- Ongoing ({t['elapsed_minutes_so_far']} min so far)"]
    L += ["", "## Root cause", f"- {r['statement']}" + (f" ({r['confidence_state']})" if "confidence_state" in r else "")]
    L += [f"  - {x}" for x in r.get("reasons", [])]
    L += ["", "## Impact"]
    i = pm["impact"]
    if i.get("recorded") is False: L.append(f"- {i['statement']}")
    else:
        L += [f"- Observed: {o['description']}" for o in i["observed"]] + [f"- PREDICTED (not observed): {o['description']}" for o in i["predicted_NOT_OBSERVED"]]
    L += ["", "## Response"] + [f"- {a['action_type']} [{a['status']}] requested by {a['requested_by']}" + (f", approved by {a['approved_by']}" if a["approved_by"] else "") for a in pm["response_actions"]["actions"]]
    L += [f"- Tasks {pm['response_actions']['tasks_done']}/{pm['response_actions']['tasks_total']} done; {pm['response_actions']['comments']} comments"]
    L += ["", "## Recovery", f"- Phase {pm['recovery']['phase']}" + ("; " + "; ".join(pm["recovery"]["blocking"]) if pm["recovery"]["blocking"] else "")]
    L += ["", "## Remaining tasks"] + ([f"- [{x['status']}] {x['title']} ({x['assignee'] or 'unassigned'})" for x in pm["remaining_tasks"]] or ["- none"])
    L += ["", "## Missing evidence"] + ([f"- {m}" for m in pm["missing_evidence"]] or ["- none listed by RCA"])
    L += ["", "## Suggested follow-ups (rule-based, each with its basis)"] + ([f"- {x['text']} _(basis: {x['basis']})_" for x in pm["recommendations"]] or ["- none triggered"])
    return "\n".join(L) + "\n"


def build_handoff(conn, *, now: datetime, window_hours: int = 12) -> dict:
    rows = conn.execute("SELECT id FROM incidents ORDER BY created_at").fetchall()
    active, recent = [], []
    order = {"HIGH": 0, "MEDIUM": 1, "LOW": 2}
    for r in rows:
        iid = str(r["id"]); inc = get_incident(conn, iid)
        if inc["status"] in TERMINAL:
            if (now - inc["updated_at"]).total_seconds() <= window_hours * 3600:
                recent.append({"incident_id": iid, "title": inc["title"], "status": inc["status"], "priority": inc["priority"], "closed_at": _z(inc["resolved_at"] or inc["updated_at"]), "primary_suspect": inc["primary_suspect"]})
            continue
        tasks = collab.list_tasks(conn, iid); open_t = [t for t in tasks if t["status"] != "DONE"]
        pend = conn.execute("SELECT id, action_type, status, requested_by FROM actions WHERE incident_id=%s AND status IN ('PENDING_APPROVAL','APPROVED','EXECUTING') ORDER BY requested_at", (iid,)).fetchall()
        rec = recovery_state(conn, iid)
        last = conn.execute("SELECT event_type, occurred_at FROM incident_events WHERE incident_id=%s ORDER BY sequence DESC LIMIT 1", (iid,)).fetchone()
        left = (inc["response_deadline"] - now).total_seconds()
        first_resp = conn.execute("SELECT 1 FROM incident_events WHERE incident_id=%s AND event_type='INCIDENT_STATUS_CHANGED' AND payload->>'to_status'='ACKNOWLEDGED'", (iid,)).fetchone()
        overdue = left < 0 and not first_resp
        nxt = []
        if not first_resp: nxt.append({"text": "Acknowledge the incident (no first response recorded)" + (" - response target MISSED" if overdue else ""), "basis": "no ACKNOWLEDGED status change"})
        for t in open_t:
            if not t["assignee"]: nxt.append({"text": f"Assign task: {t['title']}", "basis": f"task {t['id']} unassigned"})
        for a in pend: nxt.append({"text": f"{a['action_type']} is {a['status']}" + (" - needs a different admin's approval" if a["status"] == "PENDING_APPROVAL" else ""), "basis": f"action {a['id']}"})
        if rec["phase"] in ("NOT_VERIFIED", "AWAITING_EVIDENCE"): nxt.append({"text": "Recovery not verified: " + ("; ".join(rec["blocking"]) or rec["phase"]), "basis": "recovery read model"})
        if rec["can_resolve"]: nxt.append({"text": "Recovery is verified - the incident can be resolved", "basis": "latest RECOVERY_EVIDENCE verified"})
        active.append({"incident_id": iid, "title": inc["title"], "status": inc["status"], "priority": inc["priority"], "affected_services": inc["affected_services"],
                       "primary_suspect": inc["primary_suspect"], "confidence": inc["confidence"], "response_deadline": _z(inc["response_deadline"]), "seconds_to_deadline": round(left),
                       "first_response_recorded": bool(first_resp), "response_overdue": overdue, "open_tasks": len(open_t), "unassigned_tasks": sum(1 for t in open_t if not t["assignee"]),
                       "actions_in_flight": [{"action_id": str(a["id"]), "action_type": a["action_type"], "status": a["status"]} for a in pend], "recovery_phase": rec["phase"],
                       "last_event": {"type": last["event_type"], "at": _z(last["occurred_at"])} if last else None, "next_steps": nxt})
    active.sort(key=lambda a: (not a["response_overdue"], order[a["priority"]], a["response_deadline"]))
    return {"generated_at": _z(now), "window_hours": window_hours, "source": "stored incidents, events, tasks and actions only",
            "summary": {"active": len(active), "overdue": sum(1 for a in active if a["response_overdue"]), "high": sum(1 for a in active if a["priority"] == "HIGH"),
                        "recovery_unverified": sum(1 for a in active if a["recovery_phase"] in ("NOT_VERIFIED", "AWAITING_EVIDENCE")), "recently_closed": len(recent)},
            "active": active, "recently_closed": recent}
