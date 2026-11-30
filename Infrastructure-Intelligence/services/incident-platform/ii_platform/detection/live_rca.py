"""Live correlation and evidence-grounded RCA for incidents created from observed telemetry.

This worker deliberately does not turn the design-time service catalog into observed topology.
Until a fresh discovered topology snapshot is available, correlation and RCA explicitly mark
 topology unavailable. The deterministic RCA engine then lowers confidence accordingly.
"""
from __future__ import annotations

import asyncio
import logging
import os
import json
from pathlib import Path
from datetime import datetime, timezone

from ii_intel.correlation.engine import Correlator
from ii_intel.correlation.events import build_correlation_event
from ii_intel.evidence import Evidence, EvidenceGraph
from ii_intel.evidence.builders import from_anomaly, from_topology_edge
from ii_intel.topology.normalizer import normalize_snapshot, NormalizationError
from ii_intel.topology.graph import TopologyGraph
from ii_intel.rca.pipeline import rca_and_emit


LOG = logging.getLogger("ii_platform.live_rca")
RCA_LOCK_KEY = 0x4949524341574F52  # "IIRCAWOR"
TERMINAL = ("RESOLVED", "FALSE_POSITIVE")


def _evidence_from_row(row) -> Evidence:
    stored = dict(row["payload"] or {})
    summary = stored.pop("_summary", f"{row['evidence_type']} evidence {row['source_ref']}")
    observed_at = stored.pop("_observed_at", None)
    confidence = stored.pop("_confidence", None)
    if not observed_at:
        raise ValueError(f"evidence {row['id']} has no observed timestamp")
    return Evidence(str(row["id"]), row["evidence_type"], row["source_ref"], row["provenance"],
                    summary, observed_at, stored, row["weight"], confidence)


