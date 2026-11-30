"""Scenario catalog + runs (Stage 14). A run is requested by scenario_id (+ bounded numeric overrides + reason): the browser never sends a command.
Authorization is checked server-side on every endpoint (scenario:read viewer+, scenario:run / scenario:recover admin only)."""
from __future__ import annotations
import logging
import uuid

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse

from ..scenarios import service as svc
from . import idempotency, schemas as S
from .auth import Principal
from .routes import IDEM, _now, get_conn, perm

log = logging.getLogger("ii_platform.scenarios")
router = APIRouter()


def run_out(r: dict) -> dict:
    return S.ScenarioRunOut(run_id=str(r["id"]), scenario_id=r["scenario_id"], status=r["status"], execution_mode=r["execution_mode"], requested_by=r["requested_by"], reason=r["reason"],
                            parameters=r["parameters"], started_at=S.iso(r["started_at"]), expires_at=S.iso(r["expires_at"]), ended_at=S.iso(r["ended_at"]), injected=r["injected"],
                            recovered=r["recovered"], verified=r["verified"], incident_id=str(r["incident_id"]) if r["incident_id"] else None, result=r["result"]).model_dump(mode="json")


def _result(request: Request, r: dict) -> dict:
    return S.ScenarioRunResult(run=run_out(r), server_time=S.iso(request.app.state.clock())).model_dump(mode="json")


@router.get("/api/scenarios", tags=["scenarios"], summary="The scenario catalog (all 50): contract summary, tunable bounds, execution mode")
def list_scenarios(category: str | None = None, p: Principal = Depends(perm("scenario:read"))):
    items = [svc.summary(s) for s in svc.catalog().values() if not category or s.d["category"] == category]
    return {"items": items, "count": len(items)}


@router.get("/api/scenarios/{scenario_id}", tags=["scenarios"], summary="One full scenario contract (including ground truth and evaluation rules, labelled as such)",
            responses={404: {"model": S.ErrorResponse}})
def get_scenario(scenario_id: str, p: Principal = Depends(perm("scenario:read"))):
    s = svc.get_scenario(scenario_id)
    return {"scenario": s.d, "summary": svc.summary(s), "note": "ground_truth and evaluation_rules are used ONLY to judge a run; no engine reads them as a signal"}


def _worker(app, run_id: str) -> None:
    try:
        with app.state.pool.connection() as conn:
            svc.execute_run(conn, run_id, now=app.state.clock(), publish=app.state.bus.publish)
    except Exception:                                                        # noqa: BLE001 - execute_run settles the claim itself; this is the last line of defence
        log.exception("scenario worker crashed for run %s", run_id)


@router.post("/api/scenarios/{scenario_id}/runs", tags=["scenarios"], status_code=202,
             summary="Start a controlled, bounded, SIMULATED scenario run (admin). Returns 202; the run executes in a worker and its incident appears through the normal pipeline",
             responses={202: {"model": S.ScenarioRunResult}, 400: {"model": S.ErrorResponse}, 404: {"model": S.ErrorResponse}, 409: {"model": S.ErrorResponse}})
def start_run(scenario_id: str, req: S.RunScenario, request: Request, p: Principal = Depends(perm("scenario:run")), conn=Depends(get_conn), idem: str | None = IDEM):
    def handler():
        r = svc.request_run(conn, scenario_id, parameters=req.parameters, reason=req.reason, actor=p.actor, now=request.app.state.clock())
        return 202, _result(request, r)
    resp = idempotency.execute(conn, actor=p.actor, method="POST", path=request.url.path, body=req.model_dump(), key=idem, required=True, handler=handler)
    if resp.status_code == 202:                                              # AFTER the commit (the worker must see the row); a replay re-submits harmlessly: the claim is exactly-once
        import json
        rid = json.loads(resp.body)["run"]["run_id"]
        request.app.state.scenario_executor.submit(_worker, request.app, rid)
    return resp


@router.get("/api/scenario-runs", response_model=S.ScenarioRunList, tags=["scenarios"])
def list_runs(request: Request, scenario_id: str | None = None, status: str | None = None, incident_id: uuid.UUID | None = None, limit: int = Query(50, ge=1, le=200),
              p: Principal = Depends(perm("scenario:read")), conn=Depends(get_conn)):
    svc.expire_due(conn, request.app.state.clock())
    items = [run_out(r) for r in svc.list_runs(conn, scenario_id=scenario_id, status=status, incident_id=str(incident_id) if incident_id else None, limit=limit)]
    return S.ScenarioRunList(items=items, count=len(items), server_time=S.iso(request.app.state.clock())).model_dump(mode="json")


@router.get("/api/scenario-runs/{run_id}", response_model=S.ScenarioRunResult, tags=["scenarios"], responses={404: {"model": S.ErrorResponse}})
def get_run(run_id: uuid.UUID, request: Request, p: Principal = Depends(perm("scenario:read")), conn=Depends(get_conn)):
    svc.expire_due(conn, request.app.state.clock())                          # time limits are applied before anything is shown
    return _result(request, svc.get_run(conn, str(run_id)))


@router.post("/api/scenario-runs/{run_id}/recover", tags=["scenarios"], response_model=S.ScenarioRunResult,
             summary="Apply the scenario's mitigation to an ACTIVE run and VERIFY recovery from observed telemetry (admin). Records RECOVERY_EVIDENCE on the incident (MITIGATING -> RECOVERY_VERIFY); never resolves it.",
             responses={404: {"model": S.ErrorResponse}, 409: {"model": S.ErrorResponse}})
def recover_run(run_id: uuid.UUID, request: Request, p: Principal = Depends(perm("scenario:recover")), conn=Depends(get_conn), idem: str | None = IDEM):
    def handler():
        r = svc.recover_run(conn, str(run_id), actor=p.actor, now=request.app.state.clock(), publish=request.app.state.bus.publish)
        return 200, _result(request, r)
    return idempotency.execute(conn, actor=p.actor, method="POST", path=request.url.path, body={}, key=idem, required=True, handler=handler)
