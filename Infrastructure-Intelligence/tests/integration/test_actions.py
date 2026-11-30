"""Stage 13 - allowlisted actions: validation, approval, expiry, execution safety, audit, DB enforcement."""
import subprocess, threading, time, urllib.error
from datetime import datetime, timedelta, timezone

import psycopg
import pytest
from api_helpers import K, assert_error, call, make_client, new_incident
from ii_platform.actions import catalog
from ii_platform.actions.executor import Executor, build_argv
from ii_shared import contracts

n = lambda db, t, w="true": db.execute(f"SELECT count(*) c FROM {t} WHERE {w}").fetchone()["c"]


class Clock:
    def __init__(self): self.now = datetime.now(timezone.utc)
    def __call__(self): return self.now
    def advance(self, **kw): self.now = self.now + timedelta(**kw)


class Runner:
    def __init__(self, rc=0, delay=0.0, exc=None, err=""):
        self.calls, self.rc, self.delay, self.exc, self.err, self.lock = [], rc, delay, exc, err, threading.Lock()
    def __call__(self, argv, **kw):
        with self.lock: self.calls.append((list(argv), kw))
        if self.delay: time.sleep(self.delay)
        if self.exc: raise self.exc
        return subprocess.CompletedProcess(argv, self.rc, stdout="", stderr=self.err)


class Http:
    def __init__(self, code=200, exc=None): self.code, self.exc, self.urls = code, exc, []
    def __call__(self, req, timeout=None):
        self.urls.append((req.full_url, req.get_method(), timeout))
        if self.exc: raise self.exc
        if self.code >= 400: raise urllib.error.HTTPError(req.full_url, self.code, "x", {}, None)
        class R:
            status = self.code
            def __enter__(s): return s
            def __exit__(s, *a): return False
        return R()


@pytest.fixture
def env(db, pg_url):
    clock, runner, http = Clock(), Runner(), Http()
    ex = Executor(mode="live", runner=runner, http_open=http)
    with make_client(pg_url, executor=ex, clock=clock) as c:
        yield type("Env", (), {"api": c, "clock": clock, "runner": runner, "http": http, "db": db})


@pytest.fixture
def iid(env):
    return new_incident(env.api)["incident_id"]


def req(env, iid, atype="RESTART_SERVICE", params=None, role="responder", reason="pool wait stays high", key=True):
    params = {"service_id": "ii-product-service"} if params is None else params
    return call(env.api, "POST", f"/api/incidents/{iid}/actions", role, {"action_type": atype, "parameters": params, "reason": reason}, key=K() if key else None)


def ok_req(env, iid, **kw):
    r = req(env, iid, **kw); assert r.status_code == 201, r.text
    return r.json()["action"]


def act(env, aid, verb, role, body=None):
    return call(env.api, "POST", f"/api/actions/{aid}/{verb}", role, body, key=K() if verb != "execute" else None)


def approved_medium(env, iid, **kw):
    a = ok_req(env, iid, **kw)
    r = act(env, a["action_id"], "approve", "admin"); assert r.status_code == 200, r.text
    return r.json()["action"]


# ================================================================ catalog + validation (pure)
def test_catalog_declares_everything_needed_for_safety():
    c = catalog.catalog()
    assert set(c["actions"]) == {"RUN_HEALTH_CHECK", "RESTART_SERVICE", "RESTART_DATABASE", "FLUSH_CACHE"}
    for k, s in c["actions"].items():
        assert s["risk_level"] in ("low", "medium", "high") and (s["risk_level"] == "low") == s["read_only"], k
        assert s["parameters_schema"]["additionalProperties"] is False and s["targets"] and all(catalog.SERVICE_RE.match(t) for t in s["targets"]), k
        assert 0 < s["execution_timeout_seconds"] <= c["limits"]["max_execution_seconds"] and 0 < s["approval_ttl_seconds"] <= 3600, k
        assert isinstance(s["reversible"], bool) and s["reversal"], k                     # reversibility is stated, never implied
        for name, prop in s["parameters_schema"]["properties"].items():
            if prop["type"] == "integer":
                assert "minimum" in prop and "maximum" in prop, f"{k}.{name} must be bounded"
    assert all(not s["reversible"] for s in c["actions"].values())                         # honest: none of these can be undone


def test_validate_applies_defaults_and_returns_complete_parameters():
    clean, s = catalog.validate("RESTART_SERVICE", {"service_id": "ii-product-service"})
    assert clean == {"service_id": "ii-product-service", "grace_seconds": 10} and s["risk_level"] == "medium"


