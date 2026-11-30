"""EventEnvelope ingestion (Member 2 playbook Day 4).

Order of operations (each step is durable before the next matters):
  1. validate envelope + payload against the frozen shared contracts      -> invalid: persisted as REJECTED, raises EventRejected
  2. reject unsupported schema_version
  3. persist the RAW event in raw_events (idempotency anchor = event_id)   -> already PROCESSED: DUPLICATE (no side effects)
     (a previously REJECTED record never had any effect, so a corrected resubmission with the same event_id REPLACES it:
      rejection must not poison a deterministic event_id)
  4. process (ANOMALY_DETECTED creates/attaches an incident) - all in ONE transaction with step 3
  5. return the COMMITTED incident events so callers may broadcast AFTER commit (never before)
"""
from __future__ import annotations
import uuid
from dataclasses import dataclass, field

import psycopg
from psycopg.types.json import Jsonb

from ii_shared import contracts, impact_rules, rca_rules
from .incident import service as svc
from .incident.priority import provisional_priority

SUPPORTED_SCHEMA_VERSIONS = {1}


class EventRejected(svc.PlatformError):
    code = "EVENT_REJECTED"


class _SemanticReject(Exception):
    """Raised inside the ingest transaction; ingest_event rolls back, then records the rejection (raw_events REJECTED + audit)."""
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


class IdempotencyConflict(svc.PlatformError):
    code = "IDEMPOTENCY_CONFLICT"


@dataclass
class IngestOutcome:
    status: str                                   # CREATED | ATTACHED | DUPLICATE | DUPLICATE_ANOMALY | STORED
    event_id: str
    incident_id: str | None = None
    committed_events: list[dict] = field(default_factory=list)
    detail: str = ""


def _is_uuid(v) -> bool:
    try:
        uuid.UUID(str(v)); return True
    except ValueError:
        return False


def _reject(conn, envelope: dict, code: str, message: str) -> None:
    """Persist what we can about a rejected event (only if it carries a usable event_id), then raise."""
    if isinstance(envelope, dict) and _is_uuid(envelope.get("event_id")) and _is_uuid(envelope.get("correlation_id")):
        conn.execute("INSERT INTO raw_events(event_id,event_type,producer,schema_version,correlation_id,occurred_at,envelope,status,error) "
                     "VALUES (%s,%s,%s,%s,%s,now(),%s,'REJECTED',%s) ON CONFLICT (event_id) DO NOTHING",
                     (envelope["event_id"], str(envelope.get("event_type"))[:80], str(envelope.get("producer", "unknown")),
                      envelope.get("schema_version") if isinstance(envelope.get("schema_version"), int) else 0, envelope["correlation_id"], Jsonb(envelope), f"{code}: {message}"[:2000]))
    svc.audit(conn, str((envelope or {}).get("producer", "unknown")) if isinstance(envelope, dict) else "unknown", "INGEST_EVENT", "REJECTED",
              target=str((envelope or {}).get("event_id")) if isinstance(envelope, dict) else None, details={"code": code, "message": message[:500]})
    raise EventRejected(message, code=code)


