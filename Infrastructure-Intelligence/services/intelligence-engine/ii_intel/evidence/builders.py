"""Typed Evidence builders. Each builder takes the SOURCE object/fields and derives summary + payload itself.
None of them accepts a caller-written summary, so an evidence summary can never assert more than its payload holds."""
from __future__ import annotations

from ..telemetry.models import Metric
from .models import Evidence, make_evidence_id


def _ev(t, ref, prov, at, summary, payload, weight=None, confidence=None) -> Evidence:
    return Evidence(make_evidence_id(t, ref, at), t, ref, prov, summary, at, payload, weight, confidence)


def from_metric(m: Metric) -> Evidence:
    return _ev("metric", m.metric_id, m.provenance, m.timestamp,
               f"{m.metric} = {m.value:g} {m.unit} on {m.service_id} at {m.timestamp} (source: {m.source})", m.to_dict())


def from_anomaly(payload: dict) -> Evidence:
    """payload = a validated ANOMALY_DETECTED payload."""
    p = payload
    return _ev("anomaly", p["anomaly_id"], p["provenance"], p["window_end"],
               f"{p['metric']} on {p['service_id']} deviated {p['deviation']:+.2f} sigma "
               f"(observed {p['observed_value']:g}, expected {p['expected_value']:g}; detector {p['detector']}, severity {p['severity']})",
               {"service_id": p["service_id"], "metric": p["metric"], "deviation": p["deviation"], "severity": p["severity"],
                "observed_value": p["observed_value"], "expected_value": p["expected_value"],
                "metric_evidence_refs": list(p.get("evidence_refs", []))},
               confidence=p.get("confidence"))


def from_topology_edge(edge: dict, provenance: str = "observed") -> Evidence:
    """edge = TopologyEdge.to_dict() or a TrackedEdge-like dict with status."""
    status = edge.get("status", "ACTIVE")
    return _ev("topology_edge", edge["edge_id"], provenance, edge.get("observed_at") or edge["last_seen_at"],
               f"{edge['source']} -> {edge['target']}:{edge['remote_port']} is {status}"
               f" ({edge.get('observed_connections', edge.get('last_observed_connections', 0))} connections)",
               {"source": edge["source"], "target": edge["target"], "remote_port": edge["remote_port"], "status": status,
                "observed_connections": edge.get("observed_connections", edge.get("last_observed_connections", 0))})


def from_topology_change(kind: str, subject: str, at: str, reason: str, provenance: str = "observed") -> Evidence:
    """kind/subject/at/reason come from a GraphEvent. Only evidence-backed changes are accepted."""
    if kind not in {"SERVICE_APPEARED", "SERVICE_DISAPPEARED", "SERVICE_RETURNED", "EDGE_DISCOVERED", "EDGE_BROKEN", "EDGE_RESTORED"}:
        raise ValueError(f"{kind} is not an evidence-backed topology change")
    services = sorted(set(subject.split(":")[0].split("->"))) if "->" in subject else [subject]
    return _ev("topology_change", f"{kind}|{subject}", provenance, at, f"{kind} {subject}: {reason}",
               {"kind": kind, "subject": subject, "services": services, "reason": reason})


def from_change_event(c: dict) -> Evidence:
    """c = a validated ChangeEvent (shared/contracts/evidence/change_event.schema.json)."""
    return _ev("change_event", c["change_id"], c["provenance"], c["occurred_at"],
               f"{c['kind']} on {c['service_id']} by {c['actor']}",
               {"service_id": c["service_id"], "kind": c["kind"], "actor": c["actor"], "details": c["details"]})


def from_recovery_observation(subject: str, verified: bool, at: str, observation_ref: str, provenance: str = "observed") -> Evidence:
    return _ev("recovery_observation", observation_ref, provenance, at,
               f"{subject} {'recovery verified' if verified else 'not recovered'} at {at}",
               {"subject": subject, "verified": bool(verified), "services": [subject.split("->")[0]] if "->" in subject else [subject]})


def from_scenario_ground_truth(run_id: str, service_id: str, fault: str, at: str) -> Evidence:
    """Experiment labels. Always 'simulated' and tagged evaluation_context: RCA must never use it as a cause signal."""
    return _ev("scenario_ground_truth", f"{run_id}|{service_id}|{fault}", "simulated", at,
               f"scenario {run_id} injected {fault} on {service_id}",
               {"run_id": run_id, "service_id": service_id, "fault": fault, "use": "evaluation_context"})


def from_historical_incident(incident_id: str, services: list[str], resolved_at: str, similarity: float | None = None) -> Evidence:
    return _ev("historical_incident", incident_id, "observed", resolved_at,
               f"historical incident {incident_id} involving {', '.join(sorted(services))}",
               {"incident_id": incident_id, "services": sorted(services)}, confidence=similarity)


def from_log(service_id: str, at: str, level: str, code: str, count: int, log_ref: str, provenance: str = "observed") -> Evidence:
    return _ev("log", log_ref, provenance, at, f"{count}x {level} {code} on {service_id}",
               {"service_id": service_id, "level": level, "code": code, "count": count})


def from_trace_span(service_id: str, at: str, trace_id: str, span_id: str, name: str, status: str, duration_ms: float,
                    peer: str | None = None, provenance: str = "observed") -> Evidence:
    p = {"service_id": service_id, "trace_id": trace_id, "span_id": span_id, "name": name, "status": status, "duration_ms": duration_ms}
    if peer:
        p["subject_service"] = peer
    return _ev("trace", f"{trace_id}:{span_id}", provenance, at, f"span {name} on {service_id} {status} in {duration_ms:g} ms", p)
