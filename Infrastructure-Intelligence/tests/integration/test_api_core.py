"""Stage 5 - REST API: auth, RBAC, error model, idempotency, incidents, timeline, event ingestion."""
import json, threading
import pytest
from api_helpers import GOLDEN, K, TOK, U, assert_error, call, make_client, new_incident, ROOT
from ii_platform.api.app import Settings, create_app
from ii_platform.api.auth import load_tokens
from ii_shared import contracts

n = lambda db, t, w="true": db.execute(f"SELECT count(*) c FROM {t} WHERE {w}").fetchone()["c"]


@pytest.fixture
def api(db, pg_url):
    with make_client(pg_url) as c:
        yield c


# ============================================================ authentication
def test_health_is_open_and_reports_database(api):
    assert api.get("/health").json() == {"status": "ok", "database": "ok"}


def test_every_protected_endpoint_rejects_missing_and_bad_tokens(api):
    paths = [(m.upper(), p) for p, ops in api.app.openapi()["paths"].items() if p != "/health" for m in ops]
    assert len(paths) >= 15
    for method, path in paths:
        url = path.replace("{incident_id}", U()).replace("{task_id}", U()).replace("{action_id}", U())
        for headers in ({}, {"Authorization": "Bearer nope-nope-nope-nope"}, {"Authorization": "Basic abc"}):
            r = api.request(method, url, headers=headers, json={})
            assert_error(r, 401, "UNAUTHENTICATED"); assert r.headers["www-authenticate"] == "Bearer"


def test_app_refuses_to_start_without_or_with_weak_auth_config(monkeypatch, pg_url):
    monkeypatch.delenv("II_API_TOKENS", raising=False)
    with pytest.raises(RuntimeError, match="II_API_TOKENS"):
        create_app(Settings(database_url=pg_url))
    with pytest.raises(RuntimeError, match="16 characters"):
        load_tokens(json.dumps({"short": {"actor": "a", "role": "admin"}}))
    with pytest.raises(RuntimeError, match="invalid token entry"):
        load_tokens(json.dumps({"x" * 20: {"actor": "a", "role": "superuser"}}))
    with pytest.raises(RuntimeError, match="invalid token entry"):
        load_tokens(json.dumps({"x" * 20: {"actor": "bad actor!", "role": "admin"}}))


# ============================================================ RBAC: every endpoint x every role, against a hand-written expectation
READ, RESP, ING, ADMIN = {"viewer", "responder", "admin"}, {"responder", "admin"}, {"service", "admin"}, {"admin"}
MATRIX = [  # (method, path template, allowed roles)
    ("GET", "/api/incidents", READ), ("GET", "/api/incidents/{i}", READ), ("GET", "/api/incidents/{i}/timeline", READ), ("GET", "/api/incidents/{i}/evidence", READ),
    ("GET", "/api/incidents/{i}/hypotheses", READ), ("GET", "/api/incidents/{i}/impact", READ), ("GET", "/api/incidents/{i}/recovery", READ), ("GET", "/api/incidents/{i}/similar", READ), ("POST", "/api/incidents/{i}/investigate", READ), ("GET", "/api/investigator/questions", READ), ("GET", "/api/incidents/{i}/replay", READ), ("GET", "/api/incidents/{i}/postmortem", READ), ("GET", "/api/handoff", READ), ("GET", "/api/meta/state-machine", READ), ("GET", "/api/meta/realtime", READ), ("GET", "/api/meta/me", {"viewer", "responder", "admin", "service"}), ("GET", "/api/incidents/{i}/anomalies", READ), ("GET", "/api/incidents/{i}/audit", READ),
    ("GET", "/api/incidents/{i}/tasks", READ), ("GET", "/api/incidents/{i}/comments", READ),
    ("POST", "/api/incidents", RESP), ("PATCH", "/api/incidents/{i}/status", RESP), ("POST", "/api/incidents/{i}/tasks", RESP),
    ("PATCH", "/api/tasks/{t}", RESP), ("POST", "/api/incidents/{i}/comments", RESP), ("POST", "/api/events", ING),
    # Stage 13: actions. Approve/reject are admin-only; 'service' (machine producers, and by extension any AI) can do none of it.
    ("GET", "/api/actions/catalog", READ), ("GET", "/api/incidents/{i}/actions", READ), ("GET", "/api/incidents/{i}/runbook", READ), ("GET", "/api/actions/{a}", READ),
    ("POST", "/api/incidents/{i}/actions", RESP), ("POST", "/api/actions/{a}/execute", RESP), ("POST", "/api/actions/{a}/approve", ADMIN), ("POST", "/api/actions/{a}/reject", ADMIN),
    # Stage 14: scenarios. Starting/recovering a run is admin-only; 'service' (and so any AI) can never start one.
    ("GET", "/api/scenarios", READ), ("GET", "/api/scenarios/{s}", READ), ("GET", "/api/scenario-runs", READ), ("GET", "/api/scenario-runs/{r}", READ), ("GET", "/api/evaluations", READ), ("GET", "/api/evaluations/summary", READ), ("GET", "/api/security/events", ADMIN), ("GET", "/api/topology", READ), ("GET", "/api/dashboard", READ),
    ("POST", "/api/scenarios/{s}/runs", ADMIN), ("POST", "/api/scenario-runs/{r}/recover", ADMIN),
    # Real fault injection is distinct from simulated scenario runs and is admin-only.
    ("GET", "/api/fault-injection/status", READ), ("POST", "/api/fault-injection/start", ADMIN), ("POST", "/api/fault-injection/stop", ADMIN)]


