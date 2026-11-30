"""Recovery read model (Stage 15): derived ONLY from durable RECOVERY_EVIDENCE events and the state machine - never from a command's exit status."""
from __future__ import annotations
from .service import get_incident, satisfied_guards


def recovery_state(conn, incident_id: str) -> dict:
    inc = get_incident(conn, incident_id)
    rows = conn.execute("SELECT event_id, sequence, occurred_at, payload FROM incident_events WHERE incident_id=%s AND event_type='RECOVERY_EVIDENCE' ORDER BY sequence", (incident_id,)).fetchall()
    if inc["status"] == "RECOVERY_VERIFY":                      # only evidence recorded AFTER entering RECOVERY_VERIFY counts (same rule as the guard)
        entered = conn.execute("SELECT max(sequence) s FROM incident_events WHERE incident_id=%s AND event_type='INCIDENT_STATUS_CHANGED' AND payload->>'to_status'='RECOVERY_VERIFY'", (incident_id,)).fetchone()["s"]
        rows = [r for r in rows if r["sequence"] > (entered or 0)]
    ev = rows[-1] if rows else None
    guards = satisfied_guards(conn, incident_id)
    status = inc["status"]
    failed = [c for c in (ev["payload"]["checks"] if ev else []) if not c["passed"]]
    if status == "RESOLVED":
        phase = "REGRESSED" if "verified_regression" in guards else "RESOLVED"
    elif status == "RECOVERY_VERIFY":
        phase = "VERIFIED" if "recovery_verified" in guards else ("NOT_VERIFIED" if ev else "AWAITING_EVIDENCE")
    else:
        phase = "NOT_IN_RECOVERY"
    return {"incident_id": incident_id, "status": status, "phase": phase, "evidence_count": len(rows),
            "can_resolve": status == "RECOVERY_VERIFY" and "recovery_verified" in guards,
            "reopen_allowed": status == "RESOLVED" and "verified_regression" in guards,
            "latest": None if ev is None else {"event_id": str(ev["event_id"]), "sequence": ev["sequence"], "occurred_at": ev["occurred_at"].strftime("%Y-%m-%dT%H:%M:%SZ"),
                                                "scenario_run_id": ev["payload"]["scenario_run_id"], "verified": ev["payload"]["verified"], "checks": ev["payload"]["checks"]},
            "failed_checks": failed,
            "blocking": ([] if phase in ("VERIFIED", "RESOLVED") else
                         ["no RECOVERY_EVIDENCE has been recorded since the incident entered RECOVERY_VERIFY"] if phase == "AWAITING_EVIDENCE" else
                         [f"{c['check']}: {c['detail']}" for c in failed] if failed else []),
            "rule": "RESOLVED requires RECOVERY_EVIDENCE recorded AFTER entering RECOVERY_VERIFY with verified=true and every check passed; a mitigation command's exit code is never evidence."}
