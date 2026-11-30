"""REST routes. Authorization is checked server-side on EVERY endpoint; the actor always comes from the token."""
from __future__ import annotations
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Body, Depends, Header, Query, Request

from ..actions import catalog as actions_catalog, runbooks as runbooks_mod, service as actions_svc
from ..incident import collab, service
from ..incident.state import load_machine
from ..incident.collab import _UNSET
from ..ingestion import ingest_event
from . import idempotency, schemas as S
from .auth import Principal, authenticate, authorize
from .errors import ApiError
from ..security import guard as security_guard, ratelimit

from ..incident.recovery import recovery_state  # noqa: E402
from ..incident.replay import build_replay  # noqa: E402
from ..incident.postmortem import build_handoff, build_postmortem, to_markdown  # noqa: E402
from ..investigator import QUESTIONS, investigate as ai_investigate  # noqa: E402
from ..memory import similar as similar_incidents  # noqa: E402
router = APIRouter()
IDEM = Header(default=None, alias="Idempotency-Key", description="Client-generated unique id per command (8-128 chars). Required on POST creates.")


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ------------------------------------------------------------------ dependencies
def get_conn(request: Request):
    with request.app.state.pool.connection() as conn:
        try:
            yield conn
        finally:
            # Runs after the handler's transaction block has ended (committed or rolled back). The wake-up carries no data: subscribers read
            # committed events from PostgreSQL, so a rolled-back append produces at worst an empty wake-up. Never raises.
            ids = list(getattr(conn, "_ii_touched", ()) or ())
            if ids:
                conn._ii_touched.clear()
                bus = getattr(request.app.state, "bus", None)
                if bus is not None:
                    bus.publish(ids)


def _identify(request: Request, conn, authorization) -> Principal:
    """Authenticate + the Stage 22 controls (lockout, per-identity rate limit, signature, replay). EVERY authenticated endpoint goes through this, including /api/meta/me."""
    cfg, now = request.app.state.security, request.app.state.clock().timestamp()
    ip = security_guard.client_ip(request, cfg)
    if cfg.rate_enabled:
        ratelimit.check_auth_lockout(conn, ip, now, cfg)                     # an address that keeps failing authentication is refused before it can try again
    try:
        p = authenticate(request.app.state.tokens, authorization)
    except ApiError as e:
        if cfg.rate_enabled: ratelimit.note_auth_failure(conn, ip, now, cfg, e.message)
        raise
    security_guard.check(conn, request, p, cfg, now)                         # per-identity rate limit -> request signature -> replay protection
    return p


def perm(permission: str):
    def dep(request: Request, conn=Depends(get_conn), authorization: str | None = Header(default=None)) -> Principal:
        p = _identify(request, conn, authorization)
        authorize(conn, p, permission, target=f"{request.method} {request.url.path}")
        return p
    return dep


# ------------------------------------------------------------------ serializers (validated through the response models)
def incident_out(r: dict) -> dict:
    return S.IncidentOut(incident_id=str(r["id"]), title=r["title"], status=r["status"], priority=r["priority"], created_at=S.iso(r["created_at"]),
                         updated_at=S.iso(r["updated_at"]), resolved_at=S.iso(r["resolved_at"]), detected_at=S.iso(r["detected_at"]),
                         response_target_minutes=r["response_target_minutes"], response_deadline=S.iso(r["response_deadline"]),
                         affected_services=list(r["affected_services"]), primary_suspect=r["primary_suspect"], confidence=r["confidence"], version=r["version"],
                         priority_source=r["priority_source"], priority_rationale=list(r["priority_rationale"]), last_sequence=r["last_sequence"]).model_dump(mode="json")


def event_out(e: dict) -> dict:
    return S.EventOut(event_id=str(e["event_id"]), event_type=e["event_type"], sequence=e["sequence"], occurred_at=S.iso(e["occurred_at"]), producer=e["producer"],
                      actor=e.get("actor"), schema_version=e["schema_version"], correlation_id=str(e["correlation_id"]), payload=e["payload"]).model_dump(mode="json")


