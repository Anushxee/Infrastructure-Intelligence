#!/usr/bin/env python3
"""Automated end-to-end demo of Infrastructure Intelligence. Everything shown is REAL output of the running system:
a scenario is injected into the (simulated) world, the real detector -> correlator -> RCA -> impact pipeline raises an incident,
and every number printed below is read back over HTTP from the API. Nothing is canned; any failed expectation exits non-zero.

  python3 scripts/demo/demo.py                       # self-contained: throw-away database + private API server, torn down at the end
  python3 scripts/demo/demo.py --serve               # same, then keep the server up so you can open the UI (Ctrl-C to stop)
  python3 scripts/demo/demo.py --pause               # wait for Enter between steps (for presenting)
  python3 scripts/demo/demo.py --scenario <id>       # choose a scenario from the catalog (default: first)
  python3 scripts/demo/demo.py --url http://127.0.0.1:8000 --admin-token ... --responder-token ... --viewer-token ...   # drive an already running server

Needs: Python 3.11+, the packages in requirements-dev.txt, and a reachable PostgreSQL (see docs/SETUP.md). Free-tier only: no paid service, no LLM key.
"""
import argparse, json, os, secrets, socket, subprocess, sys, time, urllib.error, urllib.request, uuid
from urllib.parse import quote
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PYPATH = [str(ROOT / p) for p in ("shared/python", "services/intelligence-engine", "services/incident-platform")]
B, DIM, G, R, Y, X = "\033[1m", "\033[2m", "\033[32m", "\033[31m", "\033[33m", "\033[0m"
if not sys.stdout.isatty() or os.environ.get("NO_COLOR"): B = DIM = G = R = Y = X = ""


class Demo:
    def __init__(self, url, tokens, pause=False):
        self.url, self.tok, self.pause, self.checks, self.log, self.n = url.rstrip("/"), tokens, pause, [], [], 0

    # ---- http
    def call(self, role, method, path, body=None):
        h = {"Authorization": "Bearer " + self.tok[role], "Content-Type": "application/json", "Idempotency-Key": "demo-" + uuid.uuid4().hex}
        req = urllib.request.Request(self.url + path, method=method, headers=h, data=None if body is None else json.dumps(body).encode())
        try:
            with urllib.request.urlopen(req, timeout=60) as r: return r.status, json.loads(r.read() or b"null")
        except urllib.error.HTTPError as e:
            raw = e.read()
            try: return e.code, json.loads(raw)
            except Exception: return e.code, {"raw": raw[:200].decode("utf-8", "replace")}

    def ok(self, role, method, path, body=None):
        s, d = self.call(role, method, path, body)
        if s >= 300: raise SystemExit(f"{R}FAILED{X} {method} {path} -> HTTP {s} {json.dumps(d)[:300]}")
        return d

    # ---- narration
    def step(self, title):
        self.n += 1
        if self.pause and sys.stdin.isatty(): input(f"{DIM}  [Enter to continue]{X}")
        print(f"\n{B}{self.n}. {title}{X}")

    def say(self, text): print("   " + text)
    def fact(self, k, v): print(f"   {DIM}{k:<36}{X}{v}")

    def check(self, name, cond, detail=""):
        self.checks.append({"step": self.n, "check": name, "ok": bool(cond), "detail": detail})
        print(f"   {G + '✔' if cond else R + '✘'}{X} {name}" + (f" {DIM}({detail}){X}" if detail else ""))
        return bool(cond)


def default_admin_db_url():
    """Build the disposable-demo admin URL from the repository .env settings."""
    if os.environ.get("II_TEST_PG_ADMIN_URL"):
        return os.environ["II_TEST_PG_ADMIN_URL"]
    values = {}
    env_file = ROOT / ".env"
    if env_file.is_file():
        for raw in env_file.read_text().splitlines():
            line = raw.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                values[key.strip()] = value.strip().strip("\"'")
    user = values.get("POSTGRES_USER", "ii")
    password = values.get("POSTGRES_PASSWORD", "ii-local-only-change-me")
    port = values.get("II_POSTGRES_PORT", "15434")
    return f"postgresql://{quote(user, safe='')}:{quote(password, safe='')}@127.0.0.1:{port}/postgres"


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0)); return s.getsockname()[1]