@pytest.mark.parametrize("atype,params,exc", [
    ("DROP_DATABASE", {"service_id": "ii-postgres"}, catalog.UnknownActionType),
    ("restart_service", {"service_id": "ii-product-service"}, catalog.UnknownActionType),
    ("", {}, catalog.UnknownActionType),
    ("RESTART_SERVICE", {"service_id": "ii-product-service", "command": "rm -rf /"}, catalog.InvalidActionParameters),
    ("RESTART_SERVICE", {"service_id": "ii-product-service", "argv": ["sh"]}, catalog.InvalidActionParameters),
    ("RESTART_SERVICE", {}, catalog.InvalidActionParameters),
    ("RESTART_SERVICE", {"service_id": 7}, catalog.InvalidActionParameters),
    ("RESTART_SERVICE", {"service_id": "ii-product-service", "grace_seconds": 31}, catalog.InvalidActionParameters),
    ("RESTART_SERVICE", {"service_id": "ii-product-service", "grace_seconds": -1}, catalog.InvalidActionParameters),
    ("RESTART_SERVICE", {"service_id": "ii-product-service", "grace_seconds": True}, catalog.InvalidActionParameters),
    ("RESTART_SERVICE", {"service_id": "ii-product-service", "grace_seconds": "10"}, catalog.InvalidActionParameters),
    ("RESTART_SERVICE", {"service_id": "ii-product-service", "grace_seconds": 1.5}, catalog.InvalidActionParameters),
    ("RESTART_SERVICE", "ii-product-service", catalog.InvalidActionParameters),
    ("RESTART_SERVICE", None, catalog.InvalidActionParameters),
    ("RESTART_SERVICE", {"service_id": "ii-postgres"}, catalog.TargetNotAllowed),                  # a DB is not a stateless service
    ("RESTART_DATABASE", {"service_id": "ii-product-service"}, catalog.TargetNotAllowed),
    ("FLUSH_CACHE", {"service_id": "ii-postgres"}, catalog.TargetNotAllowed),
    ("RUN_HEALTH_CHECK", {"service_id": "ii-postgres"}, catalog.TargetNotAllowed),
    ("RESTART_SERVICE", {"service_id": "ii-product-service; rm -rf /"}, catalog.TargetNotAllowed),
    ("RESTART_SERVICE", {"service_id": "$(reboot)"}, catalog.TargetNotAllowed),
    ("RESTART_SERVICE", {"service_id": "-f"}, catalog.TargetNotAllowed),
    ("RESTART_SERVICE", {"service_id": "--privileged"}, catalog.TargetNotAllowed),
    ("RESTART_SERVICE", {"service_id": "ii-product-service\n"}, catalog.TargetNotAllowed),
    ("RESTART_SERVICE", {"service_id": "../../etc/passwd"}, catalog.TargetNotAllowed),
    ("RESTART_SERVICE", {"service_id": "some-other-container"}, catalog.TargetNotAllowed),
])
def test_validate_rejects_everything_outside_the_allowlist(atype, params, exc):
    with pytest.raises(exc):
        catalog.validate(atype, params)


def test_build_argv_is_a_fixed_template_per_action():
    assert build_argv("RESTART_SERVICE", {"service_id": "ii-order-service", "grace_seconds": 5}) == ["docker", "restart", "-t", "5", "ii-order-service"]
    assert build_argv("RESTART_DATABASE", {"service_id": "ii-postgres", "grace_seconds": 20}) == ["docker", "restart", "-t", "20", "ii-postgres"]
    assert build_argv("FLUSH_CACHE", {"service_id": "ii-redis"}) == ["docker", "exec", "ii-redis", "redis-cli", "FLUSHALL"]
    assert build_argv("RUN_HEALTH_CHECK", {"service_id": "ii-frontend"}) is None
    for bad in ({"service_id": "-rf", "grace_seconds": 1}, {"service_id": "a b", "grace_seconds": 1}, {"service_id": "ii-product-service", "grace_seconds": 99}, {"service_id": "ii-product-service", "grace_seconds": True}):
        with pytest.raises(ValueError):
            build_argv("RESTART_SERVICE", bad)
    with pytest.raises(ValueError):
        build_argv("RUN_ANYTHING", {"service_id": "ii-product-service"})


# ================================================================ executor
def test_executor_dry_run_is_the_default_and_never_runs_a_mutating_command(monkeypatch):
    monkeypatch.delenv("II_ACTIONS_MODE", raising=False)
    r = Runner(); ex = Executor(runner=r)
    res = ex.run("RESTART_SERVICE", {"service_id": "ii-product-service", "grace_seconds": 10}, 45)
    assert ex.mode == "dry_run" and r.calls == [] and (res.ok, res.mode, res.effects_applied) == (True, "dry_run", False)
    assert "DRY RUN" in res.summary and "nothing was changed" in res.summary and "docker restart -t 10 ii-product-service" in res.summary


def test_executor_rejects_unknown_mode(monkeypatch):
    with pytest.raises(RuntimeError):
        Executor(mode="yolo")
    monkeypatch.setenv("II_ACTIONS_MODE", "sudo")
    with pytest.raises(RuntimeError):
        Executor()