def ingest_event(conn, envelope: dict) -> IngestOutcome:
    svc._need_autocommit(conn)
    try:
        contracts.validate_event(envelope)
    except contracts.ContractViolation as e:
        _reject(conn, envelope, "CONTRACT_VIOLATION", str(e))
    if envelope["schema_version"] not in SUPPORTED_SCHEMA_VERSIONS:
        _reject(conn, envelope, "UNSUPPORTED_SCHEMA_VERSION", f"schema_version {envelope['schema_version']} not supported (supported: {sorted(SUPPORTED_SCHEMA_VERSIONS)})")

    eid = envelope["event_id"]
    for attempt in (1, 2):                                       # attempt 2 only after losing a race on the one-open-incident-per-correlation index
        try:
            with conn.transaction():
                inserted = conn.execute(
                    "INSERT INTO raw_events(event_id,event_type,producer,schema_version,correlation_id,occurred_at,envelope,status) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,'RECEIVED') ON CONFLICT (event_id) DO UPDATE SET event_type=EXCLUDED.event_type, producer=EXCLUDED.producer, "
                    "schema_version=EXCLUDED.schema_version, correlation_id=EXCLUDED.correlation_id, occurred_at=EXCLUDED.occurred_at, envelope=EXCLUDED.envelope, "
                    "status='RECEIVED', error=NULL, received_at=now() WHERE raw_events.status='REJECTED' RETURNING event_id",
                    (eid, envelope["event_type"], envelope["producer"], envelope["schema_version"], envelope["correlation_id"],
                     svc.parse_ts(envelope["occurred_at"]), Jsonb(envelope))).fetchone()
                if inserted is None:
                    return _duplicate(conn, envelope)
                outcome = _process(conn, envelope)
                conn.execute("UPDATE raw_events SET status='PROCESSED', incident_id=%s WHERE event_id=%s", (outcome.incident_id, eid))
                svc.audit(conn, envelope["producer"], "INGEST_EVENT", "OK", incident_id=outcome.incident_id, target=eid,
                          details={"event_type": envelope["event_type"], "outcome": outcome.status})
                return outcome
        except _SemanticReject as e:
            _reject(conn, envelope, e.code, str(e))              # after the rollback, so the rejection itself is durable
        except IdempotencyConflict:
            svc.audit(conn, envelope["producer"], "INGEST_EVENT", "CONFLICT", target=eid, details={"reason": "same event_id, different content"})
            raise
        except psycopg.errors.UniqueViolation as e:
            if attempt == 2 or "uq_incidents_open_correlation" not in str(e):
                raise
    raise AssertionError("unreachable")


def _duplicate(conn, envelope: dict) -> IngestOutcome:
    row = conn.execute("SELECT envelope, incident_id, status FROM raw_events WHERE event_id=%s", (envelope["event_id"],)).fetchone()
    if row["envelope"] != envelope:
        # NOT audited here: we are inside the transaction that is about to roll back. ingest_event audits it AFTER the rollback.
        raise IdempotencyConflict(f"event_id {envelope['event_id']} was already received with different content")
    svc.audit(conn, envelope["producer"], "INGEST_EVENT", "DUPLICATE", incident_id=row["incident_id"], target=envelope["event_id"])
    return IngestOutcome("DUPLICATE", envelope["event_id"], row["incident_id"] and str(row["incident_id"]), [], "event already processed; no side effects")


def _process(conn, envelope: dict) -> IngestOutcome:
    et = envelope["event_type"]
    if et == "ANOMALY_DETECTED":
        return _handle_anomaly(conn, envelope)
    if et == "CORRELATION_RESULT":
        return _handle_correlation(conn, envelope)
    if et == "EVIDENCE_ADDED":
        return _handle_evidence(conn, envelope)
    if et == "RCA_RESULT":
        return _handle_rca(conn, envelope)
    if et == "IMPACT_RESULT":
        return _handle_impact(conn, envelope)
    iid = envelope.get("incident_id")
    if iid:                                                      # any other event for a known incident joins its durable timeline
        ev = svc.append_event(conn, iid, event_type=et, payload=envelope["payload"], producer=envelope["producer"], correlation_id=envelope["correlation_id"],
                              occurred_at=envelope["occurred_at"], event_id=envelope["event_id"], schema_version=envelope["schema_version"])
        return IngestOutcome("ATTACHED", envelope["event_id"], iid, [ev], f"{et} appended to incident timeline")
    return IngestOutcome("STORED", envelope["event_id"], None, [], f"{et} persisted; no incident to attach to")