class Stack:
    """A private API server on a throw-away database (created and dropped here)."""
    def __init__(self, admin_url, keep_db=False):
        self.admin_url, self.keep_db, self.proc, self.name = admin_url, keep_db, None, f"ii_demo_{os.getpid()}_{uuid.uuid4().hex[:6]}"
        self.tokens = {r: f"{r}-{secrets.token_urlsafe(18)}" for r in ("admin", "responder", "viewer")}

    def start(self):
        import psycopg
        try:
            with psycopg.connect(self.admin_url, autocommit=True, connect_timeout=5) as c: c.execute(f'CREATE DATABASE "{self.name}"')
        except Exception as e:                                                    # noqa: BLE001
            raise SystemExit(f"{R}PostgreSQL is not reachable{X} at {self.admin_url.split('@')[-1]} ({type(e).__name__}).\n  Start it first: scripts/setup/ensure_postgres.sh   (or see docs/SETUP.md, 'Database').")
        self.db_url = self.admin_url.rsplit("/", 1)[0] + "/" + self.name
        port = free_port()
        env = {**os.environ, "DATABASE_URL": self.db_url, "PYTHONPATH": os.pathsep.join(PYPATH), "PYTHONDONTWRITEBYTECODE": "1",
               "II_API_TOKENS": json.dumps({self.tokens["admin"]: {"actor": "ada", "role": "admin"}, self.tokens["responder"]: {"actor": "riya", "role": "responder"}, self.tokens["viewer"]: {"actor": "vera", "role": "viewer"}})}
        env.pop("REDIS_URL", None)                                                # Redis is optional: without it the WebSocket polls PostgreSQL
        subprocess.run([sys.executable, str(ROOT / "scripts/setup/migrate.py")], env=env, check=True, stdout=subprocess.DEVNULL)
        self.proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "--factory", "ii_platform.api.app:create_app", "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"], env=env, cwd=ROOT)
        self.url = f"http://127.0.0.1:{port}"
        for _ in range(100):
            try:
                urllib.request.urlopen(self.url + "/health", timeout=2); return self
            except Exception:                                                     # noqa: BLE001
                if self.proc.poll() is not None: raise SystemExit(f"{R}API server exited during start-up{X}")
                time.sleep(0.2)
        raise SystemExit(f"{R}API server did not become healthy{X}")

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try: self.proc.wait(10)
            except subprocess.TimeoutExpired: self.proc.kill()
        if not self.keep_db:
            import psycopg
            try:
                with psycopg.connect(self.admin_url, autocommit=True, connect_timeout=5) as c: c.execute(f'DROP DATABASE IF EXISTS "{self.name}" WITH (FORCE)')
            except Exception: pass                                                # noqa: BLE001