def test_executor_live_uses_list_argv_no_shell_and_a_bounded_timeout():
    r = Runner(); ex = Executor(mode="live", runner=r)
    res = ex.run("RESTART_SERVICE", {"service_id": "ii-product-service", "grace_seconds": 10}, 9999)
    (argv, kw), = r.calls
    assert argv == ["docker", "restart", "-t", "10", "ii-product-service"] and isinstance(argv, list)
    assert kw["shell"] is False and kw["timeout"] == catalog.catalog()["limits"]["max_execution_seconds"]
    assert res.ok and res.effects_applied and "NOT recovery" in res.summary


@pytest.mark.parametrize("runner,expect", [
    (Runner(rc=1, err="no such container"), "exit 1"),
    (Runner(exc=subprocess.TimeoutExpired("docker", 5)), "timed out"),
    (Runner(exc=FileNotFoundError()), "executable not found"),
    (Runner(exc=PermissionError("denied")), "PermissionError"),
])
def test_executor_failures_are_failures_never_success(runner, expect):
    res = Executor(mode="live", runner=runner).run("FLUSH_CACHE", {"service_id": "ii-redis"}, 5)
    assert res.ok is False and res.effects_applied is False and expect in (res.error or "")


def test_health_check_is_a_read_only_get_to_the_configured_probe_even_in_dry_run():
    h = Http(200); res = Executor(mode="dry_run", http_open=h).run("RUN_HEALTH_CHECK", {"service_id": "ii-product-service"}, 10)
    assert res.ok and res.effects_applied is False and h.urls == [("http://localhost:4001/health", "GET", 10.0)]
    assert not Executor(mode="live", http_open=Http(503)).run("RUN_HEALTH_CHECK", {"service_id": "ii-product-service"}, 10).ok
    assert not Executor(mode="live", http_open=Http(exc=ConnectionRefusedError("refused"))).run("RUN_HEALTH_CHECK", {"service_id": "ii-order-service"}, 10).ok
    assert "no health endpoint" in Executor(mode="live", http_open=Http()).run("RUN_HEALTH_CHECK", {"service_id": "ii-postgres"}, 10).summary


# ================================================================ no arbitrary command surface
def test_no_endpoint_accepts_a_command(env):
    app = env.api.app
    banned = ("shell", "run-any", "run_any", "command", "cmd", "exec/", "eval", "script", "bash", "terminal")
    def walk(routes, prefix=""):
        out = []
        for r in routes:
            sub = getattr(r, "routes", None) or getattr(getattr(r, "original_router", None), "routes", None)
            if hasattr(r, "path") and not sub:
                out.append(prefix + r.path)
            elif sub:
                out += walk(sub, prefix)
        return out
    paths = walk(app.routes)
    assert len(paths) > 30 and "/api/actions/{action_id}/approve" in paths, paths            # guards against a vacuous check
    assert not [p for p in paths if any(b in p.lower().replace("evaluations", "") for b in banned)], paths   # /api/evaluations is the read-only metrics view (Stage 20), not "eval"
    assert [p for p in paths if "execute" in p] == ["/api/actions/{action_id}/execute"]
    schema = app.openapi()
    def fields(node, acc):
        if isinstance(node, dict):
            for k, v in node.items():
                if k == "properties" and isinstance(v, dict): acc.update(v.keys())
                fields(v, acc)
        elif isinstance(node, list):
            for v in node: fields(v, acc)
        return acc
    for name in ("RequestAction", "ApproveAction", "RejectAction"):
        props = set(schema["components"]["schemas"][name].get("properties", {}))
        assert not props & {"command", "cmd", "argv", "shell", "script", "args", "exec"}, (name, props)
    assert set(schema["components"]["schemas"]["ApproveAction"].get("properties", {})) == set()


def test_command_fields_in_any_body_are_rejected_and_store_nothing(env, iid):
    for body in ({"action_type": "RESTART_SERVICE", "parameters": {"service_id": "ii-product-service"}, "reason": "x", "command": "docker rm -f $(docker ps -aq)"},
                 {"action_type": "RESTART_SERVICE", "parameters": {"service_id": "ii-product-service", "command": "sh"}, "reason": "x"},
                 {"command": "rm -rf /"}, {"action_type": "sh -c reboot", "parameters": {}, "reason": "x"}):
        r = call(env.api, "POST", f"/api/incidents/{iid}/actions", "responder", body, key=K())
        assert r.status_code == 400, (body, r.text)
    assert n(env.db, "actions") == 0 and env.runner.calls == []
    a = ok_req(env, iid)
    for verb in ("approve", "execute"):
        assert act(env, a["action_id"], verb, "admin", {"command": "rm -rf /"}).status_code == 400
    assert env.runner.calls == []


