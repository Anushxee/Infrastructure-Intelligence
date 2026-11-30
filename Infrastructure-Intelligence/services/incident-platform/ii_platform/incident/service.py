"""Incident service: the ONLY writer of incident state.

Rules enforced here (spec: Member 2 playbook "Non-negotiable rules"):
  * every status change goes through state.Machine
  * every mutation is durable (one transaction) and produces an incident_event with a gapless per-incident sequence
  * every mutation is audited; REJECTED attempts are audited too
  * nothing is broadcast from here - callers get the committed events back and may fan them out AFTER commit
All functions need an AUTOCOMMIT connection (so `conn.transaction()` is a real transaction).
"""
from __future__ import annotations
import uuid
from datetime import datetime, timezone
from typing import Any

from psycopg.types.json import Jsonb

from .state import InvalidTransition, load_machine

PLATFORM_NS = uuid.UUID("0b6f6d0a-4f3e-4c9c-8d52-6c1a2e7b9f44")
PRODUCER = "incident-platform"


class PlatformError(Exception):
    code = "PLATFORM_ERROR"

    def __init__(self, message: str, **extra):
        super().__init__(message); self.message, self.extra = message, extra


class NotFound(PlatformError):
    code = "NOT_FOUND"


class VersionConflict(PlatformError):
    code = "VERSION_CONFLICT"


def parse_ts(ts: str | datetime) -> datetime:
    if isinstance(ts, datetime):
        return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(timezone.utc)


def _need_autocommit(conn) -> None:
    if not conn.autocommit:
        raise RuntimeError("incident service requires an autocommit connection (use ii_platform.db.connect)")


def audit(conn, actor: str, action: str, result: str, *, incident_id=None, target: str | None = None, details: dict | None = None) -> None:
    conn.execute("INSERT INTO audit_log(incident_id, actor, action, target, result, details) VALUES (%s,%s,%s,%s,%s,%s)",
                 (incident_id, actor, action, target, result, Jsonb(details) if details is not None else None))


def touched(conn) -> set:
    """Incident ids whose event log this connection appended to since the last flush (realtime wake-ups; never data)."""
    t = getattr(conn, "_ii_touched", None)
    if t is None:
        t = set()
        try: conn._ii_touched = t
        except AttributeError: pass                                       # exotic connection class: no realtime, durability unaffected
    return t


def append_event(conn, incident_id: str, *, event_type: str, payload: dict, producer: str, correlation_id: str, occurred_at: str | datetime,
                 actor: str | None = None, event_id: str | None = None, schema_version: int = 1) -> dict:
    """Append to the durable event log. MUST run inside a transaction. The UPDATE takes the incident row lock, so concurrent
    appenders serialise and the per-incident sequence is gapless and monotonic."""
    row = conn.execute("UPDATE incidents SET last_sequence = last_sequence + 1 WHERE id = %s RETURNING last_sequence", (incident_id,)).fetchone()
    if row is None:
        raise NotFound(f"incident {incident_id} not found")
    eid = event_id or str(uuid.uuid4())
    touched(conn).add(str(incident_id))                                   # remembered so the API can publish a wake-up AFTER the commit (Stage 11)
    conn.execute("INSERT INTO incident_events(incident_id,event_id,event_type,sequence,occurred_at,payload,producer,actor,schema_version,correlation_id) "
                 "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                 (incident_id, eid, event_type, row["last_sequence"], parse_ts(occurred_at), Jsonb(payload), producer, actor, schema_version, correlation_id))
    return {"incident_id": incident_id, "event_id": eid, "event_type": event_type, "sequence": row["last_sequence"], "payload": payload,
            "producer": producer, "actor": actor, "occurred_at": parse_ts(occurred_at), "schema_version": schema_version, "correlation_id": correlation_id}


def get_incident(conn, incident_id: str) -> dict:
    r = conn.execute("SELECT * FROM incidents WHERE id = %s", (incident_id,)).fetchone()
    if r is None:
        raise NotFound(f"incident {incident_id} not found")
    return r


def list_incidents(conn, *, status: str | None = None, priority: str | None = None, limit: int = 100) -> list[dict]:
    q, a = "SELECT * FROM incidents WHERE true", []
    if status: q += " AND status = %s"; a.append(status)
    if priority: q += " AND priority = %s"; a.append(priority)
    return conn.execute(q + " ORDER BY created_at DESC, id LIMIT %s", (*a, limit)).fetchall()


def get_timeline(conn, incident_id: str, *, after_sequence: int = 0, limit: int = 1000) -> list[dict]:
    get_incident(conn, incident_id)
    return conn.execute("SELECT incident_id,event_id,event_type,sequence,occurred_at,payload,producer,actor,schema_version,correlation_id FROM incident_events "
                        "WHERE incident_id = %s AND sequence > %s ORDER BY sequence LIMIT %s", (incident_id, after_sequence, limit)).fetchall()


def create_incident(conn, *, title: str, priority: str, priority_source: str, priority_rationale: list[str], detected_at: str | datetime,
                    affected_services: list[str], actor: str, correlation_key: str | None = None, correlation_id: str | None = None,
                    incident_id: str | None = None, source_event_id: str | None = None, created_event_id: str | None = None) -> tuple[dict, list[dict]]:
    """Insert an incident in DETECTED + its INCIDENT_CREATED event. Returns (incident row, committed events). Own transaction unless
    called inside one (then it joins it)."""
    from .priority import response_deadline, response_target_minutes
    _need_autocommit(conn)
    iid, det = incident_id or str(uuid.uuid4()), parse_ts(detected_at)
    target = response_target_minutes(priority)
    with conn.transaction():
        conn.execute("INSERT INTO incidents(id,title,status,priority,detected_at,response_target_minutes,response_deadline,priority_source,priority_rationale,"
                     "affected_services,correlation_key) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                     (iid, title, load_machine().initial, priority, det, target, response_deadline(det, priority), priority_source,
                      Jsonb(priority_rationale), sorted(set(affected_services)), correlation_key))
        inc = get_incident(conn, iid)
        ev = append_event(conn, iid, event_type="INCIDENT_CREATED", producer=PRODUCER, actor=actor, correlation_id=correlation_id or iid,
                          occurred_at=det, event_id=created_event_id,
                          payload={"title": title, "status": inc["status"], "priority": priority, "priority_source": priority_source,
                                   "response_target_minutes": target, "response_deadline": inc["response_deadline"].isoformat().replace("+00:00", "Z"),
                                   "detected_at": det.isoformat().replace("+00:00", "Z"), "affected_services": sorted(set(affected_services)),
                                   "source_event_id": source_event_id or created_event_id or iid})
        audit(conn, actor, "INCIDENT_CREATED", "OK", incident_id=iid, target=f"incident:{iid}", details={"priority": priority, "priority_source": priority_source})
        inc = get_incident(conn, iid)                      # re-read AFTER the event append so last_sequence is current, not stale
    return inc, [ev]