def task_out(t: dict) -> dict:
    return S.TaskOut(task_id=str(t["id"]), incident_id=str(t["incident_id"]), title=t["title"], status=t["status"], assignee=t["assignee"], created_at=S.iso(t["created_at"]),
                     updated_at=S.iso(t["updated_at"]), completed_at=S.iso(t["completed_at"]), version=t["version"]).model_dump(mode="json")


def comment_out(c: dict) -> dict:
    return S.CommentOut(comment_id=str(c["id"]), incident_id=str(c["incident_id"]), author=c["author"], body=c["body"], created_at=S.iso(c["created_at"])).model_dump(mode="json")


def _list(model, items):
    return model(items=items, count=len(items)).model_dump(mode="json")


# ------------------------------------------------------------------ meta
@router.get("/api/meta/state-machine", response_model=S.StateMachineOut, tags=["system"], summary="The enforced incident state machine (data-driven clients)")
def state_machine_meta(p: Principal = Depends(perm("incident:read"))):
    m = load_machine()
    return S.StateMachineOut(initial=m.initial, order=list(m.order), transitions={k: list(v) for k, v in m.transitions.items()}, backward=sorted(m.backward),
                             reason_required=sorted(m.reason_required), guards=dict(m.guards), terminal=list(m.terminal)).model_dump(mode="json")


@router.get("/api/meta/me", tags=["system"], summary="The authenticated actor and role (UI hints only; the server enforces every permission)")
def whoami(request: Request, conn=Depends(get_conn), authorization: str | None = Header(default=None)):
    p = _identify(request, conn, authorization)
    from .auth import rbac
    return {"actor": p.actor, "role": p.role, "permissions": sorted(k for k, roles in rbac()["permissions"].items() if p.role in roles)}


@router.get("/api/meta/realtime", tags=["system"], summary="Realtime fan-out status (Redis wake-ups; PostgreSQL is the source of truth)")
def realtime_meta(request: Request, p: Principal = Depends(perm("incident:read"))):
    b, h = request.app.state.bus, request.app.state.hub
    return {"redis_configured": b.enabled, "redis_connected": b.connected, "publish_failures": b.publish_failures, "published": b.published,
            "clients": h.clients, "poll_seconds": request.app.state.ws_poll, "mode": "push" if b.connected else "db-poll-fallback"}


# ------------------------------------------------------------------ health
@router.get("/health", response_model=S.Health, tags=["system"])
def health(conn=Depends(get_conn)):
    try:
        conn.execute("SELECT 1"); return S.Health(status="ok", database="ok")
    except Exception:                                                    # noqa: BLE001
        return S.Health(status="degraded", database="unreachable")


# ------------------------------------------------------------------ intelligence ingestion
@router.post("/api/events", tags=["events"], summary="Ingest an EventEnvelope (idempotent by event_id)",
             responses={201: {"model": S.IngestResult}, 200: {"model": S.IngestResult}, 400: {"model": S.ErrorResponse}, 409: {"model": S.ErrorResponse}})
def post_event(request: Request, envelope: dict = Body(...), p: Principal = Depends(perm("event:ingest")), conn=Depends(get_conn), idem: str | None = IDEM):
    def handler():
        out = ingest_event(conn, envelope)
        return (201 if out.status == "CREATED" else 200), S.IngestResult(outcome=out.status, event_id=out.event_id, incident_id=out.incident_id,
                                                                     committed_sequences=[e["sequence"] for e in out.committed_events], detail=out.detail).model_dump(mode="json")
    return idempotency.execute(conn, actor=p.actor, method="POST", path=request.url.path, body=envelope, key=idem, required=False, handler=handler)


# ------------------------------------------------------------------ incidents
@router.post("/api/incidents", tags=["incidents"], summary="Create an incident manually",
             responses={201: {"model": S.IncidentEnvelope}, 400: {"model": S.ErrorResponse}, 403: {"model": S.ErrorResponse}})
def create_incident(request: Request, req: S.CreateIncident, p: Principal = Depends(perm("incident:create")), conn=Depends(get_conn), idem: str | None = IDEM):
    def handler():
        now = _now()
        why = [f"priority set manually by {p.actor}" + (f": {req.reason}" if req.reason else "")]
        inc, _ = service.create_incident(conn, title=req.title, priority=req.priority, priority_source="manual", priority_rationale=why, detected_at=now,
                                         affected_services=req.affected_services, actor=p.actor)
        return 201, S.IncidentEnvelope(incident=incident_out(inc), server_time=S.iso(now)).model_dump(mode="json")
    return idempotency.execute(conn, actor=p.actor, method="POST", path=request.url.path, body=req.model_dump(), key=idem, required=True, handler=handler)


