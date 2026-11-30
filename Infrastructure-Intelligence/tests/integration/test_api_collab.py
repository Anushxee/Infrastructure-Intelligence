"""Stage 5 - tasks, comments, evidence/hypotheses/anomalies/audit read models."""
import json, uuid
import pytest
from api_helpers import GOLDEN, K, U, assert_error, call, make_client, new_incident
from ii_shared import contracts

n = lambda db, t, w="true": db.execute(f"SELECT count(*) c FROM {t} WHERE {w}").fetchone()["c"]


@pytest.fixture
def api(db, pg_url):
    with make_client(pg_url) as c:
        yield c


@pytest.fixture
def iid(api):
    return new_incident(api)["incident_id"]


def mk_task(api, iid, **body):
    r = call(api, "POST", f"/api/incidents/{iid}/tasks", "responder", {"title": "Inspect pool", **body}, key=K())
    assert r.status_code == 201, r.text
    return r.json()["task"]


def patch(api, tid, body, role="responder", key=None):
    return call(api, "PATCH", f"/api/tasks/{tid}", role, body, key=key)


def as_envelope(e, iid):
    return {**{k: e[k] for k in ("event_id", "event_type", "schema_version", "occurred_at", "producer", "correlation_id", "payload")}, "incident_id": iid}


# ============================================================ tasks: creation
def test_create_unassigned_task_is_open_and_assigned_task_is_assigned(api, iid):
    a, b = mk_task(api, iid), mk_task(api, iid, assignee="bob")
    assert (a["status"], a["assignee"], a["version"], a["completed_at"]) == ("OPEN", None, 1, None) and (b["status"], b["assignee"]) == ("ASSIGNED", "bob")


def test_create_task_emits_a_valid_TASK_CREATED_event_and_audit(api, db, iid):
    r = call(api, "POST", f"/api/incidents/{iid}/tasks", "responder", {"title": "Inspect pool", "assignee": "bob"}, key=K()).json()
    ev = r["events"][0]
    assert ev["event_type"] == "TASK_CREATED" and ev["actor"] == "alice" and ev["payload"]["created_by"] == "alice" and ev["sequence"] == 2
    contracts.validate_event(as_envelope(ev, iid))
    assert n(db, "audit_log", f"incident_id='{iid}' AND action='TASK_CREATED' AND result='OK'") == 1


def test_create_task_requires_key_and_valid_body_and_existing_incident(api, db, iid):
    assert_error(call(api, "POST", f"/api/incidents/{iid}/tasks", "responder", {"title": "x"}), 400, "IDEMPOTENCY_KEY_REQUIRED")
    for body in ({"title": ""}, {"title": "x", "assignee": "bad name!"}, {"title": "x", "status": "DONE"}, {}):
        assert_error(call(api, "POST", f"/api/incidents/{iid}/tasks", "responder", body, key=K()), 400, "VALIDATION_ERROR")
    assert_error(call(api, "POST", f"/api/incidents/{U()}/tasks", "responder", {"title": "x"}, key=K()), 404, "NOT_FOUND")
    assert n(db, "tasks") == 0


def test_task_create_is_idempotent(api, db, iid):
    key = K(); body = {"title": "once", "assignee": "bob"}
    a, b = (call(api, "POST", f"/api/incidents/{iid}/tasks", "responder", body, key=key) for _ in range(2))
    assert a.json() == b.json() and n(db, "tasks") == 1 and n(db, "incident_events", f"incident_id='{iid}' AND event_type='TASK_CREATED'") == 1


def test_list_tasks(api, iid):
    t1, t2 = mk_task(api, iid, title="a") if False else mk_task(api, iid), mk_task(api, iid, assignee="bob")
    r = call(api, "GET", f"/api/incidents/{iid}/tasks", "viewer").json()
    assert r["count"] == 2 and [t["task_id"] for t in r["items"]] == [t1["task_id"], t2["task_id"]]
    assert_error(call(api, "GET", f"/api/incidents/{U()}/tasks", "viewer"), 404, "NOT_FOUND")


# ============================================================ tasks: lifecycle
def test_assigning_an_open_task_moves_it_to_assigned_and_unassigning_returns_it_to_open(api, iid):
    t = mk_task(api, iid)
    r = patch(api, t["task_id"], {"assignee": "bob"}).json()["task"]; assert (r["status"], r["assignee"], r["version"]) == ("ASSIGNED", "bob", 2)
    r = patch(api, t["task_id"], {"unassign": True}).json()["task"]; assert (r["status"], r["assignee"], r["version"]) == ("OPEN", None, 3)