def _latest_discovered_topology(now: datetime | None = None):
    """Load the newest real discovery-agent snapshot; never fall back to sample fixtures."""
    configured = os.environ.get("II_DISCOVERY_OUTPUT_DIR")
    if configured:
        directory = Path(configured)
    else:
        # Source-tree default for local development; Compose mounts this same directory.
        directory = Path(__file__).resolve().parents[4] / "agents" / "discovery-agent" / "agent" / "output"
    if not directory.is_dir():
        return None, {"available": False, "reason": "discovery_output_directory_unavailable"}
    try:
        files = sorted(directory.glob("topology_*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError as exc:
        return None, {"available": False, "reason": f"discovery_snapshot_listing_failed:{type(exc).__name__}"}
    if not files:
        return None, {"available": False, "reason": "no_discovery_snapshots"}
    # Use the newest file only. A malformed newest snapshot is not silently replaced by stale data.
    path = files[0]
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        snapshot = normalize_snapshot(raw)
        ttl = max(30, int(os.environ.get("II_TOPOLOGY_MAX_AGE_S", "300")))
        graph = TopologyGraph(edge_ttl_seconds=ttl)
        graph.update(snapshot)
        current = now or datetime.now(timezone.utc)
        stale = graph.is_stale(current.isoformat().replace("+00:00", "Z"), ttl)
    except Exception as exc:
        return None, {"available": False, "reason": f"latest_snapshot_invalid:{type(exc).__name__}", "path": str(path)}
    return graph, {"available": bool(graph.services) and not stale, "stale": stale,
                   "snapshot_id": snapshot.snapshot_id, "captured_at": snapshot.captured_at,
                   "service_count": len(graph.services), "edge_count": len(graph.edges),
                   "path": str(path), "max_age_seconds": ttl}


def build_live_correlation(anomaly_payloads: list[dict], incident_candidate_id: str, topology: TopologyGraph | None = None) -> dict:
    """Correlate observed anomaly symptoms against a fresh discovered topology snapshot."""
    if any(payload.get("provenance") != "observed" for payload in anomaly_payloads):
        raise ValueError("live RCA accepts observed anomaly provenance only")
    correlator = Correlator(topology=topology)
    for payload in sorted(anomaly_payloads, key=lambda p: (p["window_end"], p["anomaly_id"])):
        update = correlator.add_anomaly(payload)
    if not anomaly_payloads:
        raise ValueError("cannot correlate an incident without anomaly observations")
    result = correlator.result(update.candidate_id)
    result["incident_candidate_id"] = incident_candidate_id
    if topology is None:
        result["topology_available"] = False
        result["topology_stale"] = False
    return result


def build_live_evidence_graph(rows: list[dict], anomaly_payloads: list[dict], topology: TopologyGraph | None = None) -> EvidenceGraph:
    graph = EvidenceGraph()
    for row in rows:
        # Stage 29's observed metric/anomaly evidence uses the shared deterministic evidence
        # identity. Other legacy platform projections (for example topology-edge rows) may
        # use platform-local IDs and are intentionally not promoted into this live RCA graph.
        if row["evidence_type"] not in {"metric", "anomaly"}:
            continue
        try:
            graph.add(_evidence_from_row(row))
        except (TypeError, ValueError):
            # Malformed or non-canonical stored evidence is omitted, never guessed/repaired.
            continue
    # A validated anomaly payload is itself a first-class evidence item. This fallback also
    # repairs older incidents whose anomaly evidence row was not projected at detection time.
    for payload in anomaly_payloads:
        anomaly_evidence = from_anomaly(payload)
        if graph.get(anomaly_evidence.evidence_id) is None:
            graph.add(anomaly_evidence)
    if topology is not None:
        for edge in topology.edges.values():
            if edge.status.value != "ACTIVE":
                continue
            edge_payload = {"edge_id": edge.edge_id, "source": edge.source, "target": edge.target,
                           "remote_port": edge.remote_port, "status": edge.status.value,
                           "last_seen_at": edge.last_seen_at,
                           "last_observed_connections": edge.last_observed_connections}
            evidence = from_topology_edge(edge_payload, provenance="observed")
            if graph.get(evidence.evidence_id) is None:
                graph.add(evidence)
    return graph


def process_live_rca_tick(conn, *, limit: int = 25) -> dict:
    """Correlate and RCA pending observed-anomaly incidents; idempotent across workers/restarts."""
    from ..ingestion import ingest_event
    stats = {"locked": False, "incidents_seen": 0, "correlations_emitted": 0,
             "rca_emitted": 0, "skipped": 0, "errors": []}
    lock = conn.execute("SELECT pg_try_advisory_lock(%s) AS acquired", (RCA_LOCK_KEY,)).fetchone()
    if not lock["acquired"]:
        return stats
    stats["locked"] = True
    try:
        topology, topology_meta = _latest_discovered_topology()
        stats["topology"] = topology_meta
        incidents = conn.execute(
            "SELECT i.id,i.correlation_key FROM incidents i "
            "WHERE i.status NOT IN ('RESOLVED','FALSE_POSITIVE') "
            "AND EXISTS (SELECT 1 FROM incident_events a WHERE a.incident_id=i.id AND a.event_type='ANOMALY_DETECTED' AND a.payload->>'provenance'='observed') "
            "AND NOT EXISTS (SELECT 1 FROM incident_events r WHERE r.incident_id=i.id AND r.event_type='RCA_RESULT') "
            "ORDER BY i.created_at,i.id LIMIT %s", (limit,),
        ).fetchall()
        for incident in incidents:
            iid, candidate = str(incident["id"]), str(incident["correlation_key"])
            stats["incidents_seen"] += 1
            try:
                # Re-check the timeline before each side effect; retries after a partial worker
                # failure are safe because correlation/evidence/RCA event IDs are deterministic.
                events = conn.execute(
                    "SELECT payload FROM incident_events WHERE incident_id=%s AND event_type='ANOMALY_DETECTED' "
                    "ORDER BY occurred_at,event_id", (iid,),
                ).fetchall()
                payloads = [dict(row["payload"]) for row in events if dict(row["payload"]).get("provenance") == "observed"]
                if not payloads:
                    stats["skipped"] += 1
                    continue
                latest_corr = conn.execute(
                    "SELECT event_id FROM incident_events WHERE incident_id=%s AND event_type='CORRELATION_RESULT' "
                    "ORDER BY sequence DESC LIMIT 1", (iid,),
                ).fetchone()
                correlation = build_live_correlation(payloads, candidate, topology)
                if not latest_corr:
                    correlation_event = build_correlation_event(correlation)
                    correlation_event["incident_id"] = iid
                    correlation_outcome = ingest_event(conn, correlation_event)
                    if correlation_outcome.status not in {"ATTACHED", "DUPLICATE"}:
                        raise RuntimeError(f"correlation ingestion returned {correlation_outcome.status}")
                    stats["correlations_emitted"] += 1

                evidence_rows = conn.execute(
                    "SELECT id,evidence_type,source_ref,weight,payload,provenance FROM evidence WHERE incident_id=%s",
                    (iid,),
                ).fetchall()
                graph = build_live_evidence_graph(evidence_rows, payloads, topology if correlation.get("topology_available") else None)
                result, outgoing = rca_and_emit(graph, correlation, incident_id=iid)
                for envelope in outgoing:
                    outcome = ingest_event(conn, envelope)
                    if outcome.status not in {"ATTACHED", "DUPLICATE"}:
                        raise RuntimeError(f"{envelope['event_type']} ingestion returned {outcome.status}")
                stats["rca_emitted"] += 1
                LOG.info("live RCA completed incident=%s confidence=%s suspect=%s evidence=%d",
                         iid, result.payload["confidence_state"], result.payload["primary_suspect"], len(graph))
            except Exception as exc:
                # Do not abort other incidents. No unsupported result is forced through ingestion.
                stats["errors"].append({"incident_id": iid, "error": f"{type(exc).__name__}: {exc}"})
                LOG.exception("live correlation/RCA failed for incident %s", iid)
        return stats
    finally:
        conn.execute("SELECT pg_advisory_unlock(%s)", (RCA_LOCK_KEY,))


async def live_rca_loop(app) -> None:
    interval = max(5.0, float(os.getenv("II_LIVE_RCA_INTERVAL_S", "15")))
    LOG.info("live correlation/RCA worker enabled; interval=%.1fs", interval)
    while True:
        try:
            result = await asyncio.to_thread(_run_tick, app.state.pool)
            if result.get("rca_emitted") or result.get("errors"):
                LOG.info("live RCA tick: %s", result)
        except asyncio.CancelledError:
            raise
        except Exception:
            LOG.exception("live correlation/RCA tick failed")
        await asyncio.sleep(interval)


def _run_tick(pool) -> dict:
    with pool.connection() as conn:
        return process_live_rca_tick(conn)
