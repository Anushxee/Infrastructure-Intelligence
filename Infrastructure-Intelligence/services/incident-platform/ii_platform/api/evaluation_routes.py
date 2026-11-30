"""Evaluation (Stage 20): read-only views over the durable `evaluations` rows. Same permission as the scenario catalog (scenario:read)."""
from __future__ import annotations

from fastapi import APIRouter, Depends

from ..evaluation import aggregate
from .auth import Principal
from .routes import _now, get_conn, perm

router = APIRouter()


@router.get("/api/evaluations/summary", tags=["evaluation"], summary="Aggregate metrics over the latest evaluation of every scenario (null = not measured; denominators always stated)")
def evaluation_summary(p: Principal = Depends(perm("scenario:read")), conn=Depends(get_conn)):
    return {"summary": aggregate.summary(conn), "basis": "latest evaluation per scenario; simulated time; computed only from stored evaluation rows"}


@router.get("/api/evaluations", tags=["evaluation"], summary="Per-scenario evaluation records (latest per scenario), with every failed check")
def evaluation_list(verdict: str | None = None, p: Principal = Depends(perm("scenario:read")), conn=Depends(get_conn)):
    rows = [aggregate.row_out(r) for r in aggregate.latest_rows(conn)]
    if verdict:
        rows = [r for r in rows if r["verdict"] == verdict.upper()]
    return {"items": rows, "count": len(rows)}