def _body(method, path):
    if path == "/api/incidents": return {"title": "x", "priority": "LOW"}
    if path.endswith("/status"): return {"status": "ACKNOWLEDGED"}
    if path.endswith("/tasks") and method == "POST": return {"title": "t"}
    if path.startswith("/api/tasks"): return {"title": "renamed"}
    if path.endswith("/comments"): return {"body": "hi"}
    if path.endswith("/investigate"): return {"question": "what is happening"}
    if path.endswith("/incidents/{i}/actions") and method == "POST": return {"action_type": "RESTART_SERVICE", "parameters": {"service_id": "ii-order-service"}, "reason": "matrix"}
    if path.endswith("/reject"): return {"reason": "matrix"}
    if path.endswith("/runs") and method == "POST": return {"parameters": {"not_a_tunable": 1}, "reason": "matrix"}      # authorised callers get a 400, never a real run
    if path == "/api/fault-injection/start": return {"target_id": "ii-product-service", "mode": "latency", "duration_seconds": 30, "delay_ms": 500, "reason": "RBAC permission matrix test", "acknowledge_real_impact": True}
    if path == "/api/fault-injection/stop": return {"target_id": "ii-product-service", "reason": "RBAC matrix test"}
    if path == "/api/events": return GOLDEN()
    return None


@pytest.mark.parametrize("method,path,allowed", MATRIX, ids=[f"{m} {p}" for m, p, _ in MATRIX])
def test_rbac_matrix(api, db, method, path, allowed):
    inc = new_incident(api); iid = inc["incident_id"]
    tid = call(api, "POST", f"/api/incidents/{iid}/tasks", "responder", {"title": "seed", "assignee": "alice"}, key=K()).json()["task"]["task_id"]
    for role in ("viewer", "responder", "admin", "service"):
        aid = call(api, "POST", f"/api/incidents/{iid}/actions", "responder", {"action_type": "RESTART_SERVICE", "parameters": {"service_id": "ii-frontend", "grace_seconds": 1 + len(role)}, "reason": "seed"}, key=K()).json()["action"]["action_id"]
        url = path.replace("{i}", iid).replace("{t}", tid).replace("{a}", aid).replace("{s}", "F01").replace("{r}", U())
        body = _body(method, path)
        if method == "POST" and path == "/api/events": body = {**GOLDEN(), "event_id": U(), "payload": {**GOLDEN()["payload"], "anomaly_id": U()}}
        before = (n(db, "incidents"), n(db, "comments"), n(db, "tasks"), n(db, "raw_events"), n(db, "actions"), n(db, "actions", "status<>'PENDING_APPROVAL'"), n(db, "scenario_runs"))
        r = call(api, method, url, role, body, key=K() if method == "POST" else None)
        if role in allowed:
            assert r.status_code != 403, (role, r.status_code, r.text)
        else:
            assert_error(r, 403, "FORBIDDEN")
            assert (n(db, "incidents"), n(db, "comments"), n(db, "tasks"), n(db, "raw_events"), n(db, "actions"), n(db, "actions", "status<>'PENDING_APPROVAL'"), n(db, "scenario_runs")) == before        # denied => no side effect
            row = db.execute("SELECT actor, details FROM audit_log WHERE action='AUTHZ_DENIED' ORDER BY created_at DESC LIMIT 1").fetchone()
            assert row["details"]["role"] == role                                                                # denial is audited with the role


