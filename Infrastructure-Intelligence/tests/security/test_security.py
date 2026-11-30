"""Stage 21 - security layer. Black-box tests against the real API: hostile input never reaches a 500, identity comes only from the token, nothing is served outside the UI
directory, secrets are not in the repo, and no code path can run an arbitrary command. (Stage 22 adds new controls; these pin what already exists.)"""
import json, re, subprocess, threading, time
from pathlib import Path

import pytest
from api_helpers import K, ROOT, TOK, U, assert_error, call, make_client, new_incident

SERVICES = [ROOT / "services", ROOT / "agents", ROOT / "shared" / "python", ROOT / "scripts"]
HOSTILE = ["'; DROP TABLE incidents;--", "\x00", "a\x00b", "../../etc/passwd", "<script>alert(1)</script>", "${jndi:ldap://x}", "A" * 100_000, "\u202e\U0001f4a9", "{{7*7}}", "%s%s%s%n", "null", ""]


@pytest.fixture
def api(db, pg_url):
    with make_client(pg_url) as c:
        yield c


def rows(db, sql, *a): return db.execute(sql, a).fetchall()


# ------------------------------------------------------------------ input hardening
def _routes(api):
    return [(m.upper(), p) for p, ops in api.app.openapi()["paths"].items() for m in ops if p != "/health"]


def test_no_endpoint_returns_5xx_for_hostile_path_parameters_query_strings_or_bodies(api, db):
    """Every documented endpoint x hostile values, as the most privileged principal. A 5xx is an unhandled bug; a 4xx is the correct answer."""
    seen, bad = 0, []
    for method, path in _routes(api):
        for h in HOSTILE:
            enc = __import__("urllib.parse", fromlist=["quote"]).quote(h, safe="")
            url = re.sub(r"\{[^}]+\}", enc if len(h) < 200 else "x", path)
            for body in ({"title": h, "body": h, "reason": h, "status": h, "question": h, "parameters": {h[:20]: h}}, [h], h, None):
                kw = {"json": body} if body is not None else {}
                r = api.request(method, url + "?limit=" + enc[:50] + "&verdict=" + enc[:50] + "&since=" + enc[:50], headers={"Authorization": "Bearer " + TOK["admin"], "Idempotency-Key": K()}, **kw)
                seen += 1
                if r.status_code >= 500: bad.append((method, path, repr(h[:25]), type(body).__name__, r.status_code, r.text[:120]))
    assert seen > 1500
    assert not bad, bad[:10]
    assert db.execute("SELECT count(*) c FROM incidents").fetchone()["c"] >= 0                        # tables still exist (the DROP did not run)


def test_sql_metacharacters_are_stored_and_returned_literally(api, db):
    evil = "x'); DROP TABLE comments;--"
    inc = new_incident(api, title=evil)
    r = call(api, "POST", f"/api/incidents/{inc['incident_id']}/comments", "responder", {"body": evil}, key=K()); assert r.status_code == 201, r.text
    assert call(api, "GET", f"/api/incidents/{inc['incident_id']}", "viewer").json()["incident"]["title"] == evil
    assert [c["body"] for c in call(api, "GET", f"/api/incidents/{inc['incident_id']}/comments", "viewer").json()["items"]] == [evil]
    assert rows(db, "SELECT count(*) c FROM comments")[0]["c"] == 1


def test_oversized_and_malformed_bodies_are_400_never_500(api):
    inc = new_incident(api)
    for path, body in ((f"/api/incidents/{inc['incident_id']}/comments", {"body": "x" * 4001}), ("/api/incidents", {"title": "t" * 201, "priority": "HIGH"})):
        assert_error(call(api, "POST", path, "responder", body, key=K()), 400, "VALIDATION_ERROR")
    r = api.post("/api/incidents", content=b"{not json", headers={"Authorization": "Bearer " + TOK["responder"], "Content-Type": "application/json", "Idempotency-Key": K()})
    assert_error(r, 400, "VALIDATION_ERROR")
    r = api.post("/api/incidents", content=b"\xff\xfe\x00", headers={"Authorization": "Bearer " + TOK["responder"], "Content-Type": "application/json", "Idempotency-Key": K()})
    assert r.status_code == 400


