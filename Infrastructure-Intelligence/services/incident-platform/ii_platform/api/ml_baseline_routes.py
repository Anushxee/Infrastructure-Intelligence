"""Admin-controlled, auditable healthy-baseline windows for Isolation Forest training."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException

from ..detection.isolation_forest import _series_identity
from ..ml_baseline_models import BaselineApproval
from .auth import Principal
from .routes import get_conn, perm

router = APIRouter()


def _iso(value):
    return value.isoformat() if value else None


@router.get("/api/ml/baselines", tags=["ml"], summary="List approved and revoked healthy baseline windows")
def list_baselines(p: Principal = Depends(perm("ml:baseline")), conn=Depends(get_conn)):
    rows = conn.execute(
        "SELECT baseline_id,series_identity,service_id,metric,unit,labels,source,healthy_from,healthy_until,status,"
        "rationale,approved_by,approved_at,revoked_by,revoked_at,provenance FROM ml_healthy_baselines "
        "ORDER BY approved_at DESC LIMIT 500"
    ).fetchall()
    return {"items": [{**dict(r), "baseline_id": str(r["baseline_id"]),
                       "healthy_from": _iso(r["healthy_from"]), "healthy_until": _iso(r["healthy_until"]),
                       "approved_at": _iso(r["approved_at"]),
                       "revoked_at": _iso(r["revoked_at"]) if r["revoked_at"] else None} for r in rows],
            "count": len(rows), "training_policy": "Only APPROVED windows contribute to Isolation Forest training."}


@router.post("/api/ml/baselines", status_code=201, tags=["ml"], summary="Approve a verified healthy telemetry window for one dimensional series")
def approve_baseline(req: BaselineApproval, p: Principal = Depends(perm("ml:baseline")), conn=Depends(get_conn)):
    identity = _series_identity(req.service_id, req.metric, req.unit, req.labels, req.source)
    # Require at least the minimum model sample count inside the proposed window.
    count = conn.execute(
        "SELECT count(*) AS n FROM telemetry_samples WHERE service_id=%s AND metric=%s "
        "AND COALESCE(unit,'')=%s AND COALESCE(labels,'{}'::jsonb)=%s::jsonb AND COALESCE(source,'')=%s "
        "AND observed_at >= %s AND observed_at <= %s AND source IS DISTINCT FROM 'simulation'",
        (req.service_id, req.metric, req.unit, json.dumps(req.labels, sort_keys=True), req.source,
         req.healthy_from, req.healthy_until),
    ).fetchone()["n"]
    if count < 12:
        raise HTTPException(422, detail=f"Baseline window has {count} eligible observations; at least 12 are required.")
    row = conn.execute(
        "INSERT INTO ml_healthy_baselines(series_identity,service_id,metric,unit,labels,source,healthy_from,healthy_until,status,"
        "rationale,approved_by,provenance) VALUES (%s,%s,%s,%s,%s::jsonb,%s,%s,%s,'APPROVED',%s,%s,%s::jsonb) "
        "RETURNING baseline_id,series_identity,status,healthy_from,healthy_until,approved_at",
        (identity, req.service_id, req.metric, req.unit, json.dumps(req.labels, sort_keys=True), req.source,
         req.healthy_from, req.healthy_until, req.rationale, p.actor, json.dumps(req.provenance, sort_keys=True)),
    ).fetchone()
    return {**dict(row), "baseline_id": str(row["baseline_id"]), "healthy_from": _iso(row["healthy_from"]),
            "healthy_until": _iso(row["healthy_until"]), "approved_at": _iso(row["approved_at"]),
            "series_identity": identity, "eligible_observations": count}


@router.post("/api/ml/baselines/{baseline_id}/revoke", tags=["ml"], summary="Revoke a previously approved healthy baseline")
def revoke_baseline(baseline_id: UUID, p: Principal = Depends(perm("ml:baseline")), conn=Depends(get_conn)):
    row = conn.execute(
        "UPDATE ml_healthy_baselines SET status='REVOKED',revoked_by=%s,revoked_at=now() "
        "WHERE baseline_id=%s AND status='APPROVED' RETURNING baseline_id,series_identity,status,revoked_at",
        (p.actor, baseline_id),
    ).fetchone()
    if not row:
        raise HTTPException(404, detail="Approved baseline not found")
    return {**dict(row), "baseline_id": str(row["baseline_id"]), "revoked_at": _iso(row["revoked_at"])}
