"""Pydantic request/response models. They document the API (OpenAPI) and VALIDATE every response, so serializer drift is caught."""
from __future__ import annotations
from datetime import datetime, timezone
from typing import Annotated, Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

Status = Literal["DETECTED", "ACKNOWLEDGED", "TRIAGED", "INVESTIGATING", "MITIGATING", "RECOVERY_VERIFY", "RESOLVED", "FALSE_POSITIVE", "REOPENED"]
Priority = Literal["HIGH", "MEDIUM", "LOW"]
TaskStatus = Literal["OPEN", "ASSIGNED", "IN_PROGRESS", "BLOCKED", "DONE"]
ServiceId = Field(pattern=r"^[a-z0-9][a-z0-9_.-]{0,62}$")
Actor = Field(pattern=r"^[A-Za-z0-9_.@-]{1,64}$")


def iso(dt: datetime | None) -> str | None:
    return None if dt is None else dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ---------------------------------------------------------------- requests
class CreateIncident(Strict):
    title: str = Field(min_length=1, max_length=200)
    priority: Priority
    affected_services: list[Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_.-]{0,62}$")]] = Field(default_factory=list, max_length=20)
    reason: Optional[str] = Field(default=None, max_length=500)


class ChangeStatus(Strict):
    status: Status
    expected_version: Optional[int] = Field(default=None, ge=1)
    reason: Optional[str] = Field(default=None, max_length=500, description="Required (non-blank) for backward transitions (MITIGATING->INVESTIGATING, RECOVERY_VERIFY->MITIGATING|INVESTIGATING) and for RESOLVED->REOPENED (D-27); otherwise optional. Missing => 422 REASON_REQUIRED.")


class CreateTask(Strict):
    title: str = Field(min_length=1, max_length=300)
    assignee: Optional[str] = Field(default=None, pattern=r"^[A-Za-z0-9_.@-]{1,64}$")


class UpdateTask(Strict):
    expected_version: Optional[int] = Field(default=None, ge=1)
    status: Optional[TaskStatus] = None
    assignee: Optional[str] = Field(default=None, pattern=r"^[A-Za-z0-9_.@-]{1,64}$")
    title: Optional[str] = Field(default=None, min_length=1, max_length=300)
    unassign: bool = False


class CreateComment(Strict):
    body: str = Field(min_length=1, max_length=4000)


# ---------------------------------------------------------------- responses
class ErrorDetail(BaseModel):
    code: str
    message: str
    details: Optional[dict[str, Any]] = None


class ErrorResponse(BaseModel):
    error: ErrorDetail


class IncidentOut(Strict):
    incident_id: str
    title: str
    status: Status
    priority: Priority
    created_at: str
    updated_at: str
    resolved_at: Optional[str]
    detected_at: str
    response_target_minutes: Literal[10, 30, 120]
    response_deadline: str
    affected_services: list[str]
    primary_suspect: Optional[str]
    confidence: Optional[float]
    version: int
    priority_source: Literal["provisional_anomaly_severity", "impact_analysis", "manual"]
    priority_rationale: list[str]
    last_sequence: int


class IncidentEnvelope(Strict):
    incident: IncidentOut
    server_time: str


class IncidentList(Strict):
    items: list[IncidentOut]
    count: int
    total: int
    limit: int
    offset: int
    server_time: str


class EventOut(Strict):
    event_id: str
    event_type: str
    sequence: int
    occurred_at: str
    producer: str
    actor: Optional[str]
    schema_version: int
    correlation_id: str
    payload: dict[str, Any]


class Timeline(Strict):
    incident_id: str
    events: list[EventOut]
    last_sequence: int
    has_more: bool


class StatusChanged(Strict):
    incident: IncidentOut
    events: list[EventOut]
    server_time: str


class TaskOut(Strict):
    task_id: str
    incident_id: str
    title: str
    status: TaskStatus
    assignee: Optional[str]
    created_at: str
    updated_at: str
    completed_at: Optional[str]
    version: int


class TaskResult(Strict):
    task: TaskOut
    events: list[EventOut]


class TaskList(Strict):
    items: list[TaskOut]
    count: int


class CommentOut(Strict):
    comment_id: str
    incident_id: str
    author: str
    body: str
    created_at: str


class CommentResult(Strict):
    comment: CommentOut
    events: list[EventOut]


class CommentList(Strict):
    items: list[CommentOut]
    count: int


class EvidenceOut(Strict):
    evidence_id: str
    incident_id: str
    evidence_type: str
    source_ref: str
    provenance: Literal["observed", "simulated", "predicted"]
    weight: Optional[float]
    payload: dict[str, Any]
    created_at: str


class HypothesisOut(Strict):
    hypothesis_id: str
    incident_id: str
    entity_id: str
    rank: int
    score: float
    confidence: float
    reasons: list[Any]
    evidence_refs: list[str]


