from __future__ import annotations
from psycopg.types.json import Jsonb

from ..incident.service import get_incident
from .similarity import MIN_SCORE, score


def signature_of(conn, iid: str) -> tuple[dict, dict, int]:
    inc = get_incident(conn, iid)
    an = conn.execute("SELECT service_id, metric, observed_at FROM anomalies WHERE incident_id=%s ORDER BY observed_at, service_id, metric", (iid,)).fetchall()
    chain: list[str] = []
    for a in an:
        if a["service_id"] not in chain:
            chain.append(a["service_id"])
    corr = conn.execute("SELECT payload FROM incident_events WHERE incident_id=%s AND event_type='CORRELATION_RESULT' ORDER BY sequence DESC LIMIT 1", (iid,)).fetchone()
    edges = sorted({f"{e['source']}->{e['target']}" for e in (corr["payload"].get("evidence_edges", []) if corr else [])})
    rca = conn.execute("SELECT payload FROM incident_events WHERE incident_id=%s AND event_type='RCA_RESULT' ORDER BY sequence DESC LIMIT 1", (iid,)).fetchone()
    sig = {"suspect": inc["primary_suspect"], "confidence_state": rca["payload"]["confidence_state"] if rca else None, "affected_services": sorted(set(inc["affected_services"])),
           "metric_names": sorted({a["metric"] for a in an}), "metrics": sorted({f"{a['service_id']}:{a['metric']}" for a in an}), "chain": chain, "edges": edges, "priority": inc["priority"],
           "topology_stale": bool(corr and corr["payload"].get("topology_stale"))}
    acts = conn.execute("SELECT action_type, status FROM actions WHERE incident_id=%s ORDER BY requested_at, id", (iid,)).fetchall()
    rec = conn.execute("SELECT payload FROM incident_events WHERE incident_id=%s AND event_type='RECOVERY_EVIDENCE' ORDER BY sequence DESC LIMIT 1", (iid,)).fetchone()
    end = inc.get("resolved_at")
    out = {"status": inc["status"], "resolved": inc["status"] == "RESOLVED", "recovery_verified": bool(rec and rec["payload"]["verified"]),
           "actions": [{"action_type": a["action_type"], "status": a["status"]} for a in acts],
           "duration_minutes": round((end - inc["detected_at"]).total_seconds() / 60, 1) if end else None, "title": inc["title"]}
    return sig, out, inc["last_sequence"]


def refresh(conn, iid: str) -> None:
    sig, out, seq = signature_of(conn, iid)
    conn.execute("INSERT INTO incident_memory(incident_id, signature, outcome, source_sequence) VALUES (%s,%s,%s,%s) ON CONFLICT (incident_id) DO UPDATE "
                 "SET signature=EXCLUDED.signature, outcome=EXCLUDED.outcome, source_sequence=EXCLUDED.source_sequence, updated_at=now()", (iid, Jsonb(sig), Jsonb(out), seq))


def _refresh_stale(conn) -> None:
    for r in conn.execute("SELECT i.id FROM incidents i LEFT JOIN incident_memory m ON m.incident_id=i.id WHERE m.incident_id IS NULL OR m.source_sequence <> i.last_sequence").fetchall():
        refresh(conn, str(r["id"]))


def rank(scored: list[dict]) -> list[dict]:
    """Best score first; ties broken by earlier detection, then id - so the order is fully deterministic."""
    return sorted(scored, key=lambda x: (-x["score"], x["detected_at"], x["incident_id"]))


def similar(conn, iid: str, *, limit: int = 5, min_score: float = MIN_SCORE) -> dict:
    get_incident(conn, iid)
    _refresh_stale(conn)
    cur = conn.execute("SELECT signature FROM incident_memory WHERE incident_id=%s", (iid,)).fetchone()["signature"]
    rows = conn.execute("SELECT m.incident_id, m.signature, m.outcome, i.detected_at FROM incident_memory m JOIN incidents i ON i.id=m.incident_id WHERE m.incident_id <> %s", (iid,)).fetchall()
    scored = []
    for r in rows:
        s = score(cur, r["signature"])
        if s["score"] >= min_score:
            scored.append({"incident_id": str(r["incident_id"]), "title": r["outcome"]["title"], "detected_at": r["detected_at"].strftime("%Y-%m-%dT%H:%M:%SZ"), **s,
                           "signature": r["signature"], "outcome": r["outcome"]})
    scored = rank(scored)
    return {"incident_id": iid, "current_signature": cur, "min_score": min_score, "candidates_considered": len(rows), "matches": scored[:limit],
            "note": "Similarity compares structured facts (suspect, dependency edges, anomalous metrics, affected services, propagation order). Matches below the threshold are not shown."}
