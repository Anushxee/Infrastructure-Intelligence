"""Action lifecycle: PENDING_APPROVAL -> APPROVED -> EXECUTING -> SUCCEEDED|FAILED, plus REJECTED / EXPIRED.

Rules (all enforced here AND by migration 0003 triggers):
  * only allowlisted, validated, bounded actions can be requested (catalog.validate); the browser never sends a command
  * low risk (read-only) = auto-approved by policy; medium/high = an ADMIN other than the requester must approve (no self-approval)
  * every request is time limited: it expires if not approved+executed before expires_at; an expired action can never run
  * every transition = durable incident event + audit row in ONE transaction; refusals are audited too
  * execution is claimed (EXECUTING, committed) BEFORE anything runs, so two concurrent executes cannot both run; a crash mid-run
    leaves EXECUTING which the sweep turns into FAILED with 'outcome unknown' - never a silent success
  * executing an action NEVER changes the incident status: recovery is a separate, evidence-gated step
"""
from __future__ import annotations
import uuid
from datetime import datetime, timedelta, timezone

from psycopg.types.json import Jsonb

from ..incident.service import NotFound, PRODUCER, append_event, audit, get_incident
from . import catalog
from .catalog import ActionError, InvalidActionParameters
from .executor import ExecResult, Executor

OPEN = ("PENDING_APPROVAL", "APPROVED", "EXECUTING")
INACTIVE_INCIDENT = ("RESOLVED", "FALSE_POSITIVE")
SYSTEM = "system:action-sweeper"
LOW_POLICY_ACTOR = "policy:low-risk-auto"
EXEC_GRACE_SECONDS = 30


class InvalidActionState(ActionError):
    code, http_status = "INVALID_ACTION_STATE", 409


class ActionExpired(ActionError):
    code, http_status = "ACTION_EXPIRED", 409


class IncidentNotActive(ActionError):
    code, http_status = "INCIDENT_NOT_ACTIVE", 409


class ActionLimitReached(ActionError):
    code, http_status = "ACTION_LIMIT_REACHED", 409


class DuplicateAction(ActionError):
    code, http_status = "DUPLICATE_ACTION", 409