def test_full_task_lifecycle_and_done_is_terminal_and_immutable(api, db, iid):
    t = mk_task(api, iid, assignee="bob"); tid = t["task_id"]
    for st in ("IN_PROGRESS", "BLOCKED", "IN_PROGRESS", "DONE"):
        r = patch(api, tid, {"status": st}); assert r.status_code == 200 and r.json()["task"]["status"] == st, r.text
    done = r.json()["task"]; assert done["completed_at"] and done["version"] == 5
    for body in ({"status": "IN_PROGRESS"}, {"assignee": "alice"}, {"title": "renamed"}, {"unassign": True}):
        assert_error(patch(api, tid, body), 409, "INVALID_TASK_TRANSITION")
    assert db.execute("SELECT version FROM tasks WHERE id=%s", (tid,)).fetchone()["version"] == 5


@pytest.mark.parametrize("start_assignee,body,why", [
    (None, {"status": "DONE"}, "OPEN -> DONE not allowed"), (None, {"status": "IN_PROGRESS"}, "needs assignee"), (None, {"status": "BLOCKED"}, "OPEN -> BLOCKED not allowed"),
    ("bob", {"status": "OPEN"}, "ASSIGNED -> OPEN only via unassign")])
def test_invalid_task_transitions_are_409_and_audited(api, db, iid, start_assignee, body, why):
    t = mk_task(api, iid, **({"assignee": start_assignee} if start_assignee else {}))
    r = patch(api, t["task_id"], body); assert_error(r, 409, "INVALID_TASK_TRANSITION")
    assert n(db, "audit_log", f"action='TASK_UPDATED' AND result='REJECTED'") == 1 and db.execute("SELECT version,status FROM tasks WHERE id=%s", (t["task_id"],)).fetchone() == {"version": 1, "status": t["status"]}


def test_in_progress_task_cannot_lose_its_assignee(api, iid):
    t = mk_task(api, iid, assignee="bob"); patch(api, t["task_id"], {"status": "IN_PROGRESS"})
    assert_error(patch(api, t["task_id"], {"unassign": True}), 409, "INVALID_TASK_TRANSITION")


def test_task_update_emits_valid_TASK_UPDATED_with_changes(api, iid):
    t = mk_task(api, iid, assignee="bob")
    ev = patch(api, t["task_id"], {"status": "IN_PROGRESS", "title": "Inspect pool wait metrics"}).json()["events"][0]
    assert ev["event_type"] == "TASK_UPDATED" and ev["payload"]["version"] == 2 and ev["payload"]["updated_by"] == "alice"
    assert ev["payload"]["changes"] == {"status": {"from": "ASSIGNED", "to": "IN_PROGRESS"}, "title": {"from": "Inspect pool", "to": "Inspect pool wait metrics"}}
    contracts.validate_event(as_envelope(ev, iid))


def test_noop_update_changes_nothing_and_emits_nothing(api, db, iid):
    t = mk_task(api, iid, assignee="bob"); before = n(db, "incident_events", f"incident_id='{iid}'")
    r = patch(api, t["task_id"], {"assignee": "bob", "status": "ASSIGNED"})
    assert r.status_code == 200 and r.json()["events"] == [] and r.json()["task"]["version"] == 1 and n(db, "incident_events", f"incident_id='{iid}'") == before


def test_two_responders_editing_the_same_task_stale_version_conflicts(api, db, iid):
    t = mk_task(api, iid, assignee="bob"); tid = t["task_id"]
    assert patch(api, tid, {"status": "IN_PROGRESS", "expected_version": 1}).status_code == 200
    r = call(api, "PATCH", f"/api/tasks/{tid}", "responder2", {"title": "mine", "expected_version": 1})            # bob still sees version 1
    assert_error(r, 409, "VERSION_CONFLICT"); assert r.json()["error"]["details"] == {"current_version": 2}
    assert db.execute("SELECT title FROM tasks WHERE id=%s", (tid,)).fetchone()["title"] == "Inspect pool" and n(db, "audit_log", "action='TASK_UPDATED' AND result='CONFLICT'") == 1