# ---------------------------------------------------------------------------------------------------------------- guards (evidence from the DB)
def satisfied_guards(conn, incident_id: str) -> set[str]:
    """Which evidence-gated transitions are currently allowed, derived ONLY from durable RECOVERY_EVIDENCE events."""
    def last_status_seq(to_status):
        r = conn.execute("SELECT max(sequence) s FROM incident_events WHERE incident_id=%s AND event_type='INCIDENT_STATUS_CHANGED' AND payload->>'to_status'=%s",
                         (incident_id, to_status)).fetchone()
        return r["s"]

    def evidence_after(seq):
        return conn.execute("SELECT payload FROM incident_events WHERE incident_id=%s AND event_type='RECOVERY_EVIDENCE' AND sequence > %s ORDER BY sequence DESC",
                            (incident_id, seq)).fetchall()

    out: set[str] = set()
    s = last_status_seq("RECOVERY_VERIFY")
    if s is not None:
        ev = evidence_after(s)
        # the LATEST evidence after entering RECOVERY_VERIFY decides: verified, and every individual check passed
        if ev and ev[0]["payload"].get("verified") is True and all(c.get("passed") is True for c in ev[0]["payload"].get("checks", [])):
            out.add("recovery_verified")
    s = last_status_seq("RESOLVED")
    if s is not None:
        # a verified regression = evidence AFTER resolution that recovery does NOT hold (verified false and a failed check)
        if any(e["payload"].get("verified") is False and any(c.get("passed") is False for c in e["payload"].get("checks", [])) for e in evidence_after(s)):
            out.add("verified_regression")
    return out


def transition_status(conn, incident_id: str, to_status: str, *, actor: str, reason: str | None = None, expected_version: int | None = None) -> tuple[dict, list[dict]]:
    """The single entry point for status changes. Returns (updated incident, committed events)."""
    _need_autocommit(conn)
    machine = load_machine()
    reason = (reason.strip() or None) if isinstance(reason, str) else None
    try:
        with conn.transaction():
            row = conn.execute("SELECT * FROM incidents WHERE id = %s FOR UPDATE", (incident_id,)).fetchone()
            if row is None:
                raise NotFound(f"incident {incident_id} not found")
            if expected_version is not None and expected_version != row["version"]:
                raise VersionConflict(f"stale version: client has {expected_version}, server has {row['version']}", current_version=row["version"])
            machine.check(row["status"], to_status, satisfied_guards(conn, incident_id), reason)
            new_version = row["version"] + 1
            # resolved_at = "currently resolved" (NULL once reopened); last_resolved_at/reopen_count keep the history that resolved_at cannot
            conn.execute("UPDATE incidents SET status=%s, version=%s, updated_at=now(), resolved_at=CASE WHEN %s='RESOLVED' THEN now() ELSE NULL END, "
                         "last_resolved_at=CASE WHEN %s='RESOLVED' THEN now() ELSE last_resolved_at END, reopen_count=reopen_count + CASE WHEN %s='REOPENED' THEN 1 ELSE 0 END WHERE id=%s",
                         (to_status, new_version, to_status, to_status, to_status, incident_id))
            ev = append_event(conn, incident_id, event_type="INCIDENT_STATUS_CHANGED", producer=PRODUCER, actor=actor, correlation_id=incident_id, occurred_at=datetime.now(timezone.utc),
                              payload={"from_status": row["status"], "to_status": to_status, "actor": actor, "reason": reason, "version": new_version})
            audit(conn, actor, "STATUS_CHANGE", "OK", incident_id=incident_id, target=f"incident:{incident_id}", details={"from": row["status"], "to": to_status, "version": new_version, "reason": reason,
                                                                                                                       "direction": "backward" if machine.is_backward(row["status"], to_status) else ("reopen" if to_status == "REOPENED" else "forward")})
            return get_incident(conn, incident_id), [ev]
    except InvalidTransition as e:
        audit(conn, actor, "STATUS_CHANGE", "REJECTED", incident_id=incident_id, target=f"incident:{incident_id}", details={"code": e.code, "from": e.from_status, "to": e.to_status, "reason": reason})
        raise
    except VersionConflict as e:
        audit(conn, actor, "STATUS_CHANGE", "CONFLICT", incident_id=incident_id, target=f"incident:{incident_id}", details={"expected": expected_version, **e.extra})
        raise