def test_rbac_matrix_covers_every_routed_endpoint(api):
    routed = {(m.upper(), p.replace("{incident_id}", "{i}").replace("{task_id}", "{t}").replace("{action_id}", "{a}").replace("{scenario_id}", "{s}").replace("{run_id}", "{r}")) for p, ops in api.app.openapi()["paths"].items() if p != "/health" for m in ops}
    assert routed == {(m, p) for m, p, _ in MATRIX}


def test_actor_comes_from_the_token_not_the_request(api):
    iid = new_incident(api)["incident_id"]
    r = call(api, "POST", f"/api/incidents/{iid}/comments", "responder", {"body": "hi", "author": "bob"}, key=K())
    assert_error(r, 400, "VALIDATION_ERROR")                                                                      # cannot even send an author
    r = call(api, "POST", f"/api/incidents/{iid}/comments", "responder", {"body": "hi"}, key=K())
    assert r.json()["comment"]["author"] == "alice"


# ============================================================ create incident + validation + schema
def test_create_incident_201_and_matches_shared_contract(api, db):
    r = call(api, "POST", "/api/incidents", "responder", {"title": "Checkout slow", "priority": "MEDIUM", "affected_services": ["ii-order-service"], "reason": "customer report"}, key=K())
    assert r.status_code == 201
    inc = r.json()["incident"]
    contracts.validate("incidents/incident.schema.json", inc)                                                     # API output obeys the FROZEN contract
    assert (inc["status"], inc["priority"], inc["priority_source"], inc["version"], inc["last_sequence"]) == ("DETECTED", "MEDIUM", "manual", 1, 1)
    assert inc["response_target_minutes"] == 30 and "alice" in inc["priority_rationale"][0] and "customer report" in inc["priority_rationale"][0]
    assert inc["affected_services"] == ["ii-order-service"] and inc["primary_suspect"] is None and r.json()["server_time"]


@pytest.mark.parametrize("body", [{"title": "", "priority": "HIGH"}, {"title": "x", "priority": "URGENT"}, {"priority": "HIGH"}, {"title": "x", "priority": "HIGH", "extra": 1},
                                  {"title": "x", "priority": "HIGH", "affected_services": ["Bad Id!"]}, {"title": "x" * 201, "priority": "HIGH"}, [], "text"])
def test_create_incident_validation_errors_are_400_with_stable_shape(api, db, body):
    r = call(api, "POST", "/api/incidents", "responder", body, key=K())
    assert_error(r, 400, "VALIDATION_ERROR") and n(db, "incidents") == 0


def test_malformed_json_is_400(api):
    r = api.post("/api/incidents", content=b"{not json", headers={"Authorization": f"Bearer {TOK['responder']}", "Idempotency-Key": K(), "Content-Type": "application/json"})
    assert_error(r, 400, "VALIDATION_ERROR")


def test_unknown_route_and_wrong_method_use_the_error_shape(api):
    assert_error(call(api, "GET", "/api/nope", "viewer"), 404, "NOT_FOUND")
    assert_error(call(api, "DELETE", "/api/incidents", "admin"), 405, "METHOD_NOT_ALLOWED")


# ============================================================ idempotency
def test_post_creates_require_an_idempotency_key(api, db):
    r = call(api, "POST", "/api/incidents", "responder", {"title": "x", "priority": "LOW"})
    assert_error(r, 400, "IDEMPOTENCY_KEY_REQUIRED") and n(db, "incidents") == 0


@pytest.mark.parametrize("key", ["short", "has space in it!", "x" * 129, "bad/key/slashes!!"])
def test_malformed_idempotency_key_is_400(api, key):
    assert_error(call(api, "POST", "/api/incidents", "responder", {"title": "x", "priority": "LOW"}, key=key), 400, "INVALID_IDEMPOTENCY_KEY")