@pytest.mark.parametrize("body", [{}, {"assignee": "bob", "unassign": True}, {"status": "WAITING"}, {"title": ""}, {"assignee": "bad name"}, {"expected_version": 0, "title": "x"}, {"nope": 1}])
def test_task_patch_validation_400(api, iid, body):
    assert_error(patch(api, mk_task(api, iid)["task_id"], body), 400, "VALIDATION_ERROR")


def test_task_patch_404_and_malformed_id(api):
    assert_error(patch(api, U(), {"title": "x"}), 404, "NOT_FOUND")
    assert_error(call(api, "PATCH", "/api/tasks/not-a-uuid", "responder", {"title": "x"}), 400, "VALIDATION_ERROR")


def test_task_patch_with_key_applies_once(api, db, iid):
    t = mk_task(api, iid, assignee="bob"); key = K()
    rs = [patch(api, t["task_id"], {"status": "IN_PROGRESS"}, key=key) for _ in range(3)]
    assert rs[0].json() == rs[2].json() and rs[2].headers["idempotent-replay"] == "true"
    assert n(db, "incident_events", f"incident_id='{iid}' AND event_type='TASK_UPDATED'") == 1


# ============================================================ comments
def test_comment_create_list_event_and_author_from_token(api, db, iid):
    r = call(api, "POST", f"/api/incidents/{iid}/comments", "responder2", {"body": "Pool wait is up on product-service."}, key=K())
    assert r.status_code == 201
    c, ev = r.json()["comment"], r.json()["events"][0]
    assert c["author"] == "bob" and c["body"].startswith("Pool wait") and ev["event_type"] == "COMMENT_ADDED" and ev["actor"] == "bob"
    contracts.validate_event(as_envelope(ev, iid))
    lst = call(api, "GET", f"/api/incidents/{iid}/comments", "viewer").json()
    assert lst["count"] == 1 and lst["items"][0] == c
    assert n(db, "audit_log", f"incident_id='{iid}' AND action='COMMENT_ADDED'") == 1


def test_comment_requires_key_validates_and_is_idempotent(api, db, iid):
    assert_error(call(api, "POST", f"/api/incidents/{iid}/comments", "responder", {"body": "x"}), 400, "IDEMPOTENCY_KEY_REQUIRED")
    for body in ({"body": ""}, {"body": "x" * 4001}, {}, {"body": "x", "author": "mallory"}):
        assert_error(call(api, "POST", f"/api/incidents/{iid}/comments", "responder", body, key=K()), 400, "VALIDATION_ERROR")
    assert call(api, "POST", f"/api/incidents/{iid}/comments", "responder", {"body": "x" * 4000}, key=K()).status_code == 201
    key = K(); [call(api, "POST", f"/api/incidents/{iid}/comments", "responder", {"body": "once"}, key=key) for _ in range(3)]
    assert n(db, "comments", "body='once'") == 1
    assert_error(call(api, "POST", f"/api/incidents/{U()}/comments", "responder", {"body": "x"}, key=K()), 404, "NOT_FOUND")


def test_comments_are_stored_verbatim_and_html_is_not_interpreted(api, iid):
    body = "<script>alert(1)</script> & \u00e9\u4e2d"
    c = call(api, "POST", f"/api/incidents/{iid}/comments", "responder", {"body": body}, key=K()).json()["comment"]
    assert c["body"] == body                                                                                   # output encoding is the UI's job (Stage 10); the API never mangles data


def test_comments_allowed_on_closed_incidents_for_postmortem_notes(api, iid):
    call(api, "PATCH", f"/api/incidents/{iid}/status", "responder", {"status": "FALSE_POSITIVE"})
    assert call(api, "POST", f"/api/incidents/{iid}/comments", "responder", {"body": "noise"}, key=K()).status_code == 201


# ============================================================ one ordered, gapless, contract-valid timeline across everything
def test_timeline_interleaves_status_tasks_and_comments_gaplessly_and_validly(api, iid):
    t = mk_task(api, iid, assignee="bob")
    call(api, "POST", f"/api/incidents/{iid}/comments", "responder", {"body": "hi"}, key=K())
    patch(api, t["task_id"], {"status": "IN_PROGRESS"})
    call(api, "PATCH", f"/api/incidents/{iid}/status", "responder", {"status": "ACKNOWLEDGED"})
    tl = call(api, "GET", f"/api/incidents/{iid}/timeline", "viewer").json()
    assert [e["event_type"] for e in tl["events"]] == ["INCIDENT_CREATED", "TASK_CREATED", "COMMENT_ADDED", "TASK_UPDATED", "INCIDENT_STATUS_CHANGED"]
    assert [e["sequence"] for e in tl["events"]] == [1, 2, 3, 4, 5] and tl["last_sequence"] == 5
    for e in tl["events"]: contracts.validate_event(as_envelope(e, iid))