def _handle_anomaly(conn, envelope: dict) -> IngestOutcome:
    p, eid, corr = envelope["payload"], envelope["event_id"], envelope["correlation_id"]
    seen = conn.execute("SELECT incident_id FROM anomalies WHERE id=%s", (p["anomaly_id"],)).fetchone()
    if seen:                                                     # same anomaly re-sent under a NEW event_id: still one anomaly
        return IngestOutcome("DUPLICATE_ANOMALY", eid, seen["incident_id"] and str(seen["incident_id"]), [], "anomaly already recorded")

    open_inc = conn.execute("SELECT id FROM incidents WHERE correlation_key=%s AND status NOT IN ('RESOLVED','FALSE_POSITIVE') FOR UPDATE", (corr,)).fetchone()
    events: list[dict] = []
    if open_inc:
        iid, status = str(open_inc["id"]), "ATTACHED"
        conn.execute("UPDATE incidents SET affected_services=(SELECT array_agg(DISTINCT x ORDER BY x) FROM unnest(affected_services || %s::text[]) x), "
                     "version = version + CASE WHEN %s = ANY(affected_services) THEN 0 ELSE 1 END, updated_at = now() WHERE id=%s", ([p["service_id"]], p["service_id"], iid))
    else:
        prio, why = provisional_priority(p["severity"])
        inc, events = svc.create_incident(
            conn, title=f"{p['metric']} anomaly on {p['service_id']}", priority=prio, priority_source="provisional_anomaly_severity", priority_rationale=why,
            detected_at=envelope["occurred_at"], affected_services=[p["service_id"]], actor=envelope["producer"], correlation_key=corr, correlation_id=corr,
            source_event_id=eid, created_event_id=str(uuid.uuid5(svc.PLATFORM_NS, f"incident_created|{eid}")))
        iid, status = str(inc["id"]), "CREATED"
    conn.execute("INSERT INTO anomalies(id,incident_id,service_id,metric,observed_value,expected_value,deviation,severity,confidence,observed_at,payload,source_event_id) "
                 "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                 (p["anomaly_id"], iid, p["service_id"], p["metric"], p["observed_value"], p["expected_value"], p["deviation"], p["severity"], p["confidence"],
                  svc.parse_ts(p["window_end"]), Jsonb(p), eid))
    # the ANOMALY_DETECTED event keeps its ORIGINAL event_id on the incident timeline (traceable end to end)
    events.append(svc.append_event(conn, iid, event_type="ANOMALY_DETECTED", payload=p, producer=envelope["producer"], correlation_id=corr,
                                   occurred_at=envelope["occurred_at"], event_id=eid, schema_version=envelope["schema_version"]))
    return IngestOutcome(status, eid, iid, events, "incident created from anomaly" if status == "CREATED" else "anomaly attached to open incident")


def _handle_evidence(conn, envelope: dict) -> IngestOutcome:
    """EVIDENCE_ADDED: project one Evidence object into the evidence table (id = evidence_id, so redelivery is a no-op).
    Evidence is immutable: the same evidence_id with different content is a CONFLICT, never an overwrite.
    Envelope-level fields that the table has no column for (summary, observed_at, confidence) ride in the payload under reserved '_' keys."""
    e, eid, iid = envelope["payload"], envelope["event_id"], envelope.get("incident_id")
    if not iid:
        return IngestOutcome("STORED", eid, None, [], "EVIDENCE_ADDED persisted; no incident to attach to (evidence rows belong to an incident)")
    if not conn.execute("SELECT 1 FROM incidents WHERE id=%s FOR UPDATE", (iid,)).fetchone():
        raise svc.NotFound(f"incident {iid} not found")
    stored = {**e["payload"], "_summary": e["summary"], "_observed_at": e["observed_at"], "_confidence": e["confidence"]}
    row = conn.execute("SELECT incident_id, evidence_type, source_ref, weight, payload, provenance FROM evidence WHERE incident_id=%s AND id=%s", (iid, e["evidence_id"])).fetchone()
    if row is not None:
        same = (str(row["incident_id"]), row["evidence_type"], row["source_ref"], row["weight"], row["payload"], row["provenance"]) == \
               (str(iid), e["evidence_type"], e["source_ref"], e["weight"], stored, e["provenance"])
        if not same:
            raise IdempotencyConflict(f"evidence {e['evidence_id']} already stored with different content")
        return IngestOutcome("ATTACHED", eid, str(iid), [], "evidence already stored; no change")
    conn.execute("INSERT INTO evidence(id,incident_id,evidence_type,source_ref,weight,payload,provenance) VALUES (%s,%s,%s,%s,%s,%s,%s)",
                 (e["evidence_id"], iid, e["evidence_type"], e["source_ref"], e["weight"], Jsonb(stored), e["provenance"]))
    ev = svc.append_event(conn, iid, event_type="EVIDENCE_ADDED", payload=e, producer=envelope["producer"], correlation_id=envelope["correlation_id"],
                          occurred_at=envelope["occurred_at"], event_id=eid, schema_version=envelope["schema_version"])
    return IngestOutcome("ATTACHED", eid, str(iid), [ev], f"{e['evidence_type']} evidence stored")


_EVIDENCE_SERVICE_KEYS = ("service_id", "source", "target", "subject_service")