@router.get("/api/incidents", response_model=S.IncidentList, tags=["incidents"], summary="List / filter incidents")
def list_incidents(status: S.Status | None = None, priority: S.Priority | None = None, limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
                   p: Principal = Depends(perm("incident:read")), conn=Depends(get_conn)):
    where, args = "true", []
    if status: where += " AND status=%s"; args.append(status)
    if priority: where += " AND priority=%s"; args.append(priority)
    total = conn.execute(f"SELECT count(*) c FROM incidents WHERE {where}", args).fetchone()["c"]
    rows = conn.execute(f"SELECT * FROM incidents WHERE {where} ORDER BY created_at DESC, id LIMIT %s OFFSET %s", (*args, limit, offset)).fetchall()
    return S.IncidentList(items=[incident_out(r) for r in rows], count=len(rows), total=total, limit=limit, offset=offset, server_time=S.iso(_now()))


@router.get("/api/incidents/{incident_id}", response_model=S.IncidentEnvelope, tags=["incidents"], responses={404: {"model": S.ErrorResponse}})
def get_incident(incident_id: uuid.UUID, p: Principal = Depends(perm("incident:read")), conn=Depends(get_conn)):
    return S.IncidentEnvelope(incident=incident_out(service.get_incident(conn, str(incident_id))), server_time=S.iso(_now()))


@router.patch("/api/incidents/{incident_id}/status", tags=["incidents"], summary="State-machine transition",
              responses={200: {"model": S.StatusChanged}, 400: {"model": S.ErrorResponse}, 404: {"model": S.ErrorResponse}, 409: {"model": S.ErrorResponse}})
def change_status(incident_id: uuid.UUID, request: Request, req: S.ChangeStatus, p: Principal = Depends(perm("incident:transition")), conn=Depends(get_conn), idem: str | None = IDEM):
    def handler():
        inc, events = service.transition_status(conn, str(incident_id), req.status, actor=p.actor, reason=req.reason, expected_version=req.expected_version)
        return 200, S.StatusChanged(incident=incident_out(inc), events=[event_out(e) for e in events], server_time=S.iso(_now())).model_dump(mode="json")
    return idempotency.execute(conn, actor=p.actor, method="PATCH", path=request.url.path, body=req.model_dump(), key=idem, required=False, handler=handler)


@router.get("/api/incidents/{incident_id}/timeline", response_model=S.Timeline, tags=["incidents"], summary="Durable event timeline (catch-up via after_sequence)")
def timeline(incident_id: uuid.UUID, after_sequence: int = Query(0, ge=0), limit: int = Query(200, ge=1, le=1000), p: Principal = Depends(perm("incident:read")), conn=Depends(get_conn)):
    inc = service.get_incident(conn, str(incident_id))
    rows = service.get_timeline(conn, str(incident_id), after_sequence=after_sequence, limit=limit + 1)
    return S.Timeline(incident_id=str(incident_id), events=[event_out(r) for r in rows[:limit]], last_sequence=inc["last_sequence"], has_more=len(rows) > limit)


@router.get("/api/incidents/{incident_id}/evidence", response_model=S.EvidenceList, tags=["investigation"])
def evidence(incident_id: uuid.UUID, p: Principal = Depends(perm("incident:read")), conn=Depends(get_conn)):
    return _list(S.EvidenceList, [S.EvidenceOut(evidence_id=str(r["id"]), incident_id=str(r["incident_id"]), evidence_type=r["evidence_type"], source_ref=r["source_ref"], provenance=r["provenance"],
                                                weight=r["weight"], payload=r["payload"], created_at=S.iso(r["created_at"])).model_dump(mode="json") for r in collab.list_evidence(conn, str(incident_id))])