def test_same_key_same_request_replays_and_creates_one_incident(api, db):
    key, body = K(), {"title": "x", "priority": "LOW"}
    a, b = call(api, "POST", "/api/incidents", "responder", body, key=key), call(api, "POST", "/api/incidents", "responder", body, key=key)
    assert (a.status_code, b.status_code) == (201, 201) and a.json() == b.json()
    assert "idempotent-replay" not in a.headers and b.headers["idempotent-replay"] == "true"
    assert n(db, "incidents") == 1


def test_same_key_different_body_is_409_key_reused(api, db):
    key = K(); call(api, "POST", "/api/incidents", "responder", {"title": "x", "priority": "LOW"}, key=key)
    assert_error(call(api, "POST", "/api/incidents", "responder", {"title": "y", "priority": "LOW"}, key=key), 409, "IDEMPOTENCY_KEY_REUSED")
    assert n(db, "incidents") == 1


def test_keys_are_scoped_per_actor(api, db):
    key, body = K(), {"title": "x", "priority": "LOW"}
    a, b = call(api, "POST", "/api/incidents", "responder", body, key=key), call(api, "POST", "/api/incidents", "responder2", body, key=key)
    assert a.status_code == b.status_code == 201 and a.json()["incident"]["incident_id"] != b.json()["incident"]["incident_id"] and n(db, "incidents") == 2


def test_failed_request_is_not_cached_and_can_be_retried_with_same_key(api, db):
    iid, key = new_incident(api)["incident_id"], K()
    assert_error(call(api, "PATCH", f"/api/incidents/{iid}/status", "responder", {"status": "RESOLVED"}, key=key), 409, "INVALID_TRANSITION")
    r = call(api, "PATCH", f"/api/incidents/{iid}/status", "responder", {"status": "ACKNOWLEDGED"}, key=key)
    assert r.status_code == 409 or r.status_code == 200                                                          # same key, DIFFERENT body -> allowed because the failure released the key
    assert r.status_code == 200 and n(db, "idempotency_keys", f"key like '%{key}'") == 1


def test_patch_with_key_applies_exactly_once(api, db):
    iid, key = new_incident(api)["incident_id"], K()
    body = {"status": "ACKNOWLEDGED"}
    rs = [call(api, "PATCH", f"/api/incidents/{iid}/status", "responder", body, key=key) for _ in range(3)]
    assert [r.status_code for r in rs] == [200, 200, 200] and rs[0].json() == rs[2].json()
    assert call(api, "GET", f"/api/incidents/{iid}", "viewer").json()["incident"]["version"] == 2
    assert n(db, "incident_events", f"incident_id='{iid}' AND event_type='INCIDENT_STATUS_CHANGED'") == 1


def test_concurrent_requests_with_one_key_create_exactly_one_incident(api, db):
    key, body, out = K(), {"title": "race", "priority": "HIGH"}, []
    def go(): out.append(call(api, "POST", "/api/incidents", "responder", body, key=key))
    ts = [threading.Thread(target=go) for _ in range(8)]; [t.start() for t in ts]; [t.join() for t in ts]
    assert [r.status_code for r in out].count(201) == 8 and len({r.json()["incident"]["incident_id"] for r in out}) == 1
    assert n(db, "incidents") == 1


def test_crash_mid_command_rolls_back_effect_and_key_together(api, db, monkeypatch):
    from ii_platform.incident import service
    real, key, body = service.append_event, K(), {"title": "x", "priority": "LOW"}
    def boom(*a, **kw): raise RuntimeError("disk on fire")
    monkeypatch.setattr(service, "append_event", boom)
    r = call(api, "POST", "/api/incidents", "responder", body, key=key)
    assert_error(r, 500, "INTERNAL_ERROR") and "disk" not in r.text
    assert (n(db, "incidents"), n(db, "idempotency_keys"), n(db, "incident_events")) == (0, 0, 0)               # nothing half-done
    monkeypatch.setattr(service, "append_event", real)
    assert call(api, "POST", "/api/incidents", "responder", body, key=key).status_code == 201 and n(db, "incidents") == 1


def test_expired_idempotency_key_is_treated_as_new(api, db):
    key, body = K(), {"title": "x", "priority": "LOW"}
    call(api, "POST", "/api/incidents", "responder", body, key=key)
    db.execute("UPDATE idempotency_keys SET created_at = now() - interval '25 hours'")
    assert call(api, "POST", "/api/incidents", "responder", body, key=key).status_code == 201 and n(db, "incidents") == 2