def _row_services(payload: dict) -> set[str]:
    """Services an evidence row is ABOUT (same rule as ii_intel.evidence.Evidence.services, applied to the stored payload)."""
    out = {payload[k] for k in _EVIDENCE_SERVICE_KEYS if isinstance(payload.get(k), str)}
    out.update(x for x in payload.get("services", []) if isinstance(x, str))
    return out


def _handle_rca(conn, envelope: dict) -> IngestOutcome:
    """RCA_RESULT: accepted ONLY if it is internally consistent (ii_shared.rca_rules, the same checks the engine applies before emitting)
    AND every hypothesis cites evidence that RESOLVES to this incident's own evidence rows, is about the hypothesised service, and is not
    scenario ground truth. On acceptance the incident's hypotheses are replaced with this result's ranking (the previous results stay in the
    immutable event timeline) and primary_suspect/confidence are set - or cleared to NULL when the result is UNCERTAIN.
    Closed incidents (RESOLVED / FALSE_POSITIVE) and results older than the one already applied are kept in the timeline but not applied."""
    p, eid, iid = envelope["payload"], envelope["event_id"], envelope.get("incident_id")
    if not iid:
        row = conn.execute("SELECT id FROM incidents WHERE correlation_key=%s AND status NOT IN ('RESOLVED','FALSE_POSITIVE') FOR UPDATE", (envelope["correlation_id"],)).fetchone()
        iid = str(row["id"]) if row else None
    if not iid:
        return IngestOutcome("STORED", eid, None, [], "RCA_RESULT persisted; no open incident to attach to")
    inc = conn.execute("SELECT status FROM incidents WHERE id=%s FOR UPDATE", (iid,)).fetchone()
    if inc is None:
        raise svc.NotFound(f"incident {iid} not found")
    problems = rca_rules.check(p)
    if problems:
        raise _SemanticReject("RCA_INVALID", "; ".join(problems))
    rows = {str(r["id"]): r for r in conn.execute("SELECT id, evidence_type, payload FROM evidence WHERE incident_id=%s", (iid,)).fetchall()}
    listed = {x["ref"]: x["type"] for x in p["evidence"]}
    bad: list[str] = []
    for h in p["hypotheses"]:
        about = False
        for ref in h["evidence_refs"]:
            r = rows.get(ref)
            if r is None:
                bad.append(f"{h['entity_id']}: evidence {ref!r} does not resolve to evidence stored for this incident"); continue
            if r["payload"].get("use") == "evaluation_context" or r["evidence_type"] == "scenario_ground_truth" or r["payload"].get("kind") == "scenario_action":
                bad.append(f"{h['entity_id']}: evidence {ref!r} is scenario ground truth and may not be a root-cause signal"); continue
            if listed.get(ref) not in (None, r["evidence_type"]):
                bad.append(f"{h['entity_id']}: evidence {ref!r} is listed as {listed[ref]!r} but stored as {r['evidence_type']!r}")
            about = about or h["entity_id"] in _row_services(r["payload"])
        if h["evidence_refs"] and not about:
            bad.append(f"{h['entity_id']}: none of its evidence is about that service")
    if bad:
        raise _SemanticReject("RCA_UNSUPPORTED", "; ".join(bad))

    ev = svc.append_event(conn, iid, event_type="RCA_RESULT", payload=p, producer=envelope["producer"], correlation_id=envelope["correlation_id"],
                          occurred_at=envelope["occurred_at"], event_id=eid, schema_version=envelope["schema_version"])
    if inc["status"] in ("RESOLVED", "FALSE_POSITIVE"):
        return IngestOutcome("ATTACHED", eid, iid, [ev], f"RCA_RESULT recorded on a {inc['status']} incident; hypotheses not applied")
    prev = conn.execute("SELECT max(occurred_at) m FROM incident_events WHERE incident_id=%s AND event_type='RCA_RESULT' AND event_id<>%s", (iid, eid)).fetchone()["m"]
    if prev is not None and svc.parse_ts(envelope["occurred_at"]) < prev:
        return IngestOutcome("ATTACHED", eid, iid, [ev], "RCA_RESULT is older than the one already applied; recorded, not applied")
    conn.execute("DELETE FROM hypotheses WHERE incident_id=%s", (iid,))
    for rank, h in enumerate(p["hypotheses"], 1):
        conn.execute("INSERT INTO hypotheses(id,incident_id,entity_id,score,confidence,reasons,rank,evidence_refs) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                     (h.get("hypothesis_id") or uuid.uuid5(svc.PLATFORM_NS, f"hypothesis|{iid}|{h['entity_id']}"), iid, h["entity_id"], h["score"], h["confidence"],
                      Jsonb(h["reasons"]), rank, Jsonb(h["evidence_refs"])))
    top = p["hypotheses"][0] if p["primary_suspect"] else None
    conn.execute("UPDATE incidents SET primary_suspect=%s, confidence=%s, version=version+1, updated_at=now() WHERE id=%s",
                 (p["primary_suspect"], top["confidence"] if top else None, iid))
    return IngestOutcome("ATTACHED", eid, iid, [ev], f"RCA {p['confidence_state']}: " + (f"primary suspect {p['primary_suspect']}" if p["primary_suspect"] else "no root cause named"))


