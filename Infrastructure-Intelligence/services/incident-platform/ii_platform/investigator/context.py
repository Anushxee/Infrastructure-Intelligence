"""Structured, CITABLE context for one incident, built only from durable data. Every fact has a stable ref a claim can cite:
event:<sequence> | anomaly:<id> | evidence:<id> | runbook:<runbook_id>/<step_id> | recovery:<sequence>.
Scenario ground truth is deliberately excluded: it is the answer key used only by the judge, so an investigator that saw it would not be investigating."""
from __future__ import annotations
from ..actions import runbooks as runbooks_mod
from ..incident import collab
from ..incident.recovery import recovery_state
from ..incident.service import get_incident
from ..memory import similar

HIDDEN_EVIDENCE_TYPES = {"scenario_ground_truth"}


def _latest(conn, iid, et):
    return conn.execute("SELECT sequence, payload FROM incident_events WHERE incident_id=%s AND event_type=%s ORDER BY sequence DESC LIMIT 1", (iid, et)).fetchone()


def build_context(conn, incident_id: str, *, with_similar: bool = False) -> dict:
    inc = get_incident(conn, incident_id)
    facts: dict[str, dict] = {}

    def add(ref, kind, text, **data):
        facts[ref] = {"ref": ref, "kind": kind, "text": text, "data": data}
        return ref

    created = conn.execute("SELECT sequence, payload FROM incident_events WHERE incident_id=%s AND event_type='INCIDENT_CREATED' ORDER BY sequence LIMIT 1", (incident_id,)).fetchone()
    refs = {"created": None, "anomalies": [], "evidence": [], "rca": None, "corr": None, "impact": None, "recovery": None, "checks": [], "actions": [], "similar": []}
    if created:
        refs["created"] = add(f"event:{created['sequence']}", "incident", f"Incident '{inc['title']}' is {inc['status']} with priority {inc['priority']}; affected services: {', '.join(inc['affected_services']) or 'none recorded'}.",
                              status=inc["status"], priority=inc["priority"], affected=list(inc["affected_services"]))
    for a in collab.list_anomalies(conn, incident_id):
        p = a["payload"] or {}
        refs["anomalies"].append(add(f"anomaly:{a['id']}", "anomaly", f"{a['service_id']}:{a['metric']} was anomalous ({a['severity']}): observed {p.get('observed_value')}, expected {p.get('expected_value')}.",
                                     service_id=a["service_id"], metric=a["metric"], severity=a["severity"]))
    for e in collab.list_evidence(conn, incident_id):
        if e["evidence_type"] in HIDDEN_EVIDENCE_TYPES:
            continue
        refs["evidence"].append(add(f"evidence:{e['id']}", "evidence", f"Evidence of type {e['evidence_type']} (provenance {e['provenance']}) from {e['source_ref']}.", evidence_type=e["evidence_type"], provenance=e["provenance"]))
    corr = _latest(conn, incident_id, "CORRELATION_RESULT")
    if corr:
        p = corr["payload"]
        refs["corr"] = add(f"event:{corr['sequence']}", "correlation", f"{p['alert_count_raw']} raw alerts were grouped into {p['alert_count_grouped']}; affected services {', '.join(p['affected_services'])}"
                           + ("; topology was STALE" if p.get("topology_stale") else "") + ".", affected=p["affected_services"], topology_stale=bool(p.get("topology_stale")))
    rca = _latest(conn, incident_id, "RCA_RESULT")
    rca_info = None
    if rca:
        p = rca["payload"]; top = p["hypotheses"][0] if p["hypotheses"] else None
        txt = (f"RCA ranks {p['primary_suspect']} as the primary suspect with confidence state {p['confidence_state']}." if p["primary_suspect"]
               else f"RCA could not establish a primary suspect (confidence state {p['confidence_state']}).")
        refs["rca"] = add(f"event:{rca['sequence']}", "rca", txt, primary_suspect=p["primary_suspect"], confidence_state=p["confidence_state"],
                          reasons=(top or {}).get("reasons", []), missing_evidence=p.get("missing_evidence", []), hypotheses=[{"entity_id": h["entity_id"], "score": h["score"]} for h in p["hypotheses"]],
                          evidence_refs=[(r["ref"] if isinstance(r, dict) else str(r)) for r in (top or {}).get("evidence_refs", [])])
        rca_info = facts[refs["rca"]]["data"]
    imp = _latest(conn, incident_id, "IMPACT_RESULT")
    if imp:
        p = imp["payload"]
        refs["impact"] = add(f"event:{imp['sequence']}", "impact", f"Impact analysis: priority {p['priority']}; {len(p['observed_impact'])} observed and {len(p['predicted_impact'])} predicted (NOT observed) impact item(s).",
                             observed=[o["description"] for o in p["observed_impact"]], predicted=[o["description"] for o in p["predicted_impact"]], priority=p["priority"])
    rec = recovery_state(conn, incident_id)
    if rec["latest"]:
        refs["recovery"] = add(f"recovery:{rec['latest']['sequence']}", "recovery", f"Recovery phase is {rec['phase']}; latest recovery evidence verified={rec['latest']['verified']}.", phase=rec["phase"], blocking=rec["blocking"])
    rb = runbooks_mod.runbooks_for_incident(conn, incident_id)
    for book in rb["runbooks"]:
        for st in book["steps"]:
            ref = add(f"runbook:{book['runbook_id']}/{st['step_id']}", "runbook", st["text"], runbook=book["title"], step_kind=st["kind"], match=book["match_reasons"], suggested_action=st["suggested_action"])
            (refs["actions"] if st["suggested_action"] and st["suggested_action"]["valid"] else refs["checks"]).append(ref)
    if with_similar:                                              # incident memory (derived, rebuildable cache); only computed for the question that needs it
        for m in similar(conn, incident_id)["matches"]:
            o = m["outcome"]
            refs["similar"].append(add(f"memory:{m['incident_id']}", "memory", f"Past incident '{m['title']}' ({m['incident_id'][:8]}) is similar (score {m['score']}): " + "; ".join(m["reasons"])
                                       + f". Its recorded outcome: status {o['status']}, recovery verified={o['recovery_verified']}"
                                       + (f", actions: {', '.join(a['action_type'] + ' [' + a['status'] + ']' for a in o['actions'])}" if o["actions"] else ", no actions recorded") + ".", score=m["score"]))
    return {"incident_id": incident_id, "status": inc["status"], "priority": inc["priority"], "facts": facts, "refs": refs, "rca": rca_info,
            "recovery": {"phase": rec["phase"], "can_resolve": rec["can_resolve"], "blocking": rec["blocking"]}}