class AnomalyOut(Strict):
    anomaly_id: str
    incident_id: Optional[str]
    service_id: str
    metric: str
    severity: str
    confidence: float
    observed_at: str
    payload: dict[str, Any]


class AuditOut(Strict):
    audit_id: str
    incident_id: Optional[str]
    actor: str
    action: str
    target: Optional[str]
    result: str
    details: Optional[dict[str, Any]]
    created_at: str


class ListOf(Strict):
    items: list[Any]
    count: int


class EvidenceList(Strict):
    items: list[EvidenceOut]
    count: int


class ImpactOut(Strict):
    """Latest IMPACT_RESULT. `impact` is null until impact analysis has run (the incident then still shows its provisional priority).
    `applied` is true when the incident's current priority rationale IS this result's (false e.g. for a manual priority or a closed incident)."""
    incident_id: str
    impact: Optional[dict[str, Any]]
    event_id: Optional[str]
    sequence: Optional[int]
    occurred_at: Optional[str]
    applied: bool


class HypothesisList(Strict):
    items: list[HypothesisOut]
    count: int


class AnomalyList(Strict):
    items: list[AnomalyOut]
    count: int


class AuditList(Strict):
    items: list[AuditOut]
    count: int


class IngestResult(Strict):
    outcome: Literal["CREATED", "ATTACHED", "DUPLICATE", "DUPLICATE_ANOMALY", "STORED"]
    event_id: str
    incident_id: Optional[str]
    committed_sequences: list[int]
    detail: str


class Health(Strict):
    status: Literal["ok", "degraded"]
    database: Literal["ok", "unreachable"]


class StateMachineOut(Strict):
    """The incident state machine exactly as the platform enforces it (shared/constants/incident_state_machine.json), so clients never hardcode it."""
    initial: str
    order: list[str]
    transitions: dict[str, list[str]]
    backward: list[str]
    reason_required: list[str]
    guards: dict[str, str]
    terminal: list[str]


# ---------------------------------------------------------------- actions (Stage 13)
class RequestAction(Strict):
    """The browser sends an allowlisted action TYPE + validated parameters + a reason. There is deliberately no field for a command line."""
    action_type: str = Field(min_length=1, max_length=40, pattern=r"^[A-Z][A-Z_]{1,38}$")
    parameters: dict[str, Any] = Field(default_factory=dict)
    reason: str = Field(min_length=1, max_length=500)


class ApproveAction(Strict):
    """Intentionally empty: approving/executing acts on the STORED, already-validated request only."""


class RejectAction(Strict):
    reason: str = Field(min_length=1, max_length=500)


class ActionOut(BaseModel):
    action_id: str
    incident_id: str
    action_type: str
    parameters: dict[str, Any]
    risk_level: Literal["low", "medium", "high"]
    status: Literal["PENDING_APPROVAL", "APPROVED", "EXECUTING", "SUCCEEDED", "FAILED", "REJECTED", "EXPIRED"]
    approval_policy: Literal["two-person-admin", "low-risk-auto"]
    reason: str
    requested_by: str
    requested_at: str
    expires_at: str
    approved_by: Optional[str] = None
    approved_at: Optional[str] = None
    rejected_by: Optional[str] = None
    rejection_reason: Optional[str] = None
    executed_by: Optional[str] = None
    execution_started_at: Optional[str] = None
    executed_at: Optional[str] = None
    result: Optional[dict[str, Any]] = None


class ActionResult(BaseModel):
    action: ActionOut
    events: list[EventOut]
    server_time: str


class ActionList(BaseModel):
    items: list[ActionOut]
    count: int
    server_time: str


# ---------------------------------------------------------------- scenarios (Stage 14)
class RunScenario(Strict):
    """A scenario run is requested by scenario_id + bounded numeric overrides + a reason. There is no field for a command, a target host or a script."""
    parameters: dict[str, Any] = Field(default_factory=dict, max_length=10)
    reason: str = Field(min_length=1, max_length=500)


class ScenarioRunOut(BaseModel):
    run_id: str
    scenario_id: str
    status: Literal["PENDING", "INJECTING", "ACTIVE", "RECOVERING", "COMPLETED", "FAILED", "EXPIRED"]
    execution_mode: Literal["simulated"]
    requested_by: str
    reason: Optional[str] = None
    parameters: dict[str, Any]
    started_at: str
    expires_at: str
    ended_at: Optional[str] = None
    injected: bool
    recovered: bool
    verified: bool
    incident_id: Optional[str] = None
    result: Optional[dict[str, Any]] = None


class ScenarioRunResult(BaseModel):
    run: ScenarioRunOut
    server_time: str


class ScenarioRunList(BaseModel):
    items: list[ScenarioRunOut]
    count: int
    server_time: str


class Investigate(Strict):
    question: str = Field(min_length=2, max_length=300)