# ============================================================ read endpoints
def test_get_detail_404_and_400(api):
    inc = new_incident(api)
    r = call(api, "GET", f"/api/incidents/{inc['incident_id']}", "viewer")
    assert r.status_code == 200 and r.json()["incident"] == inc and r.json()["server_time"]
    assert_error(call(api, "GET", f"/api/incidents/{U()}", "viewer"), 404, "NOT_FOUND")
    assert_error(call(api, "GET", "/api/incidents/not-a-uuid", "viewer"), 400, "VALIDATION_ERROR")


def test_list_filter_pagination_and_validation(api):
    ids = [new_incident(api, f"i{i}", p)["incident_id"] for i, p in enumerate(["HIGH", "LOW", "HIGH", "MEDIUM", "LOW"])]
    call(api, "PATCH", f"/api/incidents/{ids[0]}/status", "responder", {"status": "ACKNOWLEDGED"})
    L = lambda q="": call(api, "GET", "/api/incidents" + q, "viewer").json()
    assert (L()["total"], L()["count"]) == (5, 5) and [i["title"] for i in L()["items"]] == ["i4", "i3", "i2", "i1", "i0"]            # newest first
    assert L("?priority=HIGH")["total"] == 2 and L("?status=ACKNOWLEDGED")["total"] == 1 and L("?priority=LOW&status=DETECTED")["total"] == 2
    p = L("?limit=2&offset=2"); assert (p["count"], p["total"], p["limit"], p["offset"]) == (2, 5, 2, 2) and [i["title"] for i in p["items"]] == ["i2", "i1"]
    for bad in ("?status=BOGUS", "?priority=URGENT", "?limit=0", "?limit=201", "?offset=-1", "?limit=abc"):
        assert_error(call(api, "GET", "/api/incidents" + bad, "viewer"), 400, "VALIDATION_ERROR")


# ============================================================ status transitions over HTTP
def test_status_patch_happy_path_returns_incident_and_committed_events(api):
    iid = new_incident(api)["incident_id"]
    r = call(api, "PATCH", f"/api/incidents/{iid}/status", "responder", {"status": "ACKNOWLEDGED", "reason": "on it", "expected_version": 1})
    b = r.json(); assert r.status_code == 200 and b["incident"]["status"] == "ACKNOWLEDGED" and b["incident"]["version"] == 2
    assert [(e["event_type"], e["sequence"], e["actor"]) for e in b["events"]] == [("INCIDENT_STATUS_CHANGED", 2, "alice")] and b["events"][0]["payload"]["reason"] == "on it"


def test_invalid_transition_409_with_details_and_no_change(api, db):
    iid = new_incident(api)["incident_id"]
    r = call(api, "PATCH", f"/api/incidents/{iid}/status", "responder", {"status": "RESOLVED"})
    assert_error(r, 409, "INVALID_TRANSITION"); assert r.json()["error"]["details"] == {"from_status": "DETECTED", "to_status": "RESOLVED"} and "ACKNOWLEDGED" in r.json()["error"]["message"]
    assert call(api, "GET", f"/api/incidents/{iid}", "viewer").json()["incident"]["version"] == 1
    assert n(db, "audit_log", f"incident_id='{iid}' AND result='REJECTED'") == 1                                  # rejection audited even though the request failed


def test_stale_version_409_with_current_version(api, db):
    iid = new_incident(api)["incident_id"]
    assert call(api, "PATCH", f"/api/incidents/{iid}/status", "responder", {"status": "ACKNOWLEDGED", "expected_version": 1}).status_code == 200
    r = call(api, "PATCH", f"/api/incidents/{iid}/status", "responder2", {"status": "ACKNOWLEDGED", "expected_version": 1})   # bob acts on stale data
    assert_error(r, 409, "VERSION_CONFLICT") and r.json()["error"]["details"] == {"current_version": 2}
    assert n(db, "audit_log", f"incident_id='{iid}' AND result='CONFLICT'") == 1


@pytest.mark.parametrize("body", [{"status": "DONE"}, {}, {"status": "ACKNOWLEDGED", "expected_version": 0}, {"status": "ACKNOWLEDGED", "x": 1}])
def test_status_patch_validation_400(api, body):
    assert_error(call(api, "PATCH", f"/api/incidents/{new_incident(api)['incident_id']}/status", "responder", body), 400, "VALIDATION_ERROR")