# ============================================================ read models
def test_empty_read_models_have_a_stable_shape(api, iid):
    for ep in ("evidence", "hypotheses", "anomalies"):
        assert call(api, "GET", f"/api/incidents/{iid}/{ep}", "viewer").json() == {"items": [], "count": 0}


def test_anomalies_endpoint_after_event_ingestion(api):
    iid = call(api, "POST", "/api/events", "service", GOLDEN()).json()["incident_id"]
    r = call(api, "GET", f"/api/incidents/{iid}/anomalies", "viewer").json()
    assert r["count"] == 1 and r["items"][0]["anomaly_id"] == GOLDEN()["payload"]["anomaly_id"] and r["items"][0]["payload"] == GOLDEN()["payload"] and r["items"][0]["incident_id"] == iid


def test_evidence_and_hypotheses_serialise_what_later_stages_will_store(api, db, iid):
    eid, hid = U(), U()
    db.execute("INSERT INTO evidence(id,incident_id,evidence_type,source_ref,weight,payload,provenance) VALUES (%s,%s,'topology_edge','ii-product-service->ii-postgres:5432',0.8,'{\"k\":1}','observed')", (eid, iid))
    db.execute("INSERT INTO hypotheses(id,incident_id,entity_id,score,confidence,reasons,rank,evidence_refs) VALUES (%s,%s,'ii-postgres',0.91,0.9,'[\"temporal precedence\"]',1,%s)", (hid, iid, json.dumps([eid])))
    db.execute("INSERT INTO hypotheses(id,incident_id,entity_id,score,confidence,reasons,rank,evidence_refs) VALUES (%s,%s,'ii-redis',0.4,0.4,'[]',2,'[]')", (U(), iid))
    ev = call(api, "GET", f"/api/incidents/{iid}/evidence", "viewer").json()["items"][0]
    assert (ev["evidence_id"], ev["provenance"], ev["weight"], ev["payload"]) == (eid, "observed", 0.8, {"k": 1})
    hy = call(api, "GET", f"/api/incidents/{iid}/hypotheses", "viewer").json()["items"]
    assert [h["rank"] for h in hy] == [1, 2] and hy[0]["evidence_refs"] == [eid] and hy[0]["entity_id"] == "ii-postgres"            # ordered by rank


def test_audit_endpoint_lists_the_trail_in_order(api, iid):
    call(api, "PATCH", f"/api/incidents/{iid}/status", "responder", {"status": "ACKNOWLEDGED"})
    call(api, "PATCH", f"/api/incidents/{iid}/status", "responder", {"status": "RESOLVED"})                  # rejected -> audited
    a = call(api, "GET", f"/api/incidents/{iid}/audit", "viewer").json()
    assert [(x["action"], x["result"], x["actor"]) for x in a["items"]] == [("INCIDENT_CREATED", "OK", "alice"), ("STATUS_CHANGE", "OK", "alice"), ("STATUS_CHANGE", "REJECTED", "alice")]
    assert a["items"][2]["details"]["code"] == "INVALID_TRANSITION"
    for ep in ("audit", "evidence"): assert_error(call(api, "GET", f"/api/incidents/{U()}/{ep}", "viewer"), 404, "NOT_FOUND")


def test_open_task_can_never_carry_an_assignee_via_any_route(api, db, iid):
    t = mk_task(api, iid, assignee="bob")
    assert_error(patch(api, t["task_id"], {"status": "OPEN"}), 409, "INVALID_TASK_TRANSITION")
    assert_error(patch(api, t["task_id"], {"status": "OPEN", "assignee": "alice"}), 409, "INVALID_TASK_TRANSITION")
    assert patch(api, t["task_id"], {"unassign": True}).json()["task"]["status"] == "OPEN"          # the sanctioned route
    assert db.execute("SELECT count(*) c FROM tasks WHERE (status='OPEN') <> (assignee IS NULL)").fetchone()["c"] == 0