# ================================================================ request
def test_request_requires_idempotency_key_reason_and_replays_exactly_once(env, iid):
    assert_error(req(env, iid, key=False), 400, "IDEMPOTENCY_KEY_REQUIRED")
    assert req(env, iid, reason="").status_code == 400 and req(env, iid, reason="   ").status_code in (400,)
    k = K(); body = {"action_type": "RESTART_SERVICE", "parameters": {"service_id": "ii-product-service"}, "reason": "r"}
    r1 = call(env.api, "POST", f"/api/incidents/{iid}/actions", "responder", body, key=k)
    r2 = call(env.api, "POST", f"/api/incidents/{iid}/actions", "responder", body, key=k)
    assert r1.status_code == r2.status_code == 201 and r2.headers["Idempotent-Replay"] == "true" and r1.json() == r2.json()
    assert n(env.db, "actions") == 1 and n(env.db, "incident_events", "event_type='ACTION_REQUESTED'") == 1


def test_request_stores_complete_validated_parameters_and_expiry(env, iid):
    a = ok_req(env, iid)
    assert a["parameters"] == {"service_id": "ii-product-service", "grace_seconds": 10} and a["status"] == "PENDING_APPROVAL" and a["risk_level"] == "medium"
    assert a["approval_policy"] == "two-person-admin" and a["approved_by"] is None and a["requested_by"] == "alice"
    exp, now = datetime.fromisoformat(a["expires_at"].replace("Z", "+00:00")), env.clock.now
    assert abs((exp - now).total_seconds() - 900) < 2


def test_low_risk_read_only_action_is_auto_approved_by_policy_and_audited(env, iid):
    a = ok_req(env, iid, atype="RUN_HEALTH_CHECK", params={"service_id": "ii-order-service"})
    assert (a["status"], a["approved_by"], a["approval_policy"], a["risk_level"]) == ("APPROVED", "policy:low-risk-auto", "low-risk-auto", "low")
    types = [e["event_type"] for e in call(env.api, "GET", f"/api/incidents/{iid}/timeline", "viewer").json()["events"]]
    assert types[-2:] == ["ACTION_REQUESTED", "ACTION_APPROVED"]


@pytest.mark.parametrize("atype,params", [("DROP_DATABASE", {"service_id": "ii-postgres"}), ("RESTART_SERVICE", {"service_id": "ii-postgres"}), ("RESTART_SERVICE", {"service_id": "x; reboot"}),
                                          ("RESTART_SERVICE", {"service_id": "ii-product-service", "grace_seconds": 500})])
def test_invalid_requests_are_400_audited_and_store_nothing(env, iid, atype, params):
    r = req(env, iid, atype=atype, params=params)
    assert r.status_code == 400 and r.json()["error"]["code"] in ("UNKNOWN_ACTION_TYPE", "INVALID_ACTION_PARAMETERS", "ACTION_TARGET_NOT_ALLOWED")
    assert n(env.db, "actions") == 0 and n(env.db, "audit_log", "action='ACTION_REQUESTED' AND result='REJECTED'") == 1
    assert n(env.db, "incident_events", "event_type LIKE 'ACTION_%'") == 0


def test_request_for_unknown_incident_is_404_and_inactive_incident_is_409(env, iid):
    assert_error(req(env, "00000000-0000-4000-8000-0000000000aa"), 404, "NOT_FOUND")
    assert call(env.api, "PATCH", f"/api/incidents/{iid}/status", "responder", {"status": "FALSE_POSITIVE"}).status_code == 200
    assert_error(req(env, iid), 409, "INCIDENT_NOT_ACTIVE")
    assert n(env.db, "actions") == 0


def test_duplicate_open_request_is_409_pointing_at_the_existing_one_until_it_is_closed(env, iid):
    a = ok_req(env, iid)
    r = req(env, iid); assert_error(r, 409, "DUPLICATE_ACTION") and r.json()["error"]["details"]["existing_action_id"] == a["action_id"]
    assert req(env, iid, params={"service_id": "ii-order-service"}).status_code == 201          # different target is a different action
    assert act(env, a["action_id"], "reject", "admin", {"reason": "not needed"}).status_code == 200
    assert req(env, iid).status_code == 201                                                       # closed => may be requested again


def test_open_action_limit_per_incident(env, iid):
    lim = catalog.catalog()["limits"]["max_open_actions_per_incident"]
    combos = [("RESTART_SERVICE", "ii-frontend"), ("RESTART_SERVICE", "ii-api-gateway"), ("RESTART_SERVICE", "ii-product-service"), ("RESTART_SERVICE", "ii-order-service"),
              ("RESTART_DATABASE", "ii-postgres"), ("FLUSH_CACHE", "ii-redis")]
    for t, s in combos[:lim]:
        assert req(env, iid, atype=t, params={"service_id": s}).status_code == 201
    t, s = combos[lim]
    assert_error(req(env, iid, atype=t, params={"service_id": s}), 409, "ACTION_LIMIT_REACHED")


