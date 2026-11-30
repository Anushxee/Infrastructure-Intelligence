"""Stage 14 gates.
GATE E - a real failure travels from injection to the Incident Room with no manual data editing (real Chromium, real server, real pipeline).
GATE H - at least five scenarios PASS without manual DB edits or hardcoded UI branches; all fifty run through the same architecture."""
import json
import time
import urllib.request
from collections import Counter
from pathlib import Path

import pytest
from api_helpers import TOK, call, make_client
from conftest import temp_database
from spec_names import SPEC_FLAT
from sweep_driver import digest, sweep
from test_ui import browser, live, open_room  # noqa: F401  (fixtures + helper)

GOLDEN = Path(__file__).resolve().parents[1] / "scenarios" / "golden_verdicts.json"


def http(live, method, path, role, body=None, key=None):
    h = {"Authorization": "Bearer " + TOK[role], "Content-Type": "application/json"}
    if key: h["Idempotency-Key"] = key
    try:
        return json.loads(urllib.request.urlopen(urllib.request.Request(live + path, method=method, headers=h, data=None if body is None else json.dumps(body).encode())).read())
    except urllib.error.HTTPError as e:
        return {"_status": e.code, **json.loads(e.read())}


# ================================================================ GATE E
def test_GATE_E_a_real_scenario_travels_from_injection_to_the_incident_room_with_no_manual_data_editing(live, browser, db):
    r = http(live, "POST", "/api/scenarios/F21/runs", "admin", {"parameters": {}, "reason": "gate E"}, key="gate-e-key-0000001")          # THE only write the test makes
    rid = r["run"]["run_id"]
    end = time.time() + 90
    while time.time() < end:
        run = http(live, "GET", f"/api/scenario-runs/{rid}", "viewer")["run"]
        if run["status"] in ("ACTIVE", "FAILED"): break
        time.sleep(0.3)
    assert run["status"] == "ACTIVE" and run["incident_id"], run
    iid = run["incident_id"]
    ctx, pg = open_room(browser, live, iid)
    api = lambda p: http(live, "GET", p, "viewer")
    inc = api(f"/api/incidents/{iid}")["incident"]
    assert pg.inner_text("#inc-title") == inc["title"] and pg.inner_text("#suspect") == inc["primary_suspect"] == run["result"]["outcome"]["rca"]["primary_suspect"]
    assert pg.inner_text("#confidence") == f"{round(inc['confidence'] * 100)}%" and inc["priority"] in pg.inner_text(".room-title")
    assert pg.locator("#timeline li").count() == inc["last_sequence"] and pg.locator(".hyp").count() == len(api(f"/api/incidents/{iid}/hypotheses")["items"]) >= 1
    assert pg.locator("#evidence-list li").count() == len(api(f"/api/incidents/{iid}/evidence")["items"])
    scen = pg.inner_text("#scenario-info")
    sc = http(live, "GET", f"/api/scenarios/{run['scenario_id']}", "viewer")["summary"]
    assert rid[:8] in scen and sc["name"] in scen and "SIMULATED" in scen.upper() and "not physically observed" in scen          # the Room names the scenario + says it was simulated, from backend data only
    assert pg.locator("#scenario-info [data-run]").count() == 1
    assert pg.errors == [], pg.errors
    ctx.close()
    # nothing but the engine's pipeline wrote to the incident: every event is from the intelligence engine, via ingestion
    evs = db.execute("SELECT producer, event_type, actor FROM incident_events WHERE incident_id=%s", (iid,)).fetchall()
    assert {e["producer"] for e in evs} == {"intelligence-engine", "incident-platform"}
    assert {e["event_type"] for e in evs if e["producer"] == "incident-platform"} == {"INCIDENT_CREATED"} and {e["actor"] for e in evs} <= {None, "intelligence-engine"}       # the platform only opened the incident, on the engine's behalf
    assert db.execute("SELECT count(*) c FROM audit_log WHERE incident_id=%s AND actor NOT IN ('intelligence-engine','root')", (iid,)).fetchone()["c"] == 0     # no other person or system touched it


# ================================================================ GATE H
@pytest.fixture(scope="module")
def sweep_result():
    with temp_database() as url, make_client(url) as c:
        import psycopg
        runs = sweep(c, call, sorted(SPEC_FLAT))
        with psycopg.connect(url, row_factory=psycopg.rows.dict_row) as conn:
            producers = Counter((r["producer"], r["event_type"]) for r in conn.execute("SELECT producer, event_type FROM incident_events").fetchall() if r["producer"] != "intelligence-engine")
            actors = {r["actor"] for r in conn.execute("SELECT DISTINCT actor FROM incident_events").fetchall()}
            rejected = conn.execute("SELECT count(*) c FROM raw_events WHERE status<>'PROCESSED'").fetchone()["c"]
            evals = conn.execute("SELECT count(*) c FROM evaluations").fetchone()["c"]
            incidents = conn.execute("SELECT count(*) c FROM incidents").fetchone()["c"]
            humans = conn.execute("SELECT count(*) c FROM audit_log WHERE action IN ('STATUS_CHANGED','COMMENT_ADDED','TASK_CREATED','ACTION_REQUESTED')").fetchone()["c"]
        yield {"runs": runs, "platform_events": producers, "actors": actors, "rejected": rejected, "evals": evals, "incidents": incidents, "humans": humans}


