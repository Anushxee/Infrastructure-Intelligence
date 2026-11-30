"""Authenticated OTLP/JSON ingestion and read-only telemetry query endpoints."""
from __future__ import annotations

from datetime import datetime
import os

from fastapi import APIRouter, Body, Depends, Query
from psycopg.types.json import Jsonb

from ii_intel.telemetry.models import ServiceResolver, TelemetryRejected, normalize_sample
from ii_intel.telemetry.sources.otlp import otlp_to_raw_samples
from .auth import Principal
from .routes import get_conn, perm

router = APIRouter()
KNOWN_SERVICES = {
    "ii-product-service", "ii-order-service", "ii-api-gateway",
    "taskflow-auth-service", "taskflow-task-service", "taskflow-api-gateway",
}
RESOLVER = ServiceResolver(known_service_ids=KNOWN_SERVICES)
MAX_BATCH = 2000


@router.post("/v1/metrics", tags=["telemetry"], summary="Ingest OTLP/JSON metrics from trusted telemetry producers")
def ingest_otlp_metrics(doc: dict = Body(...), p: Principal = Depends(perm("event:ingest")), conn=Depends(get_conn)):
    raw_samples, problems = otlp_to_raw_samples(doc, source="application")
    if len(raw_samples) > MAX_BATCH:
        return {"accepted": 0, "duplicates": 0, "rejected": len(raw_samples), "problems": ["batch exceeds 2000 samples"]}
    accepted = duplicates = 0
    rejected = len(problems)
    rejected_details = list(problems[:20])
    for raw in raw_samples:
        try:
            metric, _warnings = normalize_sample(raw, resolver=RESOLVER)
        except TelemetryRejected as exc:
            rejected += 1
            if len(rejected_details) < 20:
                rejected_details.append(f"{exc.code}: {exc.message}")
            continue
        row = conn.execute(
            "INSERT INTO telemetry_samples(metric_id,service_id,metric,value,unit,observed_at,labels,source) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(metric_id) DO NOTHING RETURNING metric_id",
            (metric.metric_id, metric.service_id, metric.metric, metric.value, metric.unit,
             datetime.fromisoformat(metric.timestamp.replace("Z", "+00:00")), Jsonb(metric.labels), metric.source),
        ).fetchone()
        if row:
            accepted += 1
        else:
            existing = conn.execute("SELECT value FROM telemetry_samples WHERE metric_id=%s", (metric.metric_id,)).fetchone()
            if existing and float(existing["value"]) == metric.value:
                duplicates += 1
            else:
                rejected += 1
                if len(rejected_details) < 20:
                    rejected_details.append(f"CONFLICTING_DUPLICATE: {metric.metric} on {metric.service_id} at {metric.timestamp}")
    return {"producer": p.actor, "accepted": accepted, "duplicates": duplicates, "rejected": rejected,
            "problems": rejected_details}


@router.get("/api/telemetry/metrics", tags=["telemetry"], summary="Read persisted telemetry samples")
def list_telemetry_metrics(service_id: str | None = None, metric: str | None = None,
                           limit: int = Query(100, ge=1, le=10000),
                           p: Principal = Depends(perm("incident:read")), conn=Depends(get_conn)):
    clauses, args = [], []
    if service_id:
        clauses.append("service_id=%s"); args.append(service_id)
    if metric:
        clauses.append("metric=%s"); args.append(metric)
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    rows = conn.execute(
        "SELECT metric_id,service_id,metric,value,unit,observed_at,labels,source,received_at "
        f"FROM telemetry_samples{where} ORDER BY observed_at DESC, metric_id DESC LIMIT %s",
        (*args, limit),
    ).fetchall()
    items = [{**dict(row), "metric_id": str(row["metric_id"]),
              "observed_at": row["observed_at"].isoformat(), "received_at": row["received_at"].isoformat()}
             for row in rows]
    return {"items": items, "count": len(items)}