# ================================================================ approval rules
def test_medium_action_needs_a_different_admin_and_cannot_run_before_approval(env, iid):
    a = ok_req(env, iid); aid = a["action_id"]
    assert_error(act(env, aid, "execute", "responder"), 409, "INVALID_ACTION_STATE")                 # not approved yet
    assert_error(act(env, aid, "approve", "responder"), 403, "FORBIDDEN")                           # responders cannot approve
    assert_error(act(env, aid, "approve", "viewer"), 403, "FORBIDDEN")
    assert_error(act(env, aid, "approve", "service"), 403, "FORBIDDEN")                             # machine producers cannot approve
    assert env.runner.calls == [] and call(env.api, "GET", f"/api/actions/{aid}", "viewer").json()["status"] == "PENDING_APPROVAL"
    assert n(env.db, "audit_log", "action='AUTHZ_DENIED'") == 3


def test_requester_cannot_approve_their_own_action_even_as_admin(env, iid):
    a = ok_req(env, iid, role="admin")
    r = act(env, a["action_id"], "approve", "admin")
    assert_error(r, 403, "SELF_APPROVAL_FORBIDDEN")
    assert n(env.db, "audit_log", "action='ACTION_APPROVED' AND result='REJECTED'") == 1
    assert act(env, a["action_id"], "approve", "admin2").status_code == 200


def test_full_lifecycle_with_two_people(env, iid):
    before = call(env.api, "GET", f"/api/incidents/{iid}", "viewer").json()["incident"]
    a = ok_req(env, iid)                                                              # alice (responder) requests
    ap = act(env, a["action_id"], "approve", "admin"); assert ap.status_code == 200 and ap.json()["action"]["approved_by"] == "root"
    ex = act(env, a["action_id"], "execute", "responder"); assert ex.status_code == 200, ex.text
    done = ex.json()["action"]
    assert done["status"] == "SUCCEEDED" and done["executed_by"] == "alice" and done["result"]["effects_applied"] is True and done["result"]["mode"] == "live"
    assert [c[0] for c in env.runner.calls] == [["docker", "restart", "-t", "10", "ii-product-service"]]
    assert_error(act(env, a["action_id"], "execute", "responder"), 409, "INVALID_ACTION_STATE")      # exactly once
    assert len(env.runner.calls) == 1
    after = call(env.api, "GET", f"/api/incidents/{iid}", "viewer").json()["incident"]
    assert after["status"] == before["status"] == "DETECTED" and after["version"] == before["version"]   # an action is not recovery
    tl = call(env.api, "GET", f"/api/incidents/{iid}/timeline", "viewer").json()["events"]
    assert [e["event_type"] for e in tl if e["event_type"].startswith("ACTION")] == ["ACTION_REQUESTED", "ACTION_APPROVED", "ACTION_EXECUTED"]
    assert [e["sequence"] for e in tl] == list(range(1, len(tl) + 1))
    for e in tl:
        if e["event_type"].startswith("ACTION"):
            contracts.validate_event({**{k: e[k] for k in ("event_id", "event_type", "schema_version", "occurred_at", "producer", "correlation_id", "payload")}, "incident_id": iid})
    trail = call(env.api, "GET", f"/api/incidents/{iid}/audit", "viewer").json()["items"]
    assert [t["action"] for t in trail if t["action"].startswith("ACTION")] == ["ACTION_REQUESTED", "ACTION_APPROVED", "ACTION_EXECUTION_STARTED", "ACTION_EXECUTED"]
    assert {t["actor"] for t in trail if t["action"].startswith("ACTION")} == {"alice", "root"}


def test_reject_needs_a_reason_and_is_terminal(env, iid):
    a = ok_req(env, iid)
    assert act(env, a["action_id"], "reject", "admin", {}).status_code == 400
    assert act(env, a["action_id"], "reject", "admin", {"reason": "  "}).status_code in (400, 400)
    r = act(env, a["action_id"], "reject", "admin", {"reason": "dependencies are still unhealthy"}); assert r.status_code == 200
    assert r.json()["action"]["status"] == "REJECTED" and r.json()["action"]["rejection_reason"] == "dependencies are still unhealthy"
    assert_error(act(env, a["action_id"], "approve", "admin2"), 409, "INVALID_ACTION_STATE")
    assert_error(act(env, a["action_id"], "execute", "responder"), 409, "INVALID_ACTION_STATE")
    assert_error(act(env, a["action_id"], "reject", "admin2", {"reason": "again"}), 409, "INVALID_ACTION_STATE")
    assert env.runner.calls == []
    assert_error(act(env, a["action_id"], "reject", "responder", {"reason": "x"}), 403, "FORBIDDEN")