class SelfApprovalForbidden(ActionError):
    code, http_status = "SELF_APPROVAL_FORBIDDEN", 403


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _z(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def get_action(conn, action_id: str) -> dict:
    r = conn.execute("SELECT * FROM actions WHERE id=%s", (action_id,)).fetchone()
    if r is None:
        raise NotFound(f"action {action_id} not found")
    return r


def list_actions(conn, incident_id: str) -> list[dict]:
    get_incident(conn, incident_id)
    return conn.execute("SELECT * FROM actions WHERE incident_id=%s ORDER BY requested_at, id", (incident_id,)).fetchall()


def _refuse(conn, actor: str, what: str, e: ActionError, *, incident_id=None, target=None):
    audit(conn, actor, what, "REJECTED", incident_id=incident_id, target=target, details={"code": e.code, "message": e.message})


# ------------------------------------------------------------------------------------------------------------------ sweep
def expire_due(conn, now: datetime | None = None, *, incident_id: str | None = None, action_id: str | None = None) -> list[dict]:
    """Time limits. Moves unapproved/unexecuted actions past expires_at to EXPIRED and abandoned EXECUTING rows to FAILED. Idempotent,
    each action in its own transaction. Returns the committed events (for realtime)."""
    now, events = now or _now(), []
    q, args = "SELECT id FROM actions WHERE ((status IN ('PENDING_APPROVAL','APPROVED') AND expires_at <= %s) OR (status='EXECUTING' AND execution_started_at <= %s))", \
              [now, now - timedelta(seconds=catalog.catalog()["limits"]["max_execution_seconds"] + EXEC_GRACE_SECONDS)]
    if incident_id: q += " AND incident_id=%s"; args.append(incident_id)
    if action_id: q += " AND id=%s"; args.append(action_id)
    for row in conn.execute(q, args).fetchall():
        with conn.transaction():
            a = conn.execute("SELECT * FROM actions WHERE id=%s FOR UPDATE SKIP LOCKED", (row["id"],)).fetchone()
            if a is None:
                continue
            iid = str(a["incident_id"])
            if a["status"] in ("PENDING_APPROVAL", "APPROVED") and a["expires_at"] <= now:
                conn.execute("UPDATE actions SET status='EXPIRED', updated_at=now() WHERE id=%s", (a["id"],))
                events.append(append_event(conn, iid, event_type="ACTION_EXPIRED", producer=PRODUCER, actor=SYSTEM, correlation_id=iid, occurred_at=now,
                                           payload={"action_id": str(a["id"]), "action_type": a["action_type"], "expired_from_status": a["status"], "expires_at": _z(a["expires_at"])}))
                audit(conn, SYSTEM, "ACTION_EXPIRED", "OK", incident_id=iid, target=f"action:{a['id']}", details={"from": a["status"]})
            elif a["status"] == "EXECUTING" and a["execution_started_at"] <= now - timedelta(seconds=catalog.catalog()["limits"]["max_execution_seconds"] + EXEC_GRACE_SECONDS):
                res = {"ok": False, "mode": "unknown", "effects_applied": False, "duration_ms": 0, "error": "execution was interrupted; the outcome is UNKNOWN - verify the real state",
                       "summary": "no result was recorded (process died or was cut off). Effects are unknown, not 'none'."}
                conn.execute("UPDATE actions SET status='FAILED', result=%s, executed_at=%s, updated_at=now() WHERE id=%s", (Jsonb(res), now, a["id"]))
                events.append(append_event(conn, iid, event_type="ACTION_EXECUTED", producer=PRODUCER, actor=SYSTEM, correlation_id=iid, occurred_at=now,
                                           payload={"action_id": str(a["id"]), "action_type": a["action_type"], "parameters": a["parameters"], "status": "FAILED", "mode": "live",
                                                    "effects_applied": False, "executed_by": a["executed_by"], "duration_ms": 0, "summary": res["summary"], "error": res["error"]}))
                audit(conn, SYSTEM, "ACTION_EXECUTION_ABANDONED", "FAILED", incident_id=iid, target=f"action:{a['id']}")
    return events


# ------------------------------------------------------------------------------------------------------------------ request
def request_action(conn, incident_id: str, *, action_type: str, parameters: dict, reason: str, actor: str, now: datetime | None = None) -> tuple[dict, list[dict]]:
    now = now or _now()
    expire_due(conn, now, incident_id=incident_id)
    try:
        reason = (reason or "").strip()
        if not reason:
            raise InvalidActionParameters("a reason is required: say why this action is needed")
        clean, s = catalog.validate(action_type, parameters)
        limits = catalog.catalog()["limits"]
        with conn.transaction():
            if conn.execute("SELECT 1 FROM incidents WHERE id=%s FOR UPDATE", (incident_id,)).fetchone() is None:
                raise NotFound(f"incident {incident_id} not found")
            inc = get_incident(conn, incident_id)
            if inc["status"] in INACTIVE_INCIDENT:
                raise IncidentNotActive(f"incident is {inc['status']}; actions cannot be requested (reopen it first if it regressed)", status=inc["status"])
            rows = conn.execute("SELECT id, action_type, parameters, status FROM actions WHERE incident_id=%s", (incident_id,)).fetchall()
            dup = next((r for r in rows if r["status"] in OPEN and r["action_type"] == action_type and r["parameters"] == clean), None)
            if dup:
                raise DuplicateAction("an identical action is already open for this incident", existing_action_id=str(dup["id"]), existing_status=dup["status"])
            if sum(r["status"] in OPEN for r in rows) >= limits["max_open_actions_per_incident"]:
                raise ActionLimitReached(f"at most {limits['max_open_actions_per_incident']} actions may be open per incident")
            if len(rows) >= limits["max_actions_per_incident"]:
                raise ActionLimitReached(f"at most {limits['max_actions_per_incident']} actions may be requested per incident")
            aid, low = str(uuid.uuid4()), s["risk_level"] == "low"
            expires = now + timedelta(seconds=s["approval_ttl_seconds"])
            policy = "low-risk-auto" if low else "two-person-admin"
            conn.execute("INSERT INTO actions(id,incident_id,action_type,parameters,risk_level,status,requested_by,approved_by,requested_at,approved_at,expires_at,reason,approval_policy) "
                         "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                         (aid, incident_id, action_type, Jsonb(clean), s["risk_level"], "APPROVED" if low else "PENDING_APPROVAL", actor, LOW_POLICY_ACTOR if low else None,
                          now, now if low else None, expires, reason, policy))
            events = [append_event(conn, incident_id, event_type="ACTION_REQUESTED", producer=PRODUCER, actor=actor, correlation_id=incident_id, occurred_at=now,
                                   payload={"action_id": aid, "action_type": action_type, "parameters": clean, "risk_level": s["risk_level"], "status": "APPROVED" if low else "PENDING_APPROVAL",
                                            "requested_by": actor, "reason": reason, "expires_at": _z(expires), "approval_policy": policy})]
            audit(conn, actor, "ACTION_REQUESTED", "OK", incident_id=incident_id, target=f"action:{aid}", details={"action_type": action_type, "parameters": clean, "risk_level": s["risk_level"]})
            if low:
                events.append(append_event(conn, incident_id, event_type="ACTION_APPROVED", producer=PRODUCER, actor=LOW_POLICY_ACTOR, correlation_id=incident_id, occurred_at=now,
                                           payload={"action_id": aid, "action_type": action_type, "risk_level": "low", "approved_by": LOW_POLICY_ACTOR, "requested_by": actor,
                                                    "approval_policy": policy, "expires_at": _z(expires)}))
                audit(conn, LOW_POLICY_ACTOR, "ACTION_APPROVED", "OK", incident_id=incident_id, target=f"action:{aid}", details={"policy": policy})
            return get_action(conn, aid), events
    except ActionError as e:
        _refuse(conn, actor, "ACTION_REQUESTED", e, incident_id=incident_id, target=f"type:{action_type}")
        raise