@router.get("/api/incidents/{incident_id}/hypotheses", response_model=S.HypothesisList, tags=["investigation"])
def hypotheses(incident_id: uuid.UUID, p: Principal = Depends(perm("incident:read")), conn=Depends(get_conn)):
    return _list(S.HypothesisList, [S.HypothesisOut(hypothesis_id=str(r["id"]), incident_id=str(r["incident_id"]), entity_id=r["entity_id"], rank=r["rank"], score=r["score"], confidence=r["confidence"],
                                                    reasons=r["reasons"], evidence_refs=r["evidence_refs"]).model_dump(mode="json") for r in collab.list_hypotheses(conn, str(incident_id))])


@router.get("/api/incidents/{incident_id}/impact", response_model=S.ImpactOut, tags=["investigation"], summary="Latest impact analysis (observed vs predicted impact, priority rationale)")
def impact(incident_id: uuid.UUID, p: Principal = Depends(perm("incident:read")), conn=Depends(get_conn)):
    row = collab.latest_impact(conn, str(incident_id))
    if row is None:
        return S.ImpactOut(incident_id=str(incident_id), impact=None, event_id=None, sequence=None, occurred_at=None, applied=False).model_dump(mode="json")
    inc = service.get_incident(conn, str(incident_id))
    return S.ImpactOut(incident_id=str(incident_id), impact=row["payload"], event_id=str(row["event_id"]), sequence=row["sequence"], occurred_at=S.iso(row["occurred_at"]),
                       applied=list(inc["priority_rationale"]) == row["payload"]["priority_rationale"]).model_dump(mode="json")


@router.get("/api/incidents/{incident_id}/recovery", tags=["investigation"], summary="Recovery state derived from durable RECOVERY_EVIDENCE (can it be resolved? why not?)",
            responses={404: {"model": S.ErrorResponse}})
def recovery(incident_id: uuid.UUID, p: Principal = Depends(perm("incident:read")), conn=Depends(get_conn)):
    return recovery_state(conn, str(incident_id))


@router.get("/api/incidents/{incident_id}/replay", tags=["investigation"], summary="Replay: the incident reconstructed from durable events, with state after every event",
            responses={404: {"model": S.ErrorResponse}})
def replay(incident_id: uuid.UUID, p: Principal = Depends(perm("incident:read")), conn=Depends(get_conn)):
    return build_replay(conn, str(incident_id))


@router.get("/api/incidents/{incident_id}/postmortem", tags=["investigation"], summary="Factual postmortem built only from stored incident data (DRAFT while open)",
            responses={404: {"model": S.ErrorResponse}})
def postmortem(incident_id: uuid.UUID, request: Request, p: Principal = Depends(perm("incident:read")), conn=Depends(get_conn)):
    pm = build_postmortem(conn, str(incident_id), now=request.app.state.clock())
    return {**pm, "markdown": to_markdown(pm)}


@router.get("/api/handoff", tags=["investigation"], summary="Morning handoff: active incidents needing attention + recently closed (stored data only)")
def handoff(request: Request, window_hours: int = Query(12, ge=1, le=168), p: Principal = Depends(perm("incident:read")), conn=Depends(get_conn)):
    return build_handoff(conn, now=request.app.state.clock(), window_hours=window_hours)


@router.get("/api/incidents/{incident_id}/similar", tags=["investigation"], summary="Similar past incidents, with a per-component score and the reasons they are considered similar",
            responses={404: {"model": S.ErrorResponse}})
def similar_route(incident_id: uuid.UUID, limit: int = Query(5, ge=1, le=20), p: Principal = Depends(perm("incident:read")), conn=Depends(get_conn)):
    return similar_incidents(conn, str(incident_id), limit=limit)


@router.get("/api/investigator/questions", tags=["investigator"], summary="The questions the evidence-grounded investigator answers")
def investigator_questions(p: Principal = Depends(perm("incident:read"))):
    return {"questions": [{"kind": k, "text": v} for k, v in QUESTIONS.items()], "provider_note": "Deterministic rules over stored evidence; no external LLM."}


@router.post("/api/incidents/{incident_id}/investigate", tags=["investigator"], summary="Ask the investigator (read-only; every claim cites evidence; never executes anything)",
             responses={400: {"model": S.ErrorResponse}, 404: {"model": S.ErrorResponse}})