def test_approve_is_idempotent_with_a_key_and_a_second_approval_is_409(env, iid):
    a = ok_req(env, iid); k = K()
    r1 = call(env.api, "POST", f"/api/actions/{a['action_id']}/approve", "admin", None, key=k)
    r2 = call(env.api, "POST", f"/api/actions/{a['action_id']}/approve", "admin", None, key=k)
    assert r1.status_code == r2.status_code == 200 and r2.headers["Idempotent-Replay"] == "true"
    assert n(env.db, "incident_events", "event_type='ACTION_APPROVED'") == 1
    assert_error(act(env, a["action_id"], "approve", "admin2"), 409, "INVALID_ACTION_STATE")


def test_viewer_and_service_roles_can_not_request_or_execute(env, iid):
    for role in ("viewer", "service"):
        assert_error(req(env, iid, role=role), 403, "FORBIDDEN")
    a = approved_medium(env, iid)
    for role in ("viewer", "service"):
        assert_error(act(env, a["action_id"], "execute", role), 403, "FORBIDDEN")
    assert env.runner.calls == [] and call(env.api, "GET", "/api/actions/catalog", "service").status_code == 403
    assert_error(call(env.api, "POST", f"/api/incidents/{iid}/actions", None, {"action_type": "RESTART_SERVICE", "parameters": {"service_id": "ii-product-service"}, "reason": "r"}, key=K()), 401, "UNAUTHENTICATED")


def test_unknown_action_is_404(env):
    z = "00000000-0000-4000-8000-0000000000bb"
    assert call(env.api, "GET", f"/api/actions/{z}", "viewer").status_code == 404
    for verb, body in (("approve", None), ("execute", None), ("reject", {"reason": "x"})):
        assert_error(act(env, z, verb, "admin", body), 404, "NOT_FOUND")


# ================================================================ expiry (time limited)
def test_unapproved_action_expires_and_can_never_run(env, iid):
    a = ok_req(env, iid)
    env.clock.advance(seconds=901)
    assert_error(act(env, a["action_id"], "approve", "admin"), 409, "ACTION_EXPIRED")
    assert call(env.api, "GET", f"/api/actions/{a['action_id']}", "viewer").json()["status"] == "EXPIRED"
    assert_error(act(env, a["action_id"], "execute", "responder"), 409, "ACTION_EXPIRED")
    assert env.runner.calls == []
    ev = [e for e in call(env.api, "GET", f"/api/incidents/{iid}/timeline", "viewer").json()["events"] if e["event_type"] == "ACTION_EXPIRED"]
    assert len(ev) == 1 and ev[0]["actor"] == "system:action-sweeper" and ev[0]["payload"]["expired_from_status"] == "PENDING_APPROVAL"


def test_approved_but_not_executed_in_time_expires_too(env, iid):
    a = approved_medium(env, iid)
    env.clock.advance(seconds=899); assert call(env.api, "GET", f"/api/actions/{a['action_id']}", "viewer").json()["status"] == "APPROVED"
    env.clock.advance(seconds=2)
    assert_error(act(env, a["action_id"], "execute", "responder"), 409, "ACTION_EXPIRED")
    assert env.runner.calls == [] and n(env.db, "incident_events", "event_type='ACTION_EXPIRED' AND payload->>'expired_from_status'='APPROVED'") == 1


def test_expired_action_can_be_requested_again(env, iid):
    ok_req(env, iid); env.clock.advance(seconds=1000)
    assert req(env, iid).status_code == 201                                      # the expired one no longer counts as open / duplicate


def test_listing_applies_expiry_before_showing(env, iid):
    ok_req(env, iid); env.clock.advance(seconds=5000)
    items = call(env.api, "GET", f"/api/incidents/{iid}/actions", "viewer").json()["items"]
    assert [i["status"] for i in items] == ["EXPIRED"]


# ================================================================ execution safety
def test_concurrent_execute_runs_the_command_exactly_once(db, pg_url):
    clock, runner = Clock(), Runner(delay=0.4)
    with make_client(pg_url, executor=Executor(mode="live", runner=runner), clock=clock) as c:
        e = type("E", (), {"api": c, "clock": clock, "runner": runner, "db": db})
        iid = new_incident(c)["incident_id"]; a = approved_medium(e, iid)
        out = []
        def go(): out.append(act(e, a["action_id"], "execute", "responder").status_code)
        ts = [threading.Thread(target=go) for _ in range(8)]
        [t.start() for t in ts]; [t.join() for t in ts]
    assert sorted(out) == [200] + [409] * 7 and len(runner.calls) == 1
    assert n(db, "incident_events", "event_type='ACTION_EXECUTED'") == 1