def run_demo(d: Demo, scenario=None, scenario_pick=0):
    # 1 --------------------------------------------------------------------------------------------------------------------------------
    d.step("The platform is up, and it knows who you are")
    h = d.ok("viewer", "GET", "/health"); me = d.ok("admin", "GET", "/api/meta/me")
    d.fact("health", h["status"]); d.fact("signed in as", f"{me['actor']} ({me['role']})")
    d.check("API healthy and database reachable", h["status"] == "ok")
    s, e = d.call("viewer", "GET", "/api/incidents"); d.tok["nobody"] = "x" * 32
    s401, _ = d.call("nobody", "GET", "/api/incidents")
    d.check("a request with an unknown token is refused (401)", s401 == 401, f"HTTP {s401}")

    # 2 --------------------------------------------------------------------------------------------------------------------------------
    d.step("Overview before anything happens")
    before = d.ok("viewer", "GET", "/api/dashboard")["incidents"]
    d.fact("active incidents", before["active"]); d.fact("overdue responses", before["overdue_response"])
    topo = d.ok("viewer", "GET", "/api/topology")
    d.fact("services in the graph", f"{len(topo['services'])} ({sum(1 for x in topo['services'] if x['simulated'])} simulated), {len(topo['edges'])} dependencies")
    d.say(f"{DIM}{topo['note']}{X}")
    d.check("dependency graph is loaded from the catalog", len(topo["services"]) > 0 and len(topo["edges"]) > 0)

    # 3 --------------------------------------------------------------------------------------------------------------------------------
    d.step("Pick a failure scenario from the catalog")
    cat = d.ok("viewer", "GET", "/api/scenarios")
    d.fact("scenarios in the catalog", cat["count"])
    d.check("the catalog holds all 50 scenarios", cat["count"] == 50, f"{cat['count']}")
    sid = scenario or cat["items"][scenario_pick]["scenario_id"]
    sc = d.ok("viewer", "GET", f"/api/scenarios/{sid}")["scenario"]
    d.fact("scenario", f"{sid} - {sc.get('name') or sc.get('title') or ''}".strip(" -")); d.fact("category", sc.get("category", "-"))
    d.fact("expected signal chain", " -> ".join(str(x) if not isinstance(x, dict) else str(x.get("signal") or x.get("name") or next(iter(x.values()))) for x in sc.get("expected_signal_chain", []))[:150])
    d.say(f"{DIM}The expected chain is judging data used AFTER the run to score the platform; it is never fed to detection, RCA or impact.{X}")
    s, _ = d.call("viewer", "POST", f"/api/scenarios/{sid}/runs", {"parameters": {}, "reason": "viewer must not be able to do this"})
    d.check("a viewer cannot start a run (403)", s == 403, f"HTTP {s}")

    # 4 --------------------------------------------------------------------------------------------------------------------------------
    d.step("Start the run (admin) - telemetry flows through the real pipeline")
    run = d.ok("admin", "POST", f"/api/scenarios/{sid}/runs", {"parameters": {}, "reason": "automated demo"})["run"]; rid = run["run_id"]
    t0 = time.time()
    while time.time() - t0 < 120:
        run = d.ok("viewer", "GET", f"/api/scenario-runs/{rid}")["run"]
        if run["status"] in ("ACTIVE", "FAILED", "EXPIRED", "COMPLETED"): break
        time.sleep(0.3)
    d.fact("run", rid); d.fact("status", run["status"]); d.fact("mode", run["execution_mode"]); d.fact("time to incident", f"{time.time() - t0:.1f}s wall clock")
    d.check("the run reached ACTIVE and an incident was created by the pipeline", run["status"] == "ACTIVE" and bool(run["incident_id"]), run["status"])
    iid = run["incident_id"]
    d.say(f"{DIM}Execution mode is '{run['execution_mode']}': the scenario's signal model drives the real engines; no container was harmed.{X}")

    # 5 --------------------------------------------------------------------------------------------------------------------------------
    d.step("The incident: priority, deadline and who is affected")
    inc = d.ok("viewer", "GET", f"/api/incidents/{iid}")["incident"]
    d.fact("title", inc["title"]); d.fact("status", inc["status"]); d.fact("priority", f"{inc['priority']} (source: {inc['priority_source']})")
    d.fact("response target", f"{inc['response_target_minutes']} min, deadline {inc['response_deadline']}")
    d.fact("affected services", ", ".join(inc["affected_services"]))
    d.check("incident is DETECTED with a priority, a response deadline and affected services", inc["status"] == "DETECTED" and inc["priority"] in ("HIGH", "MEDIUM", "LOW") and bool(inc["response_deadline"]) and len(inc["affected_services"]) >= 1)

    # 6 --------------------------------------------------------------------------------------------------------------------------------
    d.step("Root cause: ranked hypotheses with their evidence and honest confidence")
    hyp = d.ok("viewer", "GET", f"/api/incidents/{iid}/hypotheses")["items"]
    for x in hyp[:3]: d.fact(f"#{x['rank']} {x['entity_id']}", f"score {x['score']:.2f}, confidence {x['confidence']:.2f}, {len(x['evidence_refs'])} evidence refs")
    ev = d.ok("viewer", "GET", f"/api/incidents/{iid}/evidence")["items"]
    by = {}
    for x in ev: by[x["provenance"]] = by.get(x["provenance"], 0) + 1
    d.fact("evidence items", f"{len(ev)}  ({', '.join(f'{v} {k}' for k, v in sorted(by.items()))})")
    d.say(f"{DIM}{hyp[0]['reasons'][0]}{X}")
    d.check("hypotheses are ranked and each cites stored evidence", len(hyp) >= 1 and all(x["evidence_refs"] for x in hyp[:3]))
    d.check("the primary suspect on the incident is the top-ranked hypothesis", inc["primary_suspect"] == hyp[0]["entity_id"], inc["primary_suspect"])

    # 7 --------------------------------------------------------------------------------------------------------------------------------
    d.step("Impact: what is OBSERVED vs what is only PREDICTED (kept apart)")
    imp = d.ok("viewer", "GET", f"/api/incidents/{iid}/impact")["impact"]
    d.fact("blast radius", imp["blast_radius"]); d.fact("business capability", imp["business_capability"]); d.fact("customer path", " -> ".join(imp["customer_path"]))
    d.fact("observed impact items", len(imp["observed_impact"])); d.fact("predicted impact items", len(imp["predicted_impact"]))
    if imp["observed_impact"]: d.say(f"e.g. {imp['observed_impact'][0]['description']}")
    for r_ in imp["priority_rationale"][:3]: d.say(f"{DIM}why {imp['priority']}: {r_}{X}")
    d.check("every observed impact item cites evidence", all(x["evidence_refs"] for x in imp["observed_impact"]))
    d.check("observed and predicted impact are separate lists", "observed_impact" in imp and "predicted_impact" in imp)

    # 8 --------------------------------------------------------------------------------------------------------------------------------
    d.step("Ask the investigator (deterministic, evidence-grounded, executes nothing)")
    qs = d.ok("viewer", "GET", "/api/investigator/questions")["questions"]
    d.say(f"{DIM}{len(qs)} questions available; no external LLM or API key is involved.{X}")
    for q in qs[:2]:
        a = d.ok("viewer", "POST", f"/api/incidents/{iid}/investigate", {"question": q["kind"]})
        d.say(f"{B}Q: {q['text']}{X}"); d.say("A: " + a["answer"].replace("\n", " ")[:260])
        d.fact("grounded / confidence", f"{a['grounded']} / {a['confidence']['level']} ({len(a['cited_facts'])} cited facts)")
        d.fact("missing evidence", "; ".join(map(str, a["missing_evidence"])) or "none reported")
        d.check(f"answer to '{q['kind']}' is grounded and executes nothing", a["grounded"] is True and a["executes_anything"] is False)

    # 9 --------------------------------------------------------------------------------------------------------------------------------
    d.step("Respond: a responder works the incident through the state machine (human in the loop)")
    s, body = d.call("viewer", "PATCH", f"/api/incidents/{iid}/status", {"status": "ACKNOWLEDGED", "expected_version": inc["version"]})
    d.check("a viewer cannot change incident status (403)", s == 403, f"HTTP {s}")
    ack = d.ok("responder", "PATCH", f"/api/incidents/{iid}/status", {"status": "ACKNOWLEDGED", "expected_version": inc["version"]})["incident"]
    d.fact("status now", f"{ack['status']} (version {ack['version']})")
    d.check("responder acknowledged the incident", ack["status"] == "ACKNOWLEDGED")
    s, body = d.call("responder", "PATCH", f"/api/incidents/{iid}/status", {"status": "RESOLVED", "expected_version": ack["version"]})
    d.check("RESOLVED cannot be reached by skipping states (409 INVALID_TRANSITION)", s == 409, f"HTTP {s} {body.get('error', {}).get('code', '') if isinstance(body, dict) else ''}")
    cur = ack
    for nxt in ("TRIAGED", "INVESTIGATING", "MITIGATING"):
        cur = d.ok("responder", "PATCH", f"/api/incidents/{iid}/status", {"status": nxt, "expected_version": cur["version"]})["incident"]
    d.fact("status now", f"{cur['status']} (version {cur['version']})")
    d.check("responder moved the incident to MITIGATING, one legal step at a time", cur["status"] == "MITIGATING")
    rec0 = d.ok("viewer", "GET", f"/api/incidents/{iid}/recovery")
    d.fact("can resolve now", rec0["can_resolve"]); d.say(f"{DIM}{rec0['rule']}{X}")

    # 10 -------------------------------------------------------------------------------------------------------------------------------
    d.step("Recover: the fault is removed and recovery is VERIFIED by evidence, not by an exit code")
    r2 = d.ok("admin", "POST", f"/api/scenario-runs/{rid}/recover")["run"]
    t1 = time.time()
    while time.time() - t1 < 60 and r2["status"] not in ("COMPLETED", "FAILED", "EXPIRED"):
        time.sleep(0.3); r2 = d.ok("viewer", "GET", f"/api/scenario-runs/{rid}")["run"]
    ev_ = (r2.get("result") or {}).get("evaluation") or {}
    d.fact("run status", r2["status"]); d.fact("injected / recovered / verified", f"{r2['injected']} / {r2['recovered']} / {r2['verified']}".lower()); d.fact("verdict vs the scenario's own rules", ev_.get("verdict"))
    d.check("the run completed and recovery was verified", r2["status"] == "COMPLETED" and r2["verified"] is True)
    inc2 = d.ok("viewer", "GET", f"/api/incidents/{iid}")["incident"]; rec = d.ok("viewer", "GET", f"/api/incidents/{iid}/recovery")
    d.fact("incident status", inc2["status"]); d.fact("recovery evidence recorded", rec["evidence_count"]); d.fact("can resolve", rec["can_resolve"])
    d.check("recovery moved the incident to RECOVERY_VERIFY (not straight to RESOLVED) and the evidence unlocked RESOLVED", inc2["status"] == "RECOVERY_VERIFY" and rec["can_resolve"] is True, f"{inc2['status']}, {rec['evidence_count']} evidence")
    fin = d.ok("responder", "PATCH", f"/api/incidents/{iid}/status", {"status": "RESOLVED", "expected_version": inc2["version"]})["incident"]
    d.fact("responder resolves", fin["status"])
    d.check("the responder resolved it, and only after verified recovery evidence", fin["status"] == "RESOLVED" and fin["resolved_at"] is not None)

    # 11 -------------------------------------------------------------------------------------------------------------------------------
    d.step("Replay: rebuild the incident from its durable event log")
    rp = d.ok("viewer", "GET", f"/api/incidents/{iid}/replay")
    d.fact("frames", rp["frame_count"]); d.fact("gapless sequence", rp["gapless"]); d.fact("matches live state", rp["consistent_with_live"])
    d.check("replay is gapless and its final state equals the live incident", rp["gapless"] and rp["consistent_with_live"] and rp["frame_count"] > 1)

    # 12 -------------------------------------------------------------------------------------------------------------------------------
    d.step("Postmortem and morning handoff (facts only; the cause stays a hypothesis unless established)")
    pm = d.ok("viewer", "GET", f"/api/incidents/{iid}/postmortem")
    d.fact("state", pm["state"]); d.fact("root cause", pm["root_cause"]["statement"][:150]); d.fact("recommendations", len(pm["recommendations"]))
    d.say(f"{DIM}Markdown export: {len(pm['markdown'].splitlines())} lines, header: {pm['markdown'].splitlines()[0]}{X}")
    d.check("postmortem has a root-cause statement and a markdown export", bool(pm["root_cause"]["statement"]) and pm["markdown"].startswith("#"))
    ho = d.ok("viewer", "GET", "/api/handoff")
    d.fact("handoff summary", json.dumps(ho["summary"]))
    d.check("handoff has no active incident left after recovery", ho["summary"]["active"] == 0 or all(a_["incident_id"] != iid for a_ in ho["active"]))
    sim = d.ok("viewer", "GET", f"/api/incidents/{iid}/similar"); d.fact("similar past incidents", f"{len(sim['matches'])} ({sim['candidates_considered']} considered)")

    # 13 -------------------------------------------------------------------------------------------------------------------------------
    d.step("Audit trail and overview after the run")
    au = d.ok("admin", "GET", f"/api/incidents/{iid}/audit"); d.fact("audit rows for this incident", au["count"])
    d.check("every change was audited with its actor", au["count"] >= 1 and all(a_["actor"] for a_ in au["items"]))
    after = d.ok("viewer", "GET", "/api/dashboard"); d.fact("incidents total / active / closed", f"{after['incidents']['total']} / {after['incidents']['active']} / {after['incidents']['closed']}")
    d.check("overview now counts the incident as closed", after["incidents"]["closed"] >= 1 and after["incidents"]["active"] == before["active"])
    ss = d.ok("admin", "GET", "/api/security/events"); d.fact("security events (rate limits, signature failures, ...)", ss.get("count", len(ss.get("items", []))))
    return {"scenario": sid, "run_id": rid, "incident_id": iid}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--scenario"); ap.add_argument("--pick", type=int, default=0, help="index into the catalog when --scenario is not given")
    ap.add_argument("--pause", action="store_true"); ap.add_argument("--serve", action="store_true", help="keep the private server running afterwards")
    ap.add_argument("--url"); ap.add_argument("--admin-token"); ap.add_argument("--responder-token"); ap.add_argument("--viewer-token")
    ap.add_argument("--admin-db-url", default=default_admin_db_url())
    ap.add_argument("--report", default=str(ROOT / "build/demo-report.json"))
    a = ap.parse_args()
    stack = None
    try:
        if a.url:
            if not (a.admin_token and a.responder_token and a.viewer_token): sys.exit("--url needs --admin-token, --responder-token and --viewer-token")
            url, tokens = a.url, {"admin": a.admin_token, "responder": a.responder_token, "viewer": a.viewer_token}
        else:
            print(f"{B}Starting a private API server on a throw-away database...{X}")
            stack = Stack(a.admin_db_url).start(); url, tokens = stack.url, stack.tokens
            print(f"   API {url}   (database {stack.name})")
        d = Demo(url, tokens, a.pause)
        out = run_demo(d, a.scenario, a.pick)
        bad = [c for c in d.checks if not c["ok"]]
        Path(a.report).parent.mkdir(parents=True, exist_ok=True)
        Path(a.report).write_text(json.dumps({"result": "PASS" if not bad else "FAIL", "checks": d.checks, **out}, indent=1) + "\n")
        print(f"\n{B}Result: {len(d.checks) - len(bad)}/{len(d.checks)} checks passed{X}   (report: {os.path.relpath(a.report, ROOT)})")
        for c in bad: print(f"   {R}✘ step {c['step']}: {c['check']} {c['detail']}{X}")
        if a.serve and stack and not bad:
            print(f"\n{B}Server kept running.{X} Open {url}/ui/#/incidents/{out['incident_id']}".replace("#/incidents/", "#/incident/"))
            print(f"   In Settings paste an API token:  admin   {tokens['admin']}\n                                    responder {tokens['responder']}\n                                    viewer    {tokens['viewer']}\n   Ctrl-C to stop and drop the demo database.")
            try:
                while True: time.sleep(3600)
            except KeyboardInterrupt: pass
        return 0 if not bad else 1
    finally:
        if stack: stack.stop()


if __name__ == "__main__":
    sys.exit(main())