def _handle_impact(conn, envelope: dict) -> IngestOutcome:
    """IMPACT_RESULT: accepted ONLY if internally consistent (ii_shared.impact_rules, the engine's own pre-emit checks) AND every observed-impact
    evidence ref RESOLVES to this incident's own evidence rows, is not scenario ground truth, and is about one of the result's affected services.
    On acceptance the incident gets the reasoned priority: priority, response target, deadline (= detection time + target - a target for first
    response, not a repair time), priority_source='impact_analysis' and the full rationale; the change is audited. NOT applied (but kept in the
    timeline) when the incident is closed, the result is older than the one already applied, or a human set the priority (priority_source='manual')."""
    p, eid, iid = envelope["payload"], envelope["event_id"], envelope.get("incident_id")
    if not iid:
        row = conn.execute("SELECT id FROM incidents WHERE correlation_key=%s AND status NOT IN ('RESOLVED','FALSE_POSITIVE') FOR UPDATE", (envelope["correlation_id"],)).fetchone()
        iid = str(row["id"]) if row else None
    if not iid:
        return IngestOutcome("STORED", eid, None, [], "IMPACT_RESULT persisted; no open incident to attach to")
    inc = conn.execute("SELECT status, priority, priority_source, detected_at, response_target_minutes FROM incidents WHERE id=%s FOR UPDATE", (iid,)).fetchone()
    if inc is None:
        raise svc.NotFound(f"incident {iid} not found")
    problems = impact_rules.check(p)
    if problems:
        raise _SemanticReject("IMPACT_INVALID", "; ".join(problems))
    rows = {str(r["id"]): r for r in conn.execute("SELECT id, evidence_type, payload FROM evidence WHERE incident_id=%s", (iid,)).fetchall()}
    bad, affected = [], set(p["affected_services"])
    for i, o in enumerate(p["observed_impact"]):
        about = False
        for ref in o["evidence_refs"]:
            r = rows.get(ref)
            if r is None:
                bad.append(f"observed_impact[{i}]: evidence {ref!r} does not resolve to evidence stored for this incident"); continue
            if r["payload"].get("use") == "evaluation_context" or r["evidence_type"] == "scenario_ground_truth" or r["payload"].get("kind") == "scenario_action":
                bad.append(f"observed_impact[{i}]: evidence {ref!r} is scenario ground truth and may not be an impact signal"); continue
            about = about or bool(_row_services(r["payload"]) & affected)
        if o["evidence_refs"] and not about:
            bad.append(f"observed_impact[{i}]: none of its evidence is about an affected service")
    if bad:
        raise _SemanticReject("IMPACT_UNSUPPORTED", "; ".join(bad))

    ev = svc.append_event(conn, iid, event_type="IMPACT_RESULT", payload=p, producer=envelope["producer"], correlation_id=envelope["correlation_id"],
                          occurred_at=envelope["occurred_at"], event_id=eid, schema_version=envelope["schema_version"])
    if inc["status"] in ("RESOLVED", "FALSE_POSITIVE"):
        return IngestOutcome("ATTACHED", eid, iid, [ev], f"IMPACT_RESULT recorded on a {inc['status']} incident; priority not changed")
    if inc["priority_source"] == "manual":
        return IngestOutcome("ATTACHED", eid, iid, [ev], "IMPACT_RESULT recorded; the priority was set manually by a human and is not overridden")
    prev = conn.execute("SELECT max(occurred_at) m FROM incident_events WHERE incident_id=%s AND event_type='IMPACT_RESULT' AND event_id<>%s", (iid, eid)).fetchone()["m"]
    if prev is not None and svc.parse_ts(envelope["occurred_at"]) < prev:
        return IngestOutcome("ATTACHED", eid, iid, [ev], "IMPACT_RESULT is older than the one already applied; recorded, not applied")
    from .incident.priority import response_deadline
    conn.execute("UPDATE incidents SET priority=%s, response_target_minutes=%s, response_deadline=%s, priority_source='impact_analysis', priority_rationale=%s, "
                 "affected_services=(SELECT array_agg(DISTINCT x ORDER BY x) FROM unnest(affected_services || %s::text[]) x), version=version+1, updated_at=now() WHERE id=%s",
                 (p["priority"], p["response_target_minutes"], response_deadline(inc["detected_at"], p["priority"]), Jsonb(p["priority_rationale"]), p["affected_services"], iid))
    svc.audit(conn, envelope["producer"], "PRIORITY_CHANGE", "OK", incident_id=iid, target=f"incident:{iid}",
              details={"from": inc["priority"], "to": p["priority"], "from_source": inc["priority_source"], "to_source": "impact_analysis", "event_id": eid})
    return IngestOutcome("ATTACHED", eid, iid, [ev], f"impact analysis: priority {inc['priority']} -> {p['priority']} ({p['response_target_minutes']} min response target)")