def test_failed_command_is_FAILED_and_never_implies_recovery(db, pg_url):
    clock, runner = Clock(), Runner(rc=125, err="Error: No such container")
    with make_client(pg_url, executor=Executor(mode="live", runner=runner), clock=clock) as c:
        e = type("E", (), {"api": c, "clock": clock, "runner": runner, "db": db})
        iid = new_incident(c)["incident_id"]; a = approved_medium(e, iid)
        r = act(e, a["action_id"], "execute", "responder"); assert r.status_code == 200
        res = r.json()["action"]
        assert res["status"] == "FAILED" and "exit 125" in res["result"]["error"] and res["result"]["effects_applied"] is False
        assert call(c, "GET", f"/api/incidents/{iid}", "viewer").json()["incident"]["status"] == "DETECTED"
        assert n(db, "audit_log", "action='ACTION_EXECUTED' AND result='FAILED'") == 1


def test_an_executor_that_crashes_still_settles_the_claim(db, pg_url):
    class Boom(Executor):
        def run(self, *a, **k): raise RuntimeError("kaboom")
    clock = Clock()
    with make_client(pg_url, executor=Boom(mode="live"), clock=clock) as c:
        e = type("E", (), {"api": c, "clock": clock, "db": db})
        iid = new_incident(c)["incident_id"]; a = approved_medium(e, iid)
        r = act(e, a["action_id"], "execute", "responder")
        assert r.status_code == 200 and r.json()["action"]["status"] == "FAILED" and "kaboom" in r.json()["action"]["result"]["error"]


def test_dry_run_mode_never_calls_the_runner_and_says_so(db, pg_url):
    runner = Runner(); clock = Clock()
    with make_client(pg_url, executor=Executor(mode="dry_run", runner=runner), clock=clock) as c:
        e = type("E", (), {"api": c, "clock": clock, "db": db})
        iid = new_incident(c)["incident_id"]; a = approved_medium(e, iid)
        res = act(e, a["action_id"], "execute", "responder").json()["action"]
    assert runner.calls == [] and res["result"]["mode"] == "dry_run" and res["result"]["effects_applied"] is False and "DRY RUN" in res["result"]["summary"]


def test_abandoned_execution_becomes_FAILED_unknown_never_success(env, iid):
    from ii_platform.actions import service as asvc
    a = approved_medium(env, iid)
    env.db.execute("UPDATE actions SET status='EXECUTING', executed_by='alice', execution_started_at=%s WHERE id=%s", (env.clock.now, a["action_id"]))
    assert asvc.expire_due(env.db, env.clock.now + timedelta(seconds=30)) == []          # still within the execution window
    ev = asvc.expire_due(env.db, env.clock.now + timedelta(seconds=200))
    assert [e["event_type"] for e in ev] == ["ACTION_EXECUTED"]
    row = env.db.execute("SELECT status, result FROM actions WHERE id=%s", (a["action_id"],)).fetchone()
    assert row["status"] == "FAILED" and "UNKNOWN" in row["result"]["error"] and asvc.expire_due(env.db, env.clock.now + timedelta(seconds=300)) == []


def test_action_on_an_incident_that_became_inactive_will_not_run(env, iid):
    a = approved_medium(env, iid)
    assert call(env.api, "PATCH", f"/api/incidents/{iid}/status", "responder", {"status": "FALSE_POSITIVE"}).status_code == 200
    assert_error(act(env, a["action_id"], "execute", "responder"), 409, "INCIDENT_NOT_ACTIVE")
    assert env.runner.calls == []


def test_health_check_flow_uses_the_http_probe_and_records_the_result(env, iid):
    a = ok_req(env, iid, atype="RUN_HEALTH_CHECK", params={"service_id": "ii-order-service"})
    res = act(env, a["action_id"], "execute", "responder").json()["action"]
    assert res["status"] == "SUCCEEDED" and env.http.urls[0][:2] == ("http://localhost:4002/health", "GET") and env.runner.calls == [] and res["result"]["effects_applied"] is False
    env.http.code = 503
    a2 = ok_req(env, iid, atype="RUN_HEALTH_CHECK", params={"service_id": "ii-frontend"})
    assert act(env, a2["action_id"], "execute", "responder").json()["action"]["status"] == "FAILED"


def test_catalog_endpoint_documents_risk_targets_approval_and_reversibility(env):
    c = call(env.api, "GET", "/api/actions/catalog", "viewer").json()
    by = {a["action_type"]: a for a in c["actions"]}
    assert by["RUN_HEALTH_CHECK"]["risk_level"] == "low" and by["RESTART_DATABASE"]["risk_level"] == "high" and by["RESTART_DATABASE"]["approval"] == "a different admin must approve"
    assert all(a["reversible"] is False and a["reversal"] and a["targets"] for a in c["actions"])