def test_status_patch_404(api):
    assert_error(call(api, "PATCH", f"/api/incidents/{U()}/status", "responder", {"status": "ACKNOWLEDGED"}), 404, "NOT_FOUND")


def test_full_lifecycle_over_http_with_evidence_gated_resolution_and_reopen(api):
    iid = new_incident(api)["incident_id"]
    S = lambda s, reason=None: call(api, "PATCH", f"/api/incidents/{iid}/status", "responder", {"status": s, **({"reason": reason} if reason else {})})
    for s in ("ACKNOWLEDGED", "TRIAGED", "INVESTIGATING", "MITIGATING", "RECOVERY_VERIFY"): assert S(s).status_code == 200
    assert_error(S("RESOLVED"), 409, "GUARD_FAILED")                                                              # a human cannot just click Resolved
    ev = lambda verified, passed=True: {"event_id": U(), "event_type": "RECOVERY_EVIDENCE", "schema_version": 1, "occurred_at": "2026-10-03T09:00:00Z", "producer": "recovery-verifier",
                                        "correlation_id": U(), "incident_id": iid, "payload": {"scenario_run_id": None, "verified": verified, "checks": [
                                            {"check": "dependency", "passed": passed, "observed_at": "2026-10-03T09:00:00Z", "detail": "edge"}]}}
    assert call(api, "POST", "/api/events", "service", ev(False, False)).json()["outcome"] == "ATTACHED"
    assert_error(S("RESOLVED"), 409, "GUARD_FAILED")                                                              # failing evidence does not count
    call(api, "POST", "/api/events", "service", ev(True))
    r = S("RESOLVED"); assert r.status_code == 200 and r.json()["incident"]["resolved_at"]
    assert_error(S("REOPENED"), 409, "GUARD_FAILED")
    call(api, "POST", "/api/events", "service", ev(False, False))                                                 # regression observed
    assert_error(S("REOPENED"), 422, "REASON_REQUIRED")                                                           # evidence is there, but reopening must be explained
    r = S("REOPENED", "dependency check failed after resolution"); assert r.status_code == 200 and r.json()["incident"]["status"] == "REOPENED" and r.json()["incident"]["resolved_at"] is None


# ============================================================ timeline
def test_timeline_order_catch_up_and_paging(api):
    iid = new_incident(api)["incident_id"]
    for s in ("ACKNOWLEDGED", "TRIAGED", "INVESTIGATING"): call(api, "PATCH", f"/api/incidents/{iid}/status", "responder", {"status": s})
    T = lambda q="": call(api, "GET", f"/api/incidents/{iid}/timeline{q}", "viewer").json()
    full = T(); assert [e["sequence"] for e in full["events"]] == [1, 2, 3, 4] and full["last_sequence"] == 4 and full["has_more"] is False
    assert [e["sequence"] for e in T("?after_sequence=2")["events"]] == [3, 4]                                      # reconnect catch-up primitive
    p = T("?limit=2"); assert [e["sequence"] for e in p["events"]] == [1, 2] and p["has_more"] is True
    p2 = T(f"?after_sequence={p['events'][-1]['sequence']}&limit=2"); assert [e["sequence"] for e in p2["events"]] == [3, 4] and p2["has_more"] is False
    for e in full["events"]:
        contracts.validate_event({**{k: e[k] for k in ("event_id", "event_type", "schema_version", "occurred_at", "producer", "correlation_id", "payload")}, "incident_id": iid})
    for bad in ("?limit=0", "?limit=1001", "?after_sequence=-1"):
        assert_error(call(api, "GET", f"/api/incidents/{iid}/timeline{bad}", "viewer"), 400, "VALIDATION_ERROR")
    assert_error(call(api, "GET", f"/api/incidents/{U()}/timeline", "viewer"), 404, "NOT_FOUND")