def investigate_incident(incident_id: uuid.UUID, request: Request, req: S.Investigate, p: Principal = Depends(perm("incident:read")), conn=Depends(get_conn)):
    return ai_investigate(conn, str(incident_id), req.question, request.app.state.ai_provider)


@router.get("/api/incidents/{incident_id}/anomalies", response_model=S.AnomalyList, tags=["investigation"])
def anomalies(incident_id: uuid.UUID, p: Principal = Depends(perm("incident:read")), conn=Depends(get_conn)):
    return _list(S.AnomalyList, [S.AnomalyOut(anomaly_id=str(r["id"]), incident_id=str(r["incident_id"]) if r["incident_id"] else None, service_id=r["service_id"], metric=r["metric"], severity=r["severity"],
                                              confidence=r["confidence"], observed_at=S.iso(r["observed_at"]), payload=r["payload"]).model_dump(mode="json") for r in collab.list_anomalies(conn, str(incident_id))])


@router.get("/api/incidents/{incident_id}/audit", response_model=S.AuditList, tags=["investigation"])
def audit_trail(incident_id: uuid.UUID, p: Principal = Depends(perm("incident:read")), conn=Depends(get_conn)):
    return _list(S.AuditList, [S.AuditOut(audit_id=str(r["id"]), incident_id=str(r["incident_id"]) if r["incident_id"] else None, actor=r["actor"], action=r["action"], target=r["target"], result=r["result"],
                                          details=r["details"], created_at=S.iso(r["created_at"])).model_dump(mode="json") for r in collab.list_audit(conn, str(incident_id))])


# ------------------------------------------------------------------ tasks
@router.post("/api/incidents/{incident_id}/tasks", tags=["tasks"], responses={201: {"model": S.TaskResult}, 404: {"model": S.ErrorResponse}})
def create_task(incident_id: uuid.UUID, request: Request, req: S.CreateTask, p: Principal = Depends(perm("task:create")), conn=Depends(get_conn), idem: str | None = IDEM):
    def handler():
        t, events = collab.create_task(conn, str(incident_id), title=req.title, assignee=req.assignee, actor=p.actor)
        return 201, S.TaskResult(task=task_out(t), events=[event_out(e) for e in events]).model_dump(mode="json")
    return idempotency.execute(conn, actor=p.actor, method="POST", path=request.url.path, body=req.model_dump(), key=idem, required=True, handler=handler)


@router.get("/api/incidents/{incident_id}/tasks", response_model=S.TaskList, tags=["tasks"])
def list_tasks(incident_id: uuid.UUID, p: Principal = Depends(perm("incident:read")), conn=Depends(get_conn)):
    return _list(S.TaskList, [task_out(t) for t in collab.list_tasks(conn, str(incident_id))])


@router.patch("/api/tasks/{task_id}", tags=["tasks"], responses={200: {"model": S.TaskResult}, 404: {"model": S.ErrorResponse}, 409: {"model": S.ErrorResponse}})
def update_task(task_id: uuid.UUID, request: Request, req: S.UpdateTask, p: Principal = Depends(perm("task:update")), conn=Depends(get_conn), idem: str | None = IDEM):
    if req.unassign and req.assignee is not None:
        raise ApiError(400, "VALIDATION_ERROR", "set either 'assignee' or 'unassign', not both")
    if req.status is None and req.assignee is None and req.title is None and not req.unassign:
        raise ApiError(400, "VALIDATION_ERROR", "no changes requested")
    def handler():
        t, events = collab.update_task(conn, str(task_id), actor=p.actor, expected_version=req.expected_version,
                                       status=req.status if req.status is not None else _UNSET,
                                       assignee=None if req.unassign else (req.assignee if req.assignee is not None else _UNSET),
                                       title=req.title if req.title is not None else _UNSET)
        return 200, S.TaskResult(task=task_out(t), events=[event_out(e) for e in events]).model_dump(mode="json")
    return idempotency.execute(conn, actor=p.actor, method="PATCH", path=request.url.path, body=req.model_dump(), key=idem, required=False, handler=handler)