# ================================================================ database enforcement (defence in depth)
def _insert(db, status="PENDING_APPROVAL", risk="medium", requested="alice", approved=None, atype="RESTART_SERVICE", policy=None, with_event=True):
    iid = new_incident_row(db); aid = "00000000-0000-4000-8000-0000000000c1"
    policy = policy or ("low-risk-auto" if risk == "low" else "two-person-admin")
    with db.transaction():
        db.execute("INSERT INTO actions(id,incident_id,action_type,parameters,risk_level,status,requested_by,approved_by,approved_at,expires_at,reason,approval_policy) VALUES "
                   "(%s,%s,%s,'{\"service_id\":\"ii-product-service\"}',%s,%s,%s,%s,CASE WHEN %s::text IS NULL THEN NULL ELSE now() END,now()+interval '10 min','why',%s)",
                   (aid, iid, atype, risk, status, requested, approved, approved, policy))
        if with_event:
            db.execute("UPDATE incidents SET last_sequence=last_sequence+1 WHERE id=%s", (iid,))
            db.execute("INSERT INTO incident_events(incident_id,event_id,event_type,sequence,occurred_at,payload,producer,schema_version,correlation_id) VALUES (%s,gen_random_uuid(),'ACTION_REQUESTED',1,now(),%s,'t',1,%s)",
                       (iid, psycopg.types.json.Jsonb({"action_id": aid}), iid))
    return iid, aid


def new_incident_row(db):
    iid = "00000000-0000-4000-8000-0000000000d1"
    db.execute("INSERT INTO incidents(id,title,status,priority,detected_at,response_target_minutes,response_deadline,priority_source,priority_rationale,affected_services) VALUES "
               "(%s,'t','DETECTED','HIGH',now(),10,now()+interval '10 min','manual','[]'::jsonb,'{}') ON CONFLICT DO NOTHING", (iid,))
    return iid


def test_db_refuses_an_action_without_its_durable_event(db):
    with pytest.raises(psycopg.errors.CheckViolation, match="no matching durable incident event"):
        _insert(db, with_event=False)
    assert n(db, "actions") == 0
    _insert(db)                                                                  # with the event it commits
    assert n(db, "actions") == 1


def test_db_refuses_self_approval_for_risky_actions_and_wrong_policy(db):
    with pytest.raises(psycopg.errors.CheckViolation):
        _insert(db, status="APPROVED", requested="alice", approved="alice")
    db.execute("DELETE FROM incidents")
    with pytest.raises(psycopg.errors.CheckViolation):
        _insert(db, risk="medium", policy="low-risk-auto")
    db.execute("DELETE FROM incidents")
    with pytest.raises(psycopg.errors.CheckViolation):
        _insert(db, risk="low", policy="two-person-admin")


def test_db_blocks_illegal_status_edges_mutation_of_the_request_and_changes_to_finished_actions(db):
    iid, aid = _insert(db)
    for bad in ("EXECUTING", "SUCCEEDED", "FAILED"):
        with pytest.raises(psycopg.errors.CheckViolation, match="not an allowed transition"):
            db.execute("UPDATE actions SET status=%s WHERE id=%s", (bad, aid))
    for col, val in (("action_type", "'FLUSH_CACHE'"), ("parameters", "'{\"service_id\":\"ii-postgres\"}'::jsonb"), ("risk_level", "'low'"), ("requested_by", "'mallory'"),
                     ("reason", "'other'"), ("expires_at", "now() + interval '1 year'")):
        with pytest.raises(psycopg.errors.CheckViolation):
            db.execute(f"UPDATE actions SET {col}={val} WHERE id=%s", (aid,))
    with pytest.raises(psycopg.errors.CheckViolation, match="requires|rejected|has no|reason"):
        db.execute("UPDATE actions SET status='REJECTED' WHERE id=%s", (aid,))
    assert db.execute("SELECT status FROM actions WHERE id=%s", (aid,)).fetchone()["status"] == "PENDING_APPROVAL"


def test_db_transition_table_mirrors_the_documented_lifecycle(db):
    got = {(r["from_status"], r["to_status"]) for r in db.execute("SELECT * FROM action_transitions").fetchall()}
    assert got == {("PENDING_APPROVAL", "APPROVED"), ("PENDING_APPROVAL", "REJECTED"), ("PENDING_APPROVAL", "EXPIRED"), ("APPROVED", "EXECUTING"), ("APPROVED", "EXPIRED"), ("EXECUTING", "SUCCEEDED"), ("EXECUTING", "FAILED")}


def test_a_finished_action_cannot_be_rewritten_even_with_raw_sql(env, iid):
    a = approved_medium(env, iid); act(env, a["action_id"], "execute", "responder")
    for sql in ("UPDATE actions SET status='APPROVED' WHERE id=%s", "UPDATE actions SET result='{}'::jsonb WHERE id=%s", "UPDATE actions SET executed_by='mallory' WHERE id=%s"):
        with pytest.raises(psycopg.errors.CheckViolation):
            env.db.execute(sql, (a["action_id"],))