# ============================================================ event ingestion over HTTP (Gate A through the API)
def test_GATE_A_over_http(api, db):
    ev = GOLDEN()
    r = call(api, "POST", "/api/events", "service", ev)
    assert r.status_code == 201 and r.json()["outcome"] == "CREATED" and r.json()["committed_sequences"] == [1, 2]
    iid = r.json()["incident_id"]
    inc = call(api, "GET", f"/api/incidents/{iid}", "viewer").json()["incident"]
    assert inc["status"] == "DETECTED" and inc["priority_source"] == "provisional_anomaly_severity" and inc["title"] == "request_latency_ms anomaly on ii-product-service"
    again = call(api, "POST", "/api/events", "service", ev)
    assert again.status_code == 200 and again.json()["outcome"] == "DUPLICATE" and again.json()["incident_id"] == iid
    assert n(db, "incidents") == 1 and len(call(api, "GET", f"/api/incidents/{iid}/anomalies", "viewer").json()["items"]) == 1


def test_event_rejections_are_400_409_and_still_audited_and_persisted(api, db):
    bad = GOLDEN(); del bad["payload"]["reason"]
    assert_error(call(api, "POST", "/api/events", "service", bad), 400, "CONTRACT_VIOLATION")
    assert (n(db, "raw_events", "status='REJECTED'"), n(db, "audit_log", "action='INGEST_EVENT' AND result='REJECTED'"), n(db, "incidents")) == (1, 1, 0)   # committed despite the 400
    v2 = GOLDEN(); v2["event_id"] = U(); v2["schema_version"] = 2
    assert_error(call(api, "POST", "/api/events", "service", v2), 400, "UNSUPPORTED_SCHEMA_VERSION")
    ok = call(api, "POST", "/api/events", "service", GOLDEN())                                                  # corrected resubmission under the SAME id
    assert ok.status_code == 201 and ok.json()["outcome"] == "CREATED"
    t = GOLDEN(); t["payload"]["observed_value"] = 1.0
    assert_error(call(api, "POST", "/api/events", "service", t), 409, "IDEMPOTENCY_CONFLICT")
    assert n(db, "audit_log", "action='INGEST_EVENT' AND result='CONFLICT'") == 1                              # conflict audit survives the error response
    assert_error(call(api, "POST", "/api/events", "service", []), 400, "VALIDATION_ERROR")
    assert n(db, "incidents") == 1


def test_event_for_unknown_incident_is_404(api, db):
    ex = json.loads((ROOT / "shared/contracts/examples/event_rca_result.valid.json").read_text()); ex.update(event_id=U(), incident_id=U())
    assert_error(call(api, "POST", "/api/events", "service", ex), 404, "NOT_FOUND") and n(db, "raw_events") == 0


# ============================================================ OpenAPI contract
def test_openapi_document_matches_committed_file(api):
    committed = json.loads((ROOT / "docs/contracts/openapi.json").read_text())
    assert json.loads(json.dumps(api.app.openapi(), sort_keys=True)) == committed, "API changed: run `make openapi` and review the diff"


def test_ordinary_4xx_responses_never_surface_as_server_exceptions_or_tracebacks(db, pg_url, caplog):
    """Regression (found by the live uvicorn run): a generic Exception handler makes Starlette re-raise AFTER responding, so every 4xx
    was logged as a crash. With raise_server_exceptions=True the old code would raise here."""
    import logging
    from fastapi.testclient import TestClient
    from api_helpers import PRINCIPALS
    with TestClient(create_app(Settings(database_url=pg_url, tokens=PRINCIPALS)), raise_server_exceptions=True) as c, caplog.at_level(logging.DEBUG):
        iid = new_incident(c)["incident_id"]
        assert call(c, "GET", "/api/incidents", None).status_code == 401
        assert call(c, "PATCH", f"/api/incidents/{iid}/status", "viewer", {"status": "ACKNOWLEDGED"}).status_code == 403
        assert call(c, "GET", f"/api/incidents/{U()}", "viewer").status_code == 404
        assert call(c, "PATCH", f"/api/incidents/{iid}/status", "responder", {"status": "RESOLVED"}).status_code == 409
        assert call(c, "PATCH", f"/api/incidents/{iid}/status", "responder", {"status": "ACKNOWLEDGED", "expected_version": 9}).status_code == 409
        assert call(c, "POST", "/api/incidents", "responder", {"title": ""}, key=K()).status_code == 400
        bad = GOLDEN(); del bad["payload"]["reason"]
        assert call(c, "POST", "/api/events", "service", bad).status_code == 400
    assert not [r for r in caplog.records if r.exc_info], [r.getMessage() for r in caplog.records if r.exc_info]