def _handle_correlation(conn, envelope: dict) -> IngestOutcome:
    """Attach a CORRELATION_RESULT to its incident and project its dependency edges into the evidence table (Gate B).

    The incident is found by envelope.incident_id, else by the OPEN incident whose correlation_key is the payload's incident_candidate_id
    (the key the group's anomaly events were sent under). Producers must send a group's first ANOMALY_DETECTED first; a result with no
    matching open incident is STORED (durable, auditable) but cannot be attached or projected."""
    p, eid = envelope["payload"], envelope["event_id"]
    iid = envelope.get("incident_id")
    if not iid:
        row = conn.execute("SELECT id FROM incidents WHERE correlation_key=%s AND status NOT IN ('RESOLVED','FALSE_POSITIVE') FOR UPDATE", (p["incident_candidate_id"],)).fetchone()
        iid = str(row["id"]) if row else None
    if not iid:
        return IngestOutcome("STORED", eid, None, [], "CORRELATION_RESULT persisted; no open incident for this candidate yet (send the first anomaly first)")
    ev = svc.append_event(conn, iid, event_type="CORRELATION_RESULT", payload=p, producer=envelope["producer"], correlation_id=envelope["correlation_id"],
                          occurred_at=envelope["occurred_at"], event_id=eid, schema_version=envelope["schema_version"])
    strength = {}
    for l in p.get("links", []):
        for ref in l["evidence_refs"]:
            strength[ref] = max(strength.get(ref, 0.0), l["strength"])
    for e in p["evidence_edges"]:                                  # every dependency claim becomes a first-class Evidence row pointing at the real edge
        conn.execute("INSERT INTO evidence(id,incident_id,evidence_type,source_ref,weight,payload,provenance) VALUES (%s,%s,'topology_edge',%s,%s,%s,'observed') "
                     "ON CONFLICT (incident_id, id) DO UPDATE SET weight=EXCLUDED.weight, payload=EXCLUDED.payload",
                     (uuid.uuid5(svc.PLATFORM_NS, f"evidence|{iid}|topology_edge|{e['edge_id']}"), iid, e["edge_id"], strength.get(e["edge_id"]),
                      Jsonb({"edge_id": e["edge_id"], "source": e["source"], "target": e["target"], "reason": e["reason"], "correlation_event_id": eid,
                             "incident_candidate_id": p["incident_candidate_id"], "topology_stale": p["topology_stale"]})))
    new_services = [x for x in p["affected_services"] if x not in conn.execute("SELECT affected_services FROM incidents WHERE id=%s", (iid,)).fetchone()["affected_services"]]
    if new_services:
        conn.execute("UPDATE incidents SET affected_services=(SELECT array_agg(DISTINCT x ORDER BY x) FROM unnest(affected_services || %s::text[]) x), version=version+1, updated_at=now() WHERE id=%s",
                     (p["affected_services"], iid))
    return IngestOutcome("ATTACHED", eid, iid, [ev], f"correlation attached; {len(p['evidence_edges'])} dependency edge(s) projected as evidence")
