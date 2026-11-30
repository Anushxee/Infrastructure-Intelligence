"""Replay (Stage 16): the incident story RECONSTRUCTED from durable incident_events only - nothing is scripted, inferred or filled in.
`fold` is pure: events in -> frames out, each frame carrying the state AFTER that event. `build_replay` additionally cross-checks the reconstructed final state
against the live rows (status, tasks, comments); a mismatch is reported, never hidden."""
from __future__ import annotations
from .service import get_incident

CATEGORY = {"INCIDENT_CREATED": "status", "INCIDENT_STATUS_CHANGED": "status", "ANOMALY_DETECTED": "intelligence", "CORRELATION_RESULT": "intelligence", "RCA_RESULT": "intelligence",
            "IMPACT_RESULT": "intelligence", "EVIDENCE_ADDED": "evidence", "TASK_CREATED": "task", "TASK_UPDATED": "task", "COMMENT_ADDED": "comment", "RECOVERY_EVIDENCE": "recovery",
            "ACTION_REQUESTED": "action", "ACTION_APPROVED": "action", "ACTION_REJECTED": "action", "ACTION_EXPIRED": "action", "ACTION_EXECUTED": "action"}


def _z(ts) -> str:
    return ts if isinstance(ts, str) else ts.strftime("%Y-%m-%dT%H:%M:%SZ")


def headline(et: str, p: dict) -> str:
    g = p.get
    if et == "INCIDENT_CREATED": return f"Incident created: {g('title')} [{g('priority')}] (priority source: {g('priority_source')})"
    if et == "INCIDENT_STATUS_CHANGED": return f"Status {g('from_status')} -> {g('to_status')} by {g('actor')}" + (f" - {g('reason')}" if g("reason") else "")
    if et == "ANOMALY_DETECTED": return f"Anomaly on {g('service_id')}:{g('metric')} ({g('severity')}): observed {g('observed_value')}"
    if et == "CORRELATION_RESULT": return f"Correlated {g('alert_count_raw')} alerts into {g('alert_count_grouped')} group(s); affected {', '.join(g('affected_services') or []) or '-'}"
    if et == "RCA_RESULT": return f"RCA: primary suspect {g('primary_suspect') or 'none (insufficient evidence)'} - {g('confidence_state')}"
    if et == "IMPACT_RESULT": return f"Impact analysis: priority {g('priority')}, blast radius {g('blast_radius')}"
    if et == "EVIDENCE_ADDED": return "Evidence added"
    if et == "TASK_CREATED": return f"Task created: {g('title')}" + (f" (assignee {g('assignee')})" if g("assignee") else "")
    if et == "TASK_UPDATED": return f"Task updated by {g('updated_by')}: {', '.join(sorted((g('changes') or {}).keys())) or 'no field changes'} -> {g('status')}"
    if et == "COMMENT_ADDED": return f"Comment by {g('author')}"
    if et == "RECOVERY_EVIDENCE":
        bad = [c["check"] for c in g("checks", []) if not c["passed"]]
        return "Recovery evidence: VERIFIED" if g("verified") else "Recovery evidence: NOT verified" + (f" (failed: {', '.join(bad)})" if bad else "")
    if et.startswith("ACTION_"): return f"{et.replace('_', ' ').title()}: {g('action_type')}" + (f" by {g('approved_by') or g('executed_by') or g('requested_by') or g('rejected_by')}" if (g("approved_by") or g("executed_by") or g("requested_by") or g("rejected_by")) else "")
    return et