def test_GATE_H_all_fifty_scenarios_run_through_the_same_architecture_and_at_least_five_pass(sweep_result):
    runs = sweep_result["runs"]
    assert set(runs) == set(SPEC_FLAT)
    assert Counter(r["status"] for r in runs.values()) == {"COMPLETED": 50}, {k: (v["status"], (v.get("result") or {}).get("error")) for k, v in runs.items() if v["status"] != "COMPLETED"}
    verdicts = {sid: r["result"]["evaluation"]["verdict"] for sid, r in runs.items()}
    passed = sorted(s for s, v in verdicts.items() if v == "PASS")
    assert len(passed) >= 5, verdicts
    cats = {SPEC_FLAT[s][1] for s in passed}
    assert len(cats) >= 4, f"passes cover only {cats}"                                                  # not one lucky family
    # no manual edits: every incident event came from the engine through ingestion; nothing was rejected; no human wrote anything
    assert set(sweep_result["platform_events"]) == {("incident-platform", "INCIDENT_CREATED")} and sweep_result["actors"] <= {None, "intelligence-engine"}
    assert sweep_result["rejected"] == 0 and sweep_result["humans"] == 0
    assert sweep_result["incidents"] >= 50 and sweep_result["evals"] == 50


def test_every_run_is_simulated_labelled_judged_and_explainable(sweep_result):
    for sid, r in sweep_result["runs"].items():
        ev = r["result"]["evaluation"]
        assert r["execution_mode"] == "simulated" and r["result"]["mode"] == "simulated" and r["incident_id"], sid
        assert ev["verdict"] in ("PASS", "PARTIAL", "FAIL") and ev["checks"] and ev["metrics"]["time_basis"] == "simulated" and ev["notes"], sid
        assert ev["metrics"]["rca_outcome"] in ("CORRECT", "WRONG", "ABSTAINED") and r["result"]["recovery"]["observations"], sid
        assert (ev["verdict"] == "PASS") == all(c["ok"] for c in ev["checks"]), sid                       # the verdict is exactly the conjunction of its checks


def test_no_scenario_is_falsely_reported_as_recovered(sweep_result):
    for sid, r in sweep_result["runs"].items():
        rec = r["result"]["recovery"]
        assert r["verified"] == (rec["state"] == "VERIFIED") == rec["verified"], sid
        if rec["state"] != "VERIFIED":
            assert any(not o["ok"] for o in rec["observations"]), sid                                    # every not-verified verdict has a failing observation behind it
    assert {sid for sid, r in sweep_result["runs"].items() if not r["verified"]} >= {"F15", "F26", "F50"}


def test_golden_regression_no_scenario_that_used_to_pass_stops_passing(sweep_result):
    assert GOLDEN.exists(), "run scripts/test/scenario_sweep.py --update-golden"
    golden = json.loads(GOLDEN.read_text())
    assert set(golden) == set(SPEC_FLAT)
    now = {sid: digest(r) for sid, r in sweep_result["runs"].items()}
    regress = []
    for sid, g in golden.items():
        n = now[sid]
        if g["verdict"] == "PASS" and n["verdict"] != "PASS": regress.append((sid, "verdict", g["verdict"], n["verdict"]))
        if g["rca_outcome"] == "CORRECT" and n["rca_outcome"] != "CORRECT": regress.append((sid, "rca", g["rca_outcome"], n["rca_outcome"]))
        if g["verification_state"] == "VERIFIED" and n["verification_state"] != "VERIFIED": regress.append((sid, "verification", g["verification_state"], n["verification_state"]))
        if g["status"] == "COMPLETED" and n["status"] != "COMPLETED": regress.append((sid, "status", g["status"], n["status"]))
    assert regress == [], regress
    # the run is deterministic: the verdict, RCA outcome and verification state are exactly the recorded ones (improvements must update the golden file on purpose)
    drift = [(sid, k, golden[sid][k], now[sid][k]) for sid in golden for k in ("verdict", "rca_outcome", "rca_state", "verification_state", "priority_match") if golden[sid][k] != now[sid][k]]
    assert drift == [], f"behaviour changed (re-run scripts/test/scenario_sweep.py --update-golden if intended): {drift}"