# ------------------------------------------------------------------ comments
@router.post("/api/incidents/{incident_id}/comments", tags=["comments"], responses={201: {"model": S.CommentResult}, 404: {"model": S.ErrorResponse}})
def add_comment(incident_id: uuid.UUID, request: Request, req: S.CreateComment, p: Principal = Depends(perm("comment:create")), conn=Depends(get_conn), idem: str | None = IDEM):
    def handler():
        c, events = collab.add_comment(conn, str(incident_id), body=req.body, author=p.actor)       # author = authenticated actor, never client-supplied
        return 201, S.CommentResult(comment=comment_out(c), events=[event_out(e) for e in events]).model_dump(mode="json")
    return idempotency.execute(conn, actor=p.actor, method="POST", path=request.url.path, body=req.model_dump(), key=idem, required=True, handler=handler)


@router.get("/api/incidents/{incident_id}/comments", response_model=S.CommentList, tags=["comments"])
def list_comments(incident_id: uuid.UUID, p: Principal = Depends(perm("incident:read")), conn=Depends(get_conn)):
    return _list(S.CommentList, [comment_out(c) for c in collab.list_comments(conn, str(incident_id))])


# ------------------------------------------------------------------ actions + runbooks (Stage 13)
# There is NO endpoint that accepts a command. The browser sends an allowlisted action_type + validated parameters + a reason; approve/execute
# take no input at all and act on the stored, already-validated request.
def action_out(a: dict) -> dict:
    return S.ActionOut(action_id=str(a["id"]), incident_id=str(a["incident_id"]), action_type=a["action_type"], parameters=a["parameters"], risk_level=a["risk_level"], status=a["status"],
                       approval_policy=a["approval_policy"], reason=a["reason"], requested_by=a["requested_by"], requested_at=S.iso(a["requested_at"]), expires_at=S.iso(a["expires_at"]),
                       approved_by=a["approved_by"], approved_at=S.iso(a["approved_at"]), rejected_by=a["rejected_by"], rejection_reason=a["rejection_reason"], executed_by=a["executed_by"],
                       execution_started_at=S.iso(a["execution_started_at"]), executed_at=S.iso(a["executed_at"]), result=a["result"]).model_dump(mode="json")


def _action_result(request: Request, a: dict, events: list[dict]) -> dict:
    return S.ActionResult(action=action_out(a), events=[event_out(e) for e in events], server_time=S.iso(request.app.state.clock())).model_dump(mode="json")


@router.get("/api/actions/catalog", tags=["actions"], summary="The action allowlist: types, risk, targets, parameter schema, approval rule, reversibility")
def action_catalog(request: Request, p: Principal = Depends(perm("action:read"))):
    return {**actions_catalog.public_catalog(), "execution_mode": request.app.state.executor.mode}


@router.get("/api/incidents/{incident_id}/actions", response_model=S.ActionList, tags=["actions"])
def list_actions(incident_id: uuid.UUID, request: Request, p: Principal = Depends(perm("action:read")), conn=Depends(get_conn)):
    actions_svc.expire_due(conn, request.app.state.clock(), incident_id=str(incident_id))          # time limits are applied before anything is shown
    items = [action_out(a) for a in actions_svc.list_actions(conn, str(incident_id))]
    return S.ActionList(items=items, count=len(items), server_time=S.iso(request.app.state.clock()))


@router.get("/api/incidents/{incident_id}/runbook", tags=["actions"], summary="Contextual runbook guidance derived from the incident's stored suspect and anomalies")
def runbook(incident_id: uuid.UUID, p: Principal = Depends(perm("action:read")), conn=Depends(get_conn)):
    return runbooks_mod.runbooks_for_incident(conn, str(incident_id))


@router.post("/api/incidents/{incident_id}/actions", tags=["actions"], summary="Request an allowlisted action (parameters validated, bounded, time limited)",
             responses={201: {"model": S.ActionResult}, 400: {"model": S.ErrorResponse}, 403: {"model": S.ErrorResponse}, 404: {"model": S.ErrorResponse}, 409: {"model": S.ErrorResponse}})
def request_action(incident_id: uuid.UUID, request: Request, req: S.RequestAction, p: Principal = Depends(perm("action:request")), conn=Depends(get_conn), idem: str | None = IDEM):
    def handler():
        a, events = actions_svc.request_action(conn, str(incident_id), action_type=req.action_type, parameters=req.parameters, reason=req.reason, actor=p.actor, now=request.app.state.clock())
        return 201, _action_result(request, a, events)
    return idempotency.execute(conn, actor=p.actor, method="POST", path=request.url.path, body=req.model_dump(), key=idem, required=True, handler=handler)