# ------------------------------------------------------------------------------------------------------------------ approve / reject
def _decidable(a: dict, now: datetime) -> None:
    if a["status"] == "EXPIRED" or (a["status"] in ("PENDING_APPROVAL", "APPROVED") and a["expires_at"] <= now):
        raise ActionExpired("this action expired before it was decided/executed; request it again if it is still needed", expires_at=_z(a["expires_at"]))
    if a["status"] != "PENDING_APPROVAL":
        raise InvalidActionState(f"action is {a['status']}; only a PENDING_APPROVAL action can be approved or rejected", status=a["status"])


def approve_action(conn, action_id: str, *, approver: str, now: datetime | None = None) -> tuple[dict, list[dict]]:
    now = now or _now()
    expired = expire_due(conn, now, action_id=action_id)
    try:
        with conn.transaction():
            a = conn.execute("SELECT * FROM actions WHERE id=%s FOR UPDATE", (action_id,)).fetchone()
            if a is None:
                raise NotFound(f"action {action_id} not found")
            _decidable(a, now)
            if approver == a["requested_by"]:
                raise SelfApprovalForbidden("the requester cannot approve their own action; another admin must")
            iid = str(a["incident_id"])
            conn.execute("UPDATE actions SET status='APPROVED', approved_by=%s, approved_at=%s, updated_at=now() WHERE id=%s", (approver, now, action_id))
            ev = append_event(conn, iid, event_type="ACTION_APPROVED", producer=PRODUCER, actor=approver, correlation_id=iid, occurred_at=now,
                              payload={"action_id": action_id, "action_type": a["action_type"], "risk_level": a["risk_level"], "approved_by": approver, "requested_by": a["requested_by"],
                                       "approval_policy": a["approval_policy"], "expires_at": _z(a["expires_at"])})
            audit(conn, approver, "ACTION_APPROVED", "OK", incident_id=iid, target=f"action:{action_id}", details={"action_type": a["action_type"], "risk_level": a["risk_level"]})
            return get_action(conn, action_id), expired + [ev]
    except ActionError as e:
        _refuse(conn, approver, "ACTION_APPROVED", e, target=f"action:{action_id}")
        raise


