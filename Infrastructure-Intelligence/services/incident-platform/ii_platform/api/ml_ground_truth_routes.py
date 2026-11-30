"""Auditable ground-truth controls and independent Isolation Forest evaluation."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Body

from ..detection.isolation_forest import read_metadata
from ..detection.ground_truth_evaluation import evaluate
from .auth import Principal
from .routes import get_conn, perm

router = APIRouter()


def _iso(value):
    return value.isoformat() if value else None


@router.get("/api/ml/ground-truth", tags=["ml"])
def ground_truth_status(p: Principal = Depends(perm("incident:read")), conn=Depends(get_conn)):
    controls = conn.execute(
        "SELECT control_id,service_id,healthy_from,healthy_until,rationale,approved_by,approved_at,evidence "
        "FROM ml_ground_truth_controls WHERE status='APPROVED' ORDER BY approved_at DESC LIMIT 200"
    ).fetchall()
    faults = conn.execute(
        "SELECT run_id,target_id,mode,started_at,fault_ended_at,ended_at,status,recovery_verification "
        "FROM fault_injection_runs WHERE status='RECOVERY_VERIFIED' ORDER BY started_at DESC LIMIT 200"
    ).fetchall()
    metadata = read_metadata()
    latest = conn.execute(
        "SELECT evaluation_id,model_version,sample_count,positive_count,negative_count,metrics,confusion_matrix,provenance,evaluated_by,evaluated_at "
        "FROM ml_ground_truth_evaluations ORDER BY evaluated_at DESC LIMIT 1"
    ).fetchone()
    latest_payload = None
    if latest:
        latest_payload = {**dict(latest), "evaluation_id": str(latest["evaluation_id"]),
                          "evaluated_at": _iso(latest["evaluated_at"])}
        provenance = latest_payload.get("provenance") or {}
        # Restore the full reproducible report fields retained with the DB row.
        for key in ("status", "per_fault_mode", "limitations", "confidence_intervals",
                    "confidence_interval_note", "bootstrap_replicates", "bootstrap_method",
                    "dataset_splits", "test_independent_windows"):
            if key in provenance:
                latest_payload[key] = provenance[key]
    return {
        "model_version": metadata.get("version"),
        "trained_at": metadata.get("trained_at"),
        "controls": [{**dict(r), "control_id": str(r["control_id"]),
                      "healthy_from": _iso(r["healthy_from"]), "healthy_until": _iso(r["healthy_until"]),
                      "approved_at": _iso(r["approved_at"])} for r in controls],
        "verified_fault_runs": [{**dict(r), "run_id": str(r["run_id"]),
                                 "started_at": _iso(r["started_at"]), "fault_ended_at": _iso(r["fault_ended_at"]), "ended_at": _iso(r["ended_at"])}
                                for r in faults],
        "latest_evaluation": latest_payload,
        "label_policy": "Faulty only during RECOVERY_VERIFIED Fault Lab runs; normal only during approved control windows. Everything else is unlabelled.",
    }


@router.post("/api/ml/ground-truth/controls", status_code=201, tags=["ml"])
def approve_control_window(body: dict = Body(...), p: Principal = Depends(perm("ml:baseline")), conn=Depends(get_conn)):
    try:
        service_id = str(body["service_id"]).strip()
        start = datetime.fromisoformat(str(body["healthy_from"]).replace("Z", "+00:00"))
        end = datetime.fromisoformat(str(body["healthy_until"]).replace("Z", "+00:00"))
        rationale = str(body["rationale"]).strip()
        evidence = body.get("evidence") or {}
    except (KeyError, TypeError, ValueError):
        raise HTTPException(422, detail="Provide service_id, ISO healthy_from/healthy_until, rationale and evidence.")
    if start.tzinfo is None or end.tzinfo is None or end <= start:
        raise HTTPException(422, detail="Control window timestamps must include timezone and healthy_until must be later.")
    if len(rationale) < 20:
        raise HTTPException(422, detail="Rationale must contain at least 20 characters.")
    if not isinstance(evidence, dict) or not evidence:
        raise HTTPException(422, detail="Evidence is required (for example health-check results and experiment/control-run reference).")
    if not str(evidence.get("verification_method") or "").strip():
        raise HTTPException(422, detail="Evidence must include verification_method.")
    checks = evidence.get("health_checks")
    if not isinstance(checks, list) or len(checks) < 2:
        raise HTTPException(422, detail="Provide at least two timestamped health_checks spanning the control window.")
    parsed_checks = []
    for item in checks:
        if not isinstance(item, dict) or not item.get("observed_at") or item.get("status") not in ("healthy", "ok", "passed"):
            raise HTTPException(422, detail="Every health check must contain observed_at and a successful status (healthy, ok, or passed).")
        try:
            stamp = datetime.fromisoformat(str(item["observed_at"]).replace("Z", "+00:00"))
        except ValueError:
            raise HTTPException(422, detail="Health-check observed_at values must be ISO timestamps.")
        if stamp.tzinfo is None:
            raise HTTPException(422, detail="Health-check timestamps must include a timezone.")
        parsed_checks.append(stamp)
    if min(parsed_checks) > start or max(parsed_checks) < end:
        raise HTTPException(422, detail="Successful health checks must span the complete healthy control interval.")
    metadata = read_metadata()
    if not metadata.get("model_trained") or not metadata.get("trained_at"):
        raise HTTPException(409, detail="Train the model before approving independent test control windows.")
    trained_at = datetime.fromisoformat(str(metadata["trained_at"]).replace("Z", "+00:00"))
    if start <= trained_at:
        raise HTTPException(422, detail="Healthy test control must start after the current model training timestamp.")
    count = conn.execute(
        "SELECT count(*) AS n FROM telemetry_samples WHERE service_id=%s AND observed_at BETWEEN %s AND %s "
        "AND source IS DISTINCT FROM 'simulation'",
        (service_id, start, end),
    ).fetchone()["n"]
    if count < 12:
        raise HTTPException(422, detail=f"Only {count} observed samples in this service window; at least 12 are required.")
    overlap = conn.execute(
        "SELECT EXISTS(SELECT 1 FROM fault_injection_runs WHERE target_id=%s "
        "AND status IN ('ACTIVE','RECOVERY_VERIFYING','RECOVERY_VERIFIED','RECOVERY_UNVERIFIED') "
        "AND started_at <= %s AND COALESCE(ended_at,expires_at,now()) >= %s) AS yes",
        (service_id, end, start),
    ).fetchone()["yes"]
    if overlap:
        raise HTTPException(409, detail="Control window overlaps a Fault Lab run and cannot be labelled normal.")
    train_overlap = conn.execute(
        "SELECT EXISTS(SELECT 1 FROM ml_healthy_baselines WHERE status='APPROVED' AND service_id=%s "
        "AND healthy_from <= %s AND healthy_until >= %s) AS yes",
        (service_id, end, start),
    ).fetchone()["yes"]
    if train_overlap:
        raise HTTPException(409, detail="Control window overlaps an approved training baseline. Choose an independent post-training window.")
    row = conn.execute(
        "INSERT INTO ml_ground_truth_controls(service_id,healthy_from,healthy_until,status,rationale,approved_by,evidence) "
        "VALUES (%s,%s,%s,'APPROVED',%s,%s,%s::jsonb) "
        "RETURNING control_id,service_id,healthy_from,healthy_until,approved_at",
        (service_id, start, end, rationale, p.actor, json.dumps(evidence)),
    ).fetchone()
    return {**dict(row), "control_id": str(row["control_id"]),
            "healthy_from": _iso(row["healthy_from"]), "healthy_until": _iso(row["healthy_until"]),
            "approved_at": _iso(row["approved_at"]), "eligible_observations": int(count)}


@router.post("/api/ml/ground-truth/evaluate", tags=["ml"])
def run_ground_truth_evaluation(p: Principal = Depends(perm("incident:read")), conn=Depends(get_conn)):
    metadata = read_metadata()
    if not metadata.get("model_trained") or not metadata.get("version") or not metadata.get("trained_at"):
        raise HTTPException(409, detail="Train the Isolation Forest before running independent evaluation.")
    try:
        return evaluate(conn, str(metadata["version"]), str(metadata["trained_at"]), p.actor)
    except Exception as exc:
        # Surface actionable DB/schema errors without exposing internal stack traces.
        raise HTTPException(503, detail="Ground-truth evaluation failed. Check API logs and confirm migration 0013 is applied.")