@router.get("/api/actions/{action_id}", response_model=S.ActionOut, tags=["actions"], responses={404: {"model": S.ErrorResponse}})
def get_action(action_id: uuid.UUID, request: Request, p: Principal = Depends(perm("action:read")), conn=Depends(get_conn)):
    actions_svc.expire_due(conn, request.app.state.clock(), action_id=str(action_id))
    return action_out(actions_svc.get_action(conn, str(action_id)))


@router.post("/api/actions/{action_id}/approve", tags=["actions"], summary="Approve a risky action (admin, never the requester)",
             responses={200: {"model": S.ActionResult}, 403: {"model": S.ErrorResponse}, 404: {"model": S.ErrorResponse}, 409: {"model": S.ErrorResponse}})
def approve_action(action_id: uuid.UUID, request: Request, req: S.ApproveAction | None = None, p: Principal = Depends(perm("action:approve")), conn=Depends(get_conn), idem: str | None = IDEM):
    def handler():
        a, events = actions_svc.approve_action(conn, str(action_id), approver=p.actor, now=request.app.state.clock())
        return 200, _action_result(request, a, events)
    return idempotency.execute(conn, actor=p.actor, method="POST", path=request.url.path, body={}, key=idem, required=False, handler=handler)


@router.post("/api/actions/{action_id}/reject", tags=["actions"], summary="Reject a pending action (admin; reason required)",
             responses={200: {"model": S.ActionResult}, 404: {"model": S.ErrorResponse}, 409: {"model": S.ErrorResponse}})
def reject_action(action_id: uuid.UUID, request: Request, req: S.RejectAction, p: Principal = Depends(perm("action:approve")), conn=Depends(get_conn), idem: str | None = IDEM):
    def handler():
        a, events = actions_svc.reject_action(conn, str(action_id), rejector=p.actor, reason=req.reason, now=request.app.state.clock())
        return 200, _action_result(request, a, events)
    return idempotency.execute(conn, actor=p.actor, method="POST", path=request.url.path, body=req.model_dump(), key=idem, required=False, handler=handler)


@router.post("/api/actions/{action_id}/execute", tags=["actions"], summary="Execute an APPROVED, unexpired action (exactly once). Takes no input.",
             responses={200: {"model": S.ActionResult}, 404: {"model": S.ErrorResponse}, 409: {"model": S.ErrorResponse}})
def execute_action(action_id: uuid.UUID, request: Request, req: S.ApproveAction | None = None, p: Principal = Depends(perm("action:execute")), conn=Depends(get_conn)):
    # Not wrapped in the idempotency transaction on purpose: the EXECUTING claim must COMMIT before anything runs. Exactly-once comes from the
    # state machine (a retry gets 409 INVALID_ACTION_STATE and can read the recorded result via GET /api/actions/{id}).
    a, events = actions_svc.execute_action(conn, str(action_id), actor=p.actor, executor=request.app.state.executor, now=request.app.state.clock())
    return _action_result(request, a, events)


@router.get("/api/security/events", tags=["security"], summary="Recent security events (rate limits, signature failures, replays, lockouts, authorization denials). Never contains credentials or bodies.")
def security_events(action: str | None = Query(default=None, max_length=40), limit: int = Query(default=100, ge=1, le=500), p: Principal = Depends(perm("security:read")), conn=Depends(get_conn)):
    from ..security.observe import EVENTS
    kinds = [action] if action else list(EVENTS)
    rows = conn.execute("SELECT id, actor, action, target, result, details, created_at FROM audit_log WHERE action = ANY(%s) ORDER BY created_at DESC, id DESC LIMIT %s", (kinds, limit)).fetchall()
    return {"items": [{"id": str(x["id"]), "actor": x["actor"], "action": x["action"], "target": x["target"], "result": x["result"], "details": x["details"], "at": S.iso(x["created_at"])} for x in rows],
            "count": len(rows), "server_time": S.iso(_now())}
