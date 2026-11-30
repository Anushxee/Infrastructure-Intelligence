"""Tasks, comments and read models. Same rules as incidents: durable event + audit + (for tasks) optimistic version, one transaction."""
from __future__ import annotations
import json
import uuid
from datetime import datetime, timezone
from functools import lru_cache

from ii_shared import contracts
from .service import NotFound, PlatformError, VersionConflict, append_event, audit, get_incident, PRODUCER


class TaskTransitionError(PlatformError):
    code = "INVALID_TASK_TRANSITION"


@lru_cache(maxsize=None)
def task_machine() -> dict:
    return json.loads((contracts.shared_dir() / "constants" / "task_state_machine.json").read_text(encoding="utf-8"))


def _now() -> datetime:
    return datetime.now(timezone.utc)


def create_task(conn, incident_id: str, *, title: str, assignee: str | None, actor: str) -> tuple[dict, list[dict]]:
    m = task_machine()
    status = m["initial_assigned"] if assignee else m["initial_unassigned"]
    tid = str(uuid.uuid4())
    with conn.transaction():
        get_incident(conn, incident_id)
        conn.execute("INSERT INTO tasks(id,incident_id,title,status,assignee) VALUES (%s,%s,%s,%s,%s)", (tid, incident_id, title, status, assignee))
        ev = append_event(conn, incident_id, event_type="TASK_CREATED", producer=PRODUCER, actor=actor, correlation_id=incident_id, occurred_at=_now(),
                          payload={"task_id": tid, "title": title, "status": status, "assignee": assignee, "created_by": actor})
        audit(conn, actor, "TASK_CREATED", "OK", incident_id=incident_id, target=f"task:{tid}", details={"assignee": assignee})
        return get_task(conn, tid), [ev]


def get_task(conn, task_id: str) -> dict:
    r = conn.execute("SELECT * FROM tasks WHERE id=%s", (task_id,)).fetchone()
    if r is None:
        raise NotFound(f"task {task_id} not found")
    return r


def list_tasks(conn, incident_id: str) -> list[dict]:
    get_incident(conn, incident_id)
    return conn.execute("SELECT * FROM tasks WHERE incident_id=%s ORDER BY created_at, id", (incident_id,)).fetchall()


_UNSET = object()


def update_task(conn, task_id: str, *, actor: str, expected_version: int | None = None, status=_UNSET, assignee=_UNSET, title=_UNSET) -> tuple[dict, list[dict]]:
    m = task_machine()
    try:
        with conn.transaction():
            t = conn.execute("SELECT * FROM tasks WHERE id=%s FOR UPDATE", (task_id,)).fetchone()
            if t is None:
                raise NotFound(f"task {task_id} not found")
            if expected_version is not None and expected_version != t["version"]:
                raise VersionConflict(f"stale task version: client has {expected_version}, server has {t['version']}", current_version=t["version"])
            new_assignee = t["assignee"] if assignee is _UNSET else assignee
            new_status = t["status"] if status is _UNSET else status
            new_title = t["title"] if title is _UNSET else title
            # assignment side effects
            if status is _UNSET and assignee is not _UNSET:
                if new_assignee and t["status"] == "OPEN":
                    new_status = "ASSIGNED"
                elif not new_assignee and t["status"] == "ASSIGNED":
                    new_status = "OPEN"
            if new_status != t["status"] and new_status not in m["transitions"].get(t["status"], []):
                raise TaskTransitionError(f"task {t['status']} -> {new_status} is not allowed (allowed: {', '.join(m['transitions'][t['status']]) or 'none (terminal)'})",
                                          from_status=t["status"], to_status=new_status)
            if new_status in m["requires_assignee"] and not new_assignee:
                raise TaskTransitionError(f"a task in {new_status} must have an assignee", from_status=t["status"], to_status=new_status)
            if new_status in m.get("requires_no_assignee", []) and new_assignee:
                raise TaskTransitionError(f"a task in {new_status} cannot have an assignee (use unassign)", from_status=t["status"], to_status=new_status)
            if t["status"] == "DONE" and (new_assignee != t["assignee"] or new_title != t["title"]):
                raise TaskTransitionError("a DONE task is immutable", from_status="DONE", to_status=new_status)
            changes = {k: {"from": a, "to": b} for k, a, b in (("status", t["status"], new_status), ("assignee", t["assignee"], new_assignee), ("title", t["title"], new_title)) if a != b}
            if not changes:
                return t, []                                                    # no-op: nothing to persist, version unchanged
            v = t["version"] + 1
            conn.execute("UPDATE tasks SET status=%s, assignee=%s, title=%s, version=%s, updated_at=now(), completed_at=CASE WHEN %s='DONE' THEN now() ELSE NULL END WHERE id=%s",
                         (new_status, new_assignee, new_title, v, new_status, task_id))
            ev = append_event(conn, str(t["incident_id"]), event_type="TASK_UPDATED", producer=PRODUCER, actor=actor, correlation_id=str(t["incident_id"]), occurred_at=_now(),
                              payload={"task_id": task_id, "status": new_status, "assignee": new_assignee, "version": v, "changes": changes, "updated_by": actor})
            audit(conn, actor, "TASK_UPDATED", "OK", incident_id=str(t["incident_id"]), target=f"task:{task_id}", details={"changes": changes})
            return get_task(conn, task_id), [ev]
    except TaskTransitionError as e:
        audit(conn, actor, "TASK_UPDATED", "REJECTED", target=f"task:{task_id}", details={"code": e.code, "message": e.message})
        raise
    except VersionConflict as e:
        audit(conn, actor, "TASK_UPDATED", "CONFLICT", target=f"task:{task_id}", details={"expected": expected_version, **e.extra})
        raise