def test_error_responses_never_leak_internals(api):
    for r in (call(api, "GET", "/api/incidents/not-a-uuid", "viewer"), call(api, "GET", f"/api/incidents/{U()}", "viewer"), call(api, "POST", "/api/incidents", "responder", {}, key=K()), call(api, "GET", "/nope", "viewer")):
        t = r.text
        assert "Traceback" not in t and "psycopg" not in t and "/home/" not in t and "File \"" not in t and "SELECT " not in t, t


# ------------------------------------------------------------------ identity and authorisation
def test_identity_comes_only_from_the_token_never_from_headers_or_body(api, db):
    spoof = {"X-Actor": "root", "X-Role": "admin", "X-User": "root", "X-Forwarded-User": "root", "X-Forwarded-For": "127.0.0.1", "X-Original-User": "root"}
    r = api.request("POST", "/api/incidents", json={"title": "spoof", "priority": "LOW", "actor": "root", "created_by": "root", "role": "admin"},
                    headers={"Authorization": "Bearer " + TOK["responder"], "Idempotency-Key": K(), **spoof})
    assert r.status_code in (201, 400), r.text
    if r.status_code == 201:
        assert r.json()["incident"]["created_by"] == "alice"
    r = api.request("POST", "/api/actions/%s/approve" % U(), json={}, headers={"Authorization": "Bearer " + TOK["viewer"], "Idempotency-Key": K(), **spoof})
    assert r.status_code == 403
    assert rows(db, "SELECT count(*) c FROM audit_log WHERE action='AUTHZ_DENIED' AND actor='vera'")[0]["c"] >= 1                       # denial is attributed to the TOKEN's actor


def test_a_denied_request_is_audited_and_changes_nothing(api, db):
    inc = new_incident(api)
    before = rows(db, "SELECT last_sequence, status FROM incidents WHERE id=%s", inc["incident_id"])[0]
    r = call(api, "PATCH", f"/api/incidents/{inc['incident_id']}/status", "viewer", {"status": "ACKNOWLEDGED"}, key=K())
    assert_error(r, 403, "FORBIDDEN")
    assert rows(db, "SELECT last_sequence, status FROM incidents WHERE id=%s", inc["incident_id"])[0] == before
    assert rows(db, "SELECT count(*) c FROM audit_log WHERE action='AUTHZ_DENIED' AND actor='vera'")[0]["c"] >= 1


def test_the_machine_role_cannot_reach_human_or_privileged_operations(api):
    inc = new_incident(api)
    for method, path, body in (("POST", f"/api/incidents/{inc['incident_id']}/comments", {"body": "x"}), ("PATCH", f"/api/incidents/{inc['incident_id']}/status", {"status": "ACKNOWLEDGED"}),
                               ("POST", "/api/scenarios/F01/runs", {"parameters": {}, "reason": "x"}), ("POST", f"/api/actions/{U()}/approve", {}), ("POST", f"/api/actions/{U()}/execute", {})):
        assert call(api, method, path, "service", body, key=K()).status_code == 403, (method, path)


def test_an_idempotency_key_cannot_replay_another_principals_response(api):
    k = K()
    a = call(api, "POST", "/api/incidents", "responder", {"title": "mine", "priority": "LOW"}, key=k); assert a.status_code == 201
    b = call(api, "POST", "/api/incidents", "responder2", {"title": "mine", "priority": "LOW"}, key=k)
    assert b.status_code == 201 and b.json()["incident"]["incident_id"] != a.json()["incident"]["incident_id"]               # scoped by actor: a second user gets their own incident, not the first user's


def test_authentication_is_constant_shape_and_tokens_never_reach_the_audit_log(api, db):
    secret = "tok-secret-should-never-be-logged-0001"
    r = api.get("/api/incidents", headers={"Authorization": "Bearer " + secret}); assert_error(r, 401, "UNAUTHENTICATED")
    assert secret not in r.text
    assert secret not in json.dumps([dict(x, created_at=str(x["created_at"]), id=str(x["id"]), incident_id=str(x["incident_id"])) for x in rows(db, "SELECT * FROM audit_log")])


