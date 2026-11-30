"""Measurements taken from the DURABLE record of one finished scenario run (never from the scenario's ground truth):
  * stage latencies (simulated clock): anomaly -> correlation -> RCA, and fault -> verified recovery
  * stream integrity of the incident's event log: gapless per-incident sequence, no duplicate event ids, and reconnect/catch-up consistency
    (reading the whole log, and reading it again in two pieces split at a cursor, must give exactly the same events in the same order)
These are properties of the DURABLE stream that WebSocket clients catch up from. WebSocket *push* delivery is not measured here (see docs/evaluation/README.md)."""
from __future__ import annotations

from datetime import datetime

from psycopg.types.json import Jsonb


def _sec(a, b):
    return None if a is None or b is None else round((b - a).total_seconds(), 3)


def stage_times(conn, incident_id: str) -> dict:
    rows = conn.execute("SELECT event_type, MIN(occurred_at) AS first FROM incident_events WHERE incident_id=%s GROUP BY event_type", (incident_id,)).fetchall()
    first = {r["event_type"]: r["first"] for r in rows}
    return {"anomaly_to_correlation_s": _sec(first.get("ANOMALY_DETECTED"), first.get("CORRELATION_RESULT")),
            "anomaly_to_rca_s": _sec(first.get("ANOMALY_DETECTED"), first.get("RCA_RESULT")),
            "anomaly_to_impact_s": _sec(first.get("ANOMALY_DETECTED"), first.get("IMPACT_RESULT"))}


def stream_integrity(conn, incident_id: str) -> dict:
    evs = conn.execute("SELECT event_id, sequence FROM incident_events WHERE incident_id=%s ORDER BY sequence", (incident_id,)).fetchall()
    seqs = [e["sequence"] for e in evs]
    last = conn.execute("SELECT last_sequence FROM incidents WHERE id=%s", (incident_id,)).fetchone()["last_sequence"]
    gapless = seqs == list(range(1, len(seqs) + 1)) and (not seqs or last == seqs[-1])
    dup = len(evs) - len({str(e["event_id"]) for e in evs})
    mid = seqs[len(seqs) // 2] if seqs else 0
    head = [r["sequence"] for r in conn.execute("SELECT sequence FROM incident_events WHERE incident_id=%s AND sequence<=%s ORDER BY sequence", (incident_id, mid)).fetchall()]
    tail = [r["sequence"] for r in conn.execute("SELECT sequence FROM incident_events WHERE incident_id=%s AND sequence>%s ORDER BY sequence", (incident_id, mid)).fetchall()]
    catchup = head + tail == seqs
    return {"events": len(seqs), "gapless_sequence": gapless, "duplicate_event_ids": dup, "catchup_consistent": catchup, "catchup_cursor": mid}


def record(conn, run_id: str, incident_id: str, *, fault_start: str | None, recovered_at: str | None) -> dict:
    """Attach the probes to the run's evaluation row (idempotent: it overwrites its own keys)."""
    st, sm = stage_times(conn, incident_id), stream_integrity(conn, incident_id)
    rec = None
    if fault_start and recovered_at:
        rec = _sec(datetime.fromisoformat(fault_start.replace("Z", "+00:00")), datetime.fromisoformat(recovered_at.replace("Z", "+00:00")))
    conn.execute("UPDATE evaluations SET correlation_seconds=%s, rca_seconds=%s, recovery_seconds=%s, metrics = COALESCE(metrics,'{}'::jsonb) || %s WHERE scenario_run_id=%s",
                 (st["anomaly_to_correlation_s"], st["anomaly_to_rca_s"], rec, Jsonb({"stage_times": st, "stream": sm}), run_id))
    return {"stage_times": st, "stream": sm, "recovery_seconds": rec}