def reject_action(conn, action_id: str, *, rejector: str, reason: str, now: datetime | None = None) -> tuple[dict, list[dict]]:
    now = now or _now()
    expired = expire_due(conn, now, action_id=action_id)
    try:
        reason = (reason or "").strip()
        if not reason:
            raise InvalidActionParameters("a reason is required to reject an action")
        with conn.transaction():
            a = conn.execute("SELECT * FROM actions WHERE id=%s FOR UPDATE", (action_id,)).fetchone()
            if a is None:
                raise NotFound(f"action {action_id} not found")
            _decidable(a, now)
            iid = str(a["incident_id"])
            conn.execute("UPDATE actions SET status='REJECTED', rejected_by=%s, rejection_reason=%s, updated_at=now() WHERE id=%s", (rejector, reason, action_id))
            ev = append_event(conn, iid, event_type="ACTION_REJECTED", producer=PRODUCER, actor=rejector, correlation_id=iid, occurred_at=now,
                              payload={"action_id": action_id, "action_type": a["action_type"], "rejected_by": rejector, "reason": reason})
            audit(conn, rejector, "ACTION_REJECTED", "OK", incident_id=iid, target=f"action:{action_id}", details={"reason": reason})
            return get_action(conn, action_id), expired + [ev]
    except ActionError as e:
        _refuse(conn, rejector, "ACTION_REJECTED", e, target=f"action:{action_id}")
        raise


# ------------------------------------------------------------------------------------------------------------------ execute
def execute_action(conn, action_id: str, *, actor: str, executor: Executor, now: datetime | None = None) -> tuple[dict, list[dict]]:
    """Claim (committed) -> run (outside any DB transaction) -> record. Exactly one concurrent caller can claim."""
    now = now or _now()
    events = expire_due(conn, now, action_id=action_id)
    try:
        with conn.transaction():
            a = conn.execute("SELECT * FROM actions WHERE id=%s FOR UPDATE", (action_id,)).fetchone()
            if a is None:
                raise NotFound(f"action {action_id} not found")
            if a["status"] == "EXPIRED" or (a["status"] == "APPROVED" and a["expires_at"] <= now):
                raise ActionExpired("this action expired before it was executed; request it again", expires_at=_z(a["expires_at"]))
            if a["status"] != "APPROVED":
                raise InvalidActionState(f"action is {a['status']}; only an APPROVED action can be executed" + (" (it needs another admin's approval first)" if a["status"] == "PENDING_APPROVAL" else ""),
                                         status=a["status"])
            iid = str(a["incident_id"])
            inc = get_incident(conn, iid)
            if inc["status"] in INACTIVE_INCIDENT:
                raise IncidentNotActive(f"incident is {inc['status']}; the action will not run", status=inc["status"])
            params, spec = catalog.validate(a["action_type"], a["parameters"])      # re-validated against the CURRENT allowlist at execution time
            conn.execute("UPDATE actions SET status='EXECUTING', executed_by=%s, execution_started_at=%s, updated_at=now() WHERE id=%s", (actor, now, action_id))
            audit(conn, actor, "ACTION_EXECUTION_STARTED", "OK", incident_id=iid, target=f"action:{action_id}", details={"action_type": a["action_type"], "parameters": params, "mode": executor.mode})
    except ActionError as e:
        _refuse(conn, actor, "ACTION_EXECUTED", e, target=f"action:{action_id}")
        raise
    try:
        res = executor.run(a["action_type"], params, spec["execution_timeout_seconds"])
    except Exception as e:                                                   # noqa: BLE001 - the claim must always be settled
        res = ExecResult(False, executor.mode, False, "the executor raised an unexpected error", f"{type(e).__name__}: {e}"[:900], 0)
    done = max(now, _now())
    status = "SUCCEEDED" if res.ok else "FAILED"
    with conn.transaction():
        conn.execute("UPDATE actions SET status=%s, result=%s, executed_at=%s, updated_at=now() WHERE id=%s",
                     (status, Jsonb({"ok": res.ok, "mode": res.mode, "effects_applied": res.effects_applied, "summary": res.summary, "error": res.error, "duration_ms": res.duration_ms}), done, action_id))
        events.append(append_event(conn, iid, event_type="ACTION_EXECUTED", producer=PRODUCER, actor=actor, correlation_id=iid, occurred_at=done,
                                   payload={"action_id": action_id, "action_type": a["action_type"], "parameters": params, "status": status, "mode": res.mode, "effects_applied": res.effects_applied,
                                            "executed_by": actor, "duration_ms": res.duration_ms, "summary": res.summary, "error": res.error}))
        audit(conn, actor, "ACTION_EXECUTED", "OK" if res.ok else "FAILED", incident_id=iid, target=f"action:{action_id}",
              details={"action_type": a["action_type"], "mode": res.mode, "effects_applied": res.effects_applied, "error": res.error})
        return get_action(conn, action_id), events
