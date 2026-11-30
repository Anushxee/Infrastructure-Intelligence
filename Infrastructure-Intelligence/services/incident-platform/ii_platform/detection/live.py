"""Durable live anomaly detection over persisted, observed telemetry.

The worker evaluates only observed sources (never simulation), keeps detector episode
state in PostgreSQL, and emits the existing ANOMALY_DETECTED contract through the
same ingestion path used by other producers. Missing data is not classified as normal.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
from datetime import datetime, timedelta, timezone

from ii_intel.anomaly.base import Baseline
from ii_intel.anomaly.events import build_event
from ii_intel.anomaly.zscore import ZScoreDetector
from ii_intel.evidence.models import Evidence, make_evidence_id
from ii_intel.telemetry.evidence import metric_to_evidence
from ii_intel.telemetry.models import Metric
from ii_intel.rca.pipeline import build_evidence_event


LOG = logging.getLogger("ii_platform.live_detection")
DETECTABLE_METRICS = ("http_5xx_rate", "error_rate", "connection_error_rate", "cpu_percent", "memory_percent", "request_latency_ms")
ADVISORY_LOCK_KEY = 0x4949444554454354  # "IIDETECT"
DEFAULT_INTERVAL_S = 15.0


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_ts(value: str | datetime) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def series_hash(service_id: str, metric: str, labels: dict, source: str) -> str:
    canonical = json.dumps([service_id, metric, labels, source], sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode()).hexdigest()


def evaluate_points(points: list[Metric], now: str, *, active_baseline: dict | None = None,
                    detector: ZScoreDetector | None = None) -> tuple[str, Baseline | None, object | None, str]:
    """Pure per-series decision function; deterministic for a fixed point set and clock."""
    detector = detector or ZScoreDetector()
    current = _parse_ts(now)
    eval_start = current - timedelta(seconds=detector.cfg["eval_window_s"])
    ref_start = eval_start - timedelta(seconds=detector.cfg["baseline_window_s"])
    reference = [p for p in points if ref_start <= _parse_ts(p.timestamp) < eval_start]
    window = [p for p in points if eval_start <= _parse_ts(p.timestamp) <= current]
    if active_baseline is not None:
        baseline = Baseline(**active_baseline)
        if not window:
            return "NO_DATA", baseline, None, "active episode; no current samples (not recovery)"
        if detector.clear_check(window, baseline):
            return "RECOVERED", None, None, "clear confirmations satisfied against frozen baseline"
        return "ONGOING", baseline, None, "active episode continues against frozen baseline"
    result = detector.evaluate(reference, window, now, window_start=_iso(eval_start),
                               series_key=(points[0].service_id, points[0].metric,
                                           tuple(sorted(points[0].labels.items())), points[0].source) if points else ())
    return result.status, result.baseline, result.anomaly, result.detail


def anomaly_to_evidence(anomaly, metric_evidence_refs: list[str]) -> Evidence:
    """Build a deterministic anomaly evidence item with references to its exact metric evidence."""
    return Evidence(
        evidence_id=make_evidence_id("anomaly", anomaly.anomaly_id, anomaly.window_end),
        evidence_type="anomaly", source_ref=anomaly.anomaly_id, provenance=anomaly.provenance,
        summary=f"{anomaly.metric} anomaly on {anomaly.service_id}: {anomaly.observed_value:g} vs baseline {anomaly.expected_value:g}",
        observed_at=anomaly.window_end,
        payload={"service_id": anomaly.service_id, "metric": anomaly.metric, "deviation": anomaly.deviation,
                 "observed_value": anomaly.observed_value, "expected_value": anomaly.expected_value,
                 "metric_evidence_refs": sorted(set(metric_evidence_refs))},
    )


def _insert_incident_evidence(conn, incident_id: str, correlation_id: str, anomaly, points_by_id: dict[str, Metric]) -> int:
    """Attach exact observed samples supporting the anomaly to the incident timeline."""
    from ..ingestion import ingest_event
    inserted = 0
    for metric_id in anomaly.evidence_refs:
        metric = points_by_id.get(metric_id)
        if metric is None:
            continue
        evidence = Evidence.from_dict(metric_to_evidence(metric))
        envelope = build_evidence_event(evidence, incident_id=incident_id, correlation_id=correlation_id,
                                        occurred_at=metric.timestamp)
        outcome = ingest_event(conn, envelope)
        inserted += 1 if outcome.status != "DUPLICATE" else 0
    metric_refs = [str(make_evidence_id("metric", metric_id, points_by_id[metric_id].timestamp))
                   for metric_id in anomaly.evidence_refs if metric_id in points_by_id]
    anomaly_evidence = anomaly_to_evidence(anomaly, metric_refs)
    envelope = build_evidence_event(anomaly_evidence, incident_id=incident_id, correlation_id=correlation_id,
                                    occurred_at=anomaly.window_end)
    outcome = ingest_event(conn, envelope)
    inserted += 1 if outcome.status != "DUPLICATE" else 0
    return inserted


def process_detection_tick(conn, now: datetime | None = None, *, detector: ZScoreDetector | None = None) -> dict:
    """One durable detector pass. A transaction-scoped advisory lock prevents duplicate workers."""
    detector = detector or ZScoreDetector()
    now = now or datetime.now(timezone.utc)
    now_s = _iso(now)
    lower = now - timedelta(seconds=detector.cfg["baseline_window_s"] + detector.cfg["eval_window_s"] + 120)
    stats = {"locked": False, "series": 0, "anomalies": 0, "recovered": 0, "ongoing": 0,
             "insufficient_baseline": 0, "no_data": 0, "incidents": []}
    with conn.transaction():
        lock = conn.execute("SELECT pg_try_advisory_xact_lock(%s) AS acquired", (ADVISORY_LOCK_KEY,)).fetchone()
        if not lock["acquired"]:
            return stats
        stats["locked"] = True
        rows = conn.execute(
            "SELECT metric_id,service_id,metric,value,unit,observed_at,labels,source "
            "FROM telemetry_samples WHERE observed_at >= %s AND observed_at <= %s "
            "AND metric = ANY(%s) AND source IN ('application','infrastructure','probe','derived') "
            "ORDER BY service_id,metric,observed_at,metric_id",
            (lower, now, list(DETECTABLE_METRICS)),
        ).fetchall()
        grouped: dict[tuple, list[Metric]] = {}
        for row in rows:
            labels = dict(row["labels"] or {})
            key = (row["service_id"], row["metric"], tuple(sorted(labels.items())), row["source"])
            point = Metric(str(row["metric_id"]), row["service_id"], row["metric"], float(row["value"]),
                           row["unit"], _iso(row["observed_at"]), labels, row["source"])
            grouped.setdefault(key, []).append(point)

        seen_hashes: set[str] = set()
        for key, points in grouped.items():
            service_id, metric, label_items, source = key
            labels = dict(label_items)
            key_hash = series_hash(service_id, metric, labels, source)
            seen_hashes.add(key_hash)
            conn.execute(
                "INSERT INTO live_detection_state(series_hash,service_id,metric,labels,source) "
                "VALUES (%s,%s,%s,%s,%s) ON CONFLICT(series_hash) DO NOTHING",
                (key_hash, service_id, metric, json.dumps(labels), source),
            )
            state = conn.execute("SELECT * FROM live_detection_state WHERE series_hash=%s FOR UPDATE", (key_hash,)).fetchone()
            if state["last_evaluated_at"] and _parse_ts(state["last_evaluated_at"]) >= now:
                continue
            baseline_json = state["baseline"] if state["active"] else None
            status, baseline, anomaly, _detail = evaluate_points(points, now_s, active_baseline=baseline_json, detector=detector)
            if status == "ANOMALY" and anomaly is not None:
                from ..ingestion import ingest_event
                envelope = build_event(anomaly)
                outcome = ingest_event(conn, envelope)
                incident_id = outcome.incident_id
                if incident_id:
                    point_map = {p.metric_id: p for p in points}
                    _insert_incident_evidence(conn, incident_id, envelope["correlation_id"], anomaly, point_map)
                    stats["incidents"].append({"incident_id": incident_id, "service_id": service_id,
                                               "metric": metric, "severity": anomaly.severity,
                                               "outcome": outcome.status})
                conn.execute(
                    "UPDATE live_detection_state SET active=true,baseline=%s,active_anomaly_id=%s,episode_start=%s,"
                    "last_evaluated_at=%s,last_status='ANOMALY',updated_at=now() WHERE series_hash=%s",
                    (json.dumps(_baseline_dict(baseline)), anomaly.anomaly_id, _parse_ts(anomaly.window_start), now, key_hash),
                )
                stats["anomalies"] += 1
            elif status == "RECOVERED":
                conn.execute(
                    "UPDATE live_detection_state SET active=false,baseline=NULL,active_anomaly_id=NULL,episode_start=NULL,"
                    "last_evaluated_at=%s,last_status='RECOVERED',updated_at=now() WHERE series_hash=%s",
                    (now, key_hash),
                )
                stats["recovered"] += 1
            else:
                conn.execute(
                    "UPDATE live_detection_state SET last_evaluated_at=%s,last_status=%s,updated_at=now() WHERE series_hash=%s",
                    (now, status, key_hash),
                )
                if status == "ONGOING":
                    stats["ongoing"] += 1
                elif status == "INSUFFICIENT_BASELINE":
                    stats["insufficient_baseline"] += 1
                elif status == "NO_DATA":
                    stats["no_data"] += 1
            stats["series"] += 1

        # An active series that has fallen out of the observation query is stale/missing,
        # never recovered. Keep the episode open and expose NO_DATA in the status API.
        active_rows = conn.execute("SELECT series_hash FROM live_detection_state WHERE active=true").fetchall()
        for active_row in active_rows:
            if active_row["series_hash"] not in seen_hashes:
                conn.execute(
                    "UPDATE live_detection_state SET last_evaluated_at=%s,last_status='NO_DATA',updated_at=now() "
                    "WHERE series_hash=%s",
                    (now, active_row["series_hash"]),
                )
                stats["no_data"] += 1
    return stats


async def detection_loop(app) -> None:
    interval = max(5.0, float(os.getenv("II_LIVE_DETECTION_INTERVAL_S", str(DEFAULT_INTERVAL_S))))
    LOG.info("live telemetry detection worker enabled; interval=%.1fs", interval)
    while True:
        try:
            result = await asyncio.to_thread(_run_tick, app.state.pool)
            if result.get("locked") and (result["anomalies"] or result["recovered"]):
                LOG.info("live detection tick: %s", result)
        except asyncio.CancelledError:
            raise
        except Exception:
            LOG.exception("live telemetry detection tick failed")
        await asyncio.sleep(interval)


def _run_tick(pool) -> dict:
    with pool.connection() as conn:
        return process_detection_tick(conn)