def fold(events: list[dict]) -> list[dict]:
    st = {"status": None, "priority_at_creation": None, "latest_impact_priority": None, "primary_suspect": None, "rca_confidence": None, "evidence_events": 0,
          "tasks": {}, "comments": 0, "actions": {}, "recovery_verified": None, "anomalies": 0}
    frames = []
    for e in sorted(events, key=lambda x: x["sequence"]):
        et, p = e["event_type"], e["payload"]
        if et == "INCIDENT_CREATED": st["status"], st["priority_at_creation"] = p.get("status"), p.get("priority")
        elif et == "INCIDENT_STATUS_CHANGED": st["status"] = p["to_status"]
        elif et == "ANOMALY_DETECTED": st["anomalies"] += 1
        elif et == "RCA_RESULT": st["primary_suspect"], st["rca_confidence"] = p.get("primary_suspect"), p.get("confidence_state")
        elif et == "IMPACT_RESULT": st["latest_impact_priority"] = p.get("priority")
        elif et == "EVIDENCE_ADDED": st["evidence_events"] += 1
        elif et in ("TASK_CREATED", "TASK_UPDATED"): st["tasks"][p["task_id"]] = p.get("status")
        elif et == "COMMENT_ADDED": st["comments"] += 1
        elif et == "RECOVERY_EVIDENCE": st["recovery_verified"] = bool(p.get("verified"))
        elif et.startswith("ACTION_"): st["actions"][p["action_id"]] = et.removeprefix("ACTION_").lower()
        tasks = list(st["tasks"].values())
        frames.append({"index": len(frames), "sequence": e["sequence"], "event_id": str(e["event_id"]), "event_type": et, "category": CATEGORY.get(et, "other"),
                       "occurred_at": _z(e["occurred_at"]), "producer": e["producer"], "actor": e.get("actor") or p.get("actor") or p.get("author") or p.get("updated_by") or p.get("created_by"),
                       "headline": headline(et, p), "payload": p,
                       "state": {"status": st["status"], "priority_at_creation": st["priority_at_creation"], "latest_impact_priority": st["latest_impact_priority"], "primary_suspect": st["primary_suspect"],
                                 "rca_confidence": st["rca_confidence"], "anomalies": st["anomalies"], "evidence_events": st["evidence_events"], "tasks_total": len(tasks),
                                 "tasks_done": sum(1 for t in tasks if t == "DONE"), "comments": st["comments"], "actions": dict(st["actions"]), "recovery_verified": st["recovery_verified"]}})
    return frames


def is_gapless(seqs: list[int]) -> bool:
    return seqs == list(range(seqs[0], seqs[0] + len(seqs))) if seqs else True


def build_replay(conn, incident_id: str, *, limit: int = 5000) -> dict:
    inc = get_incident(conn, incident_id)
    rows = conn.execute("SELECT event_id, sequence, event_type, occurred_at, producer, actor, payload FROM incident_events WHERE incident_id=%s ORDER BY sequence LIMIT %s", (incident_id, limit + 1)).fetchall()
    truncated = len(rows) > limit
    frames = fold(rows[:limit])
    final = frames[-1]["state"] if frames else None
    checks = []
    if final and not truncated:
        task_rows = conn.execute("SELECT status FROM tasks WHERE incident_id=%s", (incident_id,)).fetchall()
        n_comments = conn.execute("SELECT count(*) c FROM comments WHERE incident_id=%s", (incident_id,)).fetchone()["c"]
        checks = [{"check": "status", "ok": final["status"] == inc["status"], "replayed": final["status"], "live": inc["status"]},
                  {"check": "tasks_total", "ok": final["tasks_total"] == len(task_rows), "replayed": final["tasks_total"], "live": len(task_rows)},
                  {"check": "tasks_done", "ok": final["tasks_done"] == sum(1 for t in task_rows if t["status"] == "DONE"), "replayed": final["tasks_done"], "live": sum(1 for t in task_rows if t["status"] == "DONE")},
                  {"check": "comments", "ok": final["comments"] == n_comments, "replayed": final["comments"], "live": n_comments},
                  {"check": "sequence", "ok": frames[-1]["sequence"] == inc["last_sequence"], "replayed": frames[-1]["sequence"], "live": inc["last_sequence"]}]
    seqs = [f["sequence"] for f in frames]
    return {"incident_id": incident_id, "source": "incident_events (durable); nothing scripted", "frame_count": len(frames), "truncated": truncated,
            "first_at": frames[0]["occurred_at"] if frames else None, "last_at": frames[-1]["occurred_at"] if frames else None,
            "gapless": is_gapless(seqs), "consistent_with_live": bool(checks) and all(c["ok"] for c in checks), "consistency": checks, "frames": frames}