def add_comment(conn, incident_id: str, *, body: str, author: str) -> tuple[dict, list[dict]]:
    cid = str(uuid.uuid4())
    with conn.transaction():
        get_incident(conn, incident_id)
        conn.execute("INSERT INTO comments(id,incident_id,author,body) VALUES (%s,%s,%s,%s)", (cid, incident_id, author, body))
        ev = append_event(conn, incident_id, event_type="COMMENT_ADDED", producer=PRODUCER, actor=author, correlation_id=incident_id, occurred_at=_now(),
                          payload={"comment_id": cid, "author": author, "body": body})
        audit(conn, author, "COMMENT_ADDED", "OK", incident_id=incident_id, target=f"comment:{cid}")
        return conn.execute("SELECT * FROM comments WHERE id=%s", (cid,)).fetchone(), [ev]


def list_comments(conn, incident_id: str) -> list[dict]:
    get_incident(conn, incident_id)
    return conn.execute("SELECT * FROM comments WHERE incident_id=%s ORDER BY created_at, id", (incident_id,)).fetchall()


# ---- read models filled by later stages (empty today; the API contract is stable now)
def list_evidence(conn, incident_id: str) -> list[dict]:
    get_incident(conn, incident_id)
    return conn.execute("SELECT * FROM evidence WHERE incident_id=%s ORDER BY created_at, id", (incident_id,)).fetchall()


def list_hypotheses(conn, incident_id: str) -> list[dict]:
    get_incident(conn, incident_id)
    return conn.execute("SELECT * FROM hypotheses WHERE incident_id=%s ORDER BY rank, id", (incident_id,)).fetchall()


def latest_impact(conn, incident_id: str) -> dict | None:
    """Most recent IMPACT_RESULT in the incident's durable timeline (None = impact analysis has not run; never a guess)."""
    get_incident(conn, incident_id)
    return conn.execute("SELECT event_id, sequence, occurred_at, payload FROM incident_events WHERE incident_id=%s AND event_type='IMPACT_RESULT' ORDER BY sequence DESC LIMIT 1", (incident_id,)).fetchone()


def list_anomalies(conn, incident_id: str) -> list[dict]:
    get_incident(conn, incident_id)
    return conn.execute("SELECT * FROM anomalies WHERE incident_id=%s ORDER BY observed_at, id", (incident_id,)).fetchall()


def list_audit(conn, incident_id: str, limit: int = 500) -> list[dict]:
    get_incident(conn, incident_id)
    return conn.execute("SELECT * FROM audit_log WHERE incident_id=%s ORDER BY created_at, id LIMIT %s", (incident_id, limit)).fetchall()