@router.get("/api/detection/status", tags=["telemetry"], summary="Live anomaly detector worker and durable episode state")
def detection_status(p: Principal = Depends(perm("incident:read")), conn=Depends(get_conn)):
    rows = conn.execute(
        "SELECT service_id,metric,active,last_status,last_evaluated_at,updated_at "
        "FROM live_detection_state ORDER BY active DESC,service_id,metric"
    ).fetchall()
    active = [dict(row) for row in rows if row["active"]]
    return {
        "enabled": os.environ.get("II_LIVE_DETECTION_ENABLED", "true").strip().lower() in {"1", "true", "yes", "on"},
        "interval_seconds": max(5.0, float(os.environ.get("II_LIVE_DETECTION_INTERVAL_S", "15"))),
        "series_count": len(rows),
        "active_episode_count": len(active),
        "active_episodes": [{"service_id": row["service_id"], "metric": row["metric"],
                             "last_status": row["last_status"],
                             "last_evaluated_at": row["last_evaluated_at"].isoformat() if row["last_evaluated_at"] else None}
                            for row in active],
        "last_evaluated_at": max((row["last_evaluated_at"] for row in rows if row["last_evaluated_at"]), default=None).isoformat()
                              if any(row["last_evaluated_at"] for row in rows) else None,
        "source_policy": "observed telemetry only; simulation excluded",
        "rca_enabled": os.environ.get("II_LIVE_RCA_ENABLED", "true").strip().lower() in {"1", "true", "yes", "on"},
        "rca_interval_seconds": max(5.0, float(os.environ.get("II_LIVE_RCA_INTERVAL_S", "15"))),
    }


@router.post("/api/ml/isolation-forest/train", tags=["ml"], summary="Train and persist the Isolation Forest model")
def isolation_forest_train(p: Principal = Depends(perm("incident:read")), conn=Depends(get_conn)):
    from ..detection.isolation_forest import train
    try:
        return train(conn)
    except RuntimeError as exc:
        from fastapi import HTTPException
        raise HTTPException(status_code=503, detail=str(exc))


@router.post("/api/ml/isolation-forest/detect", tags=["ml"], summary="Run inference with the persisted Isolation Forest model")
def isolation_forest_detect(p: Principal = Depends(perm("incident:read")), conn=Depends(get_conn)):
    from ..detection.isolation_forest import detect
    try:
        return detect(conn)
    except RuntimeError as exc:
        from fastapi import HTTPException
        raise HTTPException(status_code=503, detail=str(exc))


@router.post("/api/ml/isolation-forest/analyze", tags=["ml"], summary="Train and run backend Isolation Forest on persisted observed telemetry")
def isolation_forest_analyze(p: Principal = Depends(perm("incident:read")), conn=Depends(get_conn)):
    from ..detection.isolation_forest import analyze
    try:
        return analyze(conn)
    except RuntimeError as exc:
        from fastapi import HTTPException
        raise HTTPException(status_code=503, detail=str(exc))

@router.get("/api/ml/isolation-forest/status", tags=["ml"], summary="Isolation Forest availability and telemetry readiness")
def isolation_forest_status(p: Principal = Depends(perm("incident:read")), conn=Depends(get_conn)):
    count = conn.execute("SELECT count(*) AS n FROM telemetry_samples WHERE source <> 'simulation'").fetchone()["n"]
    try:
        import sklearn
        available = True
        version = sklearn.__version__
    except ImportError:
        available = False
        version = None
    from ..detection.isolation_forest import _model_dir, read_metadata, status_report
    metadata = read_metadata()
    model_path = _model_dir() / "isolation_forest.joblib"
    trained = bool(available and model_path.is_file() and metadata.get("model_trained"))
    quality_summary = status_report(conn)
    return {
        "available": available,
        "library": "scikit-learn",
        "version": version,
        "observed_samples": int(count),
        "minimum_samples": quality_summary["minimum_samples"],
        "data_quality": quality_summary["data_quality"],
        "validation_status": metadata.get("validation_status", "not_evaluated"),
        "evaluation_method": metadata.get("evaluation_method"),
        "evaluation_observations": metadata.get("evaluation_observations", 0),
        "hyperparameters": metadata.get("hyperparameters"),
        "evaluations": metadata.get("evaluations", {}),
        "limitations": metadata.get("limitations", []),
        "version_id": metadata.get("version"),
        "series_count": metadata.get("series_count", 0),
        "source_policy": "persisted telemetry; simulation excluded",
        "model_trained": trained,
        "model_artifact_exists": model_path.is_file(),
        "trained_at": metadata.get("trained_at"),
        "last_inference_at": metadata.get("last_inference_at"),
        "training_observations": metadata.get("training_observations", 0),
        "training_data_scope": metadata.get("training_data_scope"),
        "healthy_baseline_policy": metadata.get("healthy_baseline_policy", "approved durable windows only"),
        "healthy_baseline_provenance": metadata.get("healthy_baseline_provenance", []),
        "features": metadata.get("features", []),
        "model_directory": str(_model_dir()),
    }