# ------------------------------------------------------------------ WebSocket
def test_websocket_needs_a_valid_first_message_and_cannot_mutate(api):
    from starlette.websockets import WebSocketDisconnect
    inc = new_incident(api)
    for first in (None, {"type": "hello"}, {"type": "auth", "token": "nope"}, {"type": "auth", "token": 5}):
        with pytest.raises(WebSocketDisconnect) as ei:
            with api.websocket_connect(f"/ws/incidents/{inc['incident_id']}") as ws:
                if first is not None: ws.send_json(first)
                ws.receive_json(); ws.receive_json()
        assert ei.value.code in (4401, 4403, 1008, 1000, 1011), ei.value.code
    with api.websocket_connect(f"/ws/incidents/{inc['incident_id']}") as ws:                                         # authenticated viewer sends a command-shaped message: nothing changes
        ws.send_json({"type": "auth", "token": TOK["viewer"]})
        ws.send_json({"type": "transition", "status": "RESOLVED"}); ws.send_json({"type": "comment", "body": "x"})
    assert call(api, "GET", f"/api/incidents/{inc['incident_id']}", "viewer").json()["incident"]["status"] == "DETECTED"


# ------------------------------------------------------------------ static files
@pytest.mark.parametrize("path", ["/ui/../../etc/passwd", "/ui/%2e%2e/%2e%2e/etc/passwd", "/ui/..%2f..%2fetc/passwd", "/ui//etc/passwd", "/ui/%00", "/ui/.env", "/ui/../.env", "/ui/..%5c..%5c.env"])
def test_static_mount_never_serves_files_outside_the_ui_directory(api, path):
    r = api.get(path)
    assert "root:" not in r.text and "II_API_TOKENS" not in r.text and "tok-" not in r.text and r.status_code in (200, 400, 404, 307)


# ------------------------------------------------------------------ repo hygiene
def _tracked():
    out = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True).stdout.split("\n")
    return [ROOT / f for f in out if f and (ROOT / f).is_file()]


def test_no_secret_shaped_strings_are_committed():
    pats = [r"AKIA[0-9A-Z]{16}", r"-----BEGIN (RSA |EC |OPENSSH )?PRIVATE KEY-----", r"ghp_[A-Za-z0-9]{30,}", r"sk-[A-Za-z0-9]{32,}", r"xox[baprs]-[A-Za-z0-9-]{10,}", r"AIza[0-9A-Za-z_-]{35}"]
    hits = []
    for f in _tracked():
        if f.suffix in (".zip", ".png", ".jpg", ".pdf", ".gz"): continue
        try: t = f.read_text(errors="ignore")
        except OSError: continue
        hits += [f"{f.relative_to(ROOT)}: {p}" for p in pats if re.search(p, t)]
    assert not hits, hits


def test_dotenv_is_not_tracked_and_the_example_has_only_placeholders():
    tracked = {str(f.relative_to(ROOT)) for f in _tracked()}
    assert ".env" not in tracked and ".env.example" in tracked
    for line in (ROOT / ".env.example").read_text().splitlines():
        if re.match(r"^[A-Z_]*(TOKEN|SECRET|PASSWORD|KEY)[A-Z_]*=", line):
            v = line.split("=", 1)[1].strip()
            assert v == "" or re.search(r"change|example|placeholder|replace|your|xxx|dev", v, re.I), line


# ------------------------------------------------------------------ no arbitrary execution
def test_no_service_code_can_run_an_arbitrary_command_or_evaluate_input():
    bad = []
    for base in SERVICES:
        for f in base.rglob("*.py"):
            t = f.read_text()
            for i, line in enumerate(t.splitlines(), 1):
                s = line.split("#")[0]
                if re.search(r"shell\s*=\s*True|os\.system\(|os\.popen\(|\beval\(|\bexec\(|__import__\(|pickle\.loads?\(|yaml\.load\(", s): bad.append(f"{f.relative_to(ROOT)}:{i}: {line.strip()[:80]}")
    assert not bad, bad
