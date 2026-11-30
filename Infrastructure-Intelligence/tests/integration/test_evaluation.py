"""Stage 20 - evaluation engine: durable per-run probes + aggregates computed only from stored evaluation rows. Nothing estimated, nothing from ground truth."""
import json, os, re, subprocess, sys
from pathlib import Path

import pytest
from api_helpers import ROOT, TOK, assert_error, call
from ii_platform.evaluation import aggregate, probe
from test_recovery_gate_f import env, recover, run_active  # noqa: F401


def finish(env, sid):
    run = run_active(env, sid)
    assert recover(env, run["run_id"]).status_code == 200
    return run


def summ(env):
    r = call(env.api, "GET", "/api/evaluations/summary", "viewer"); assert r.status_code == 200, r.text
    return r.json()["summary"]


def items(env, q=""):
    r = call(env.api, "GET", "/api/evaluations" + q, "viewer"); assert r.status_code == 200, r.text
    return r.json()["items"]


# ------------------------------------------------------------------ pure helpers
def test_rate_and_distribution_helpers_state_denominators_and_never_invent_numbers():
    assert aggregate._rate(0, 0) == {"numerator": 0, "denominator": 0, "rate": None}
    assert aggregate._rate(1, 3)["rate"] == 0.3333
    assert aggregate._dist([]) == {"n": 0, "mean": None, "median": None, "p95": None, "max": None}
    d = aggregate._dist([None, 1, 2, 3, 4])
    assert d["n"] == 4 and d["mean"] == 2.5 and d["median"] == 2.5 and d["max"] == 4


class FakeConn:
    def __init__(self, evs, last): self.evs, self.last = evs, last
    def execute(self, sql, params=()):
        evs = self.evs
        if "last_sequence" in sql: rows = [{"last_sequence": self.last}]
        elif "sequence<=" in sql: rows = [{"sequence": e["sequence"]} for e in evs if e["sequence"] <= params[1]]
        elif "sequence>" in sql: rows = [{"sequence": e["sequence"]} for e in evs if e["sequence"] > params[1]]
        else: rows = evs
        class R:
            def fetchall(s): return rows
            def fetchone(s): return rows[0]
        return R()


def evs(*seqs): return [{"event_id": f"e{s}", "sequence": s} for s in seqs]


def test_stream_probe_accepts_a_gapless_unique_stream_and_catchup_split_is_exact():
    r = probe.stream_integrity(FakeConn(evs(1, 2, 3, 4, 5), 5), "x")
    assert r == {"events": 5, "gapless_sequence": True, "duplicate_event_ids": 0, "catchup_consistent": True, "catchup_cursor": 3}


def test_stream_probe_detects_a_gap_a_wrong_head_and_a_duplicate_event_id():
    assert probe.stream_integrity(FakeConn(evs(1, 2, 4), 4), "x")["gapless_sequence"] is False
    assert probe.stream_integrity(FakeConn(evs(1, 2, 3), 4), "x")["gapless_sequence"] is False         # incident says 4, log ends at 3
    dup = evs(1, 2, 3); dup[2]["event_id"] = "e1"
    assert probe.stream_integrity(FakeConn(dup, 3), "x")["duplicate_event_ids"] == 1


def test_probe_never_reads_scenario_ground_truth():
    for f in ("probe.py", "aggregate.py"):
        assert "ground_truth" not in (ROOT / "services/incident-platform/ii_platform/evaluation" / f).read_text(), f


# ------------------------------------------------------------------ API
def test_empty_database_reports_nothing_measured_and_all_fifty_not_executed(env):
    s = summ(env)
    assert s["verdicts"] == {"PASS": 0, "PARTIAL": 0, "FAIL": 0, "NOT_EXECUTED": 50} and len(s["scope"]["not_executed"]) == 50 and s["scope"]["evaluated"] == 0
    assert s["rca"]["accuracy"]["rate"] is None and s["priority"]["accuracy"]["rate"] is None and s["detection_latency_s"]["mean"] is None
    assert s["realtime"]["websocket_push_delivery"] is None and items(env) == []


def test_evaluation_endpoints_need_a_token(env):
    for p in ("/api/evaluations", "/api/evaluations/summary"):
        assert_error(call(env.api, "GET", p, None), 401, "UNAUTHENTICATED")


def test_each_finished_run_gets_probes_and_the_summary_is_exactly_what_the_rows_say(env):
    for sid in ("F01", "F21", "F50"): finish(env, sid)
    rows, s = items(env), summ(env)
    assert [r["scenario_id"] for r in rows] == ["F01", "F21", "F50"] and s["scope"]["evaluated"] == 3 and s["verdicts"]["NOT_EXECUTED"] == 47
    for r in rows:
        assert r["correlation_latency_s"] is not None and r["rca_latency_s"] is not None and r["detection_latency_s"] is not None
        assert r["stream"]["gapless_sequence"] is True and r["stream"]["duplicate_event_ids"] == 0 and r["stream"]["catchup_consistent"] is True
        assert r["execution_mode"] == "simulated"
    # independent recomputation from the rows the API returns
    assert s["rca"]["accuracy"]["numerator"] == sum(r["rca_outcome"] == "CORRECT" for r in rows)
    assert s["priority"]["accuracy"]["numerator"] == sum(bool(r["priority_match"]) for r in rows)
    assert s["alert_compression"]["total_raw"] == sum(r["alert_count_raw"] for r in rows) and s["alert_compression"]["total_grouped"] == sum(r["alert_count_grouped"] for r in rows)
    assert s["verdicts"]["PASS"] == sum(r["verdict"] == "PASS" for r in rows)
    assert s["realtime"]["durable_stream"]["catchup_consistent"] == {"numerator": 3, "denominator": 3, "rate": 1.0}
    assert "SIMULATED" in s["scope"]["note"] and s["scope"]["execution_mode"] == {"simulated": 3, "physical": 0}


def test_partial_recovery_f50_counts_as_expected_not_as_verified(env):
    finish(env, "F50")
    r = items(env)[0]; s = summ(env)
    assert r["recovery_verified"] is False and r["expected_verification"] != "verified"
    assert s["recovery_verification"]["as_expected"]["rate"] == 1.0 and s["recovery_verification"]["verified"]["rate"] == 0.0


def test_verdict_filter_and_unknown_filter(env):
    for sid in ("F01", "F50"): finish(env, sid)
    all_ = items(env); v = all_[0]["verdict"]
    assert {r["scenario_id"] for r in items(env, f"?verdict={v.lower()}")} == {r["scenario_id"] for r in all_ if r["verdict"] == v}
    assert items(env, "?verdict=NOPE") == []


def test_unmeasured_stream_is_excluded_from_the_denominator_not_counted_as_success(env, pg_url):
    import psycopg
    for sid in ("F01", "F21"): finish(env, sid)
    with psycopg.connect(pg_url, autocommit=True) as c:
        c.execute("UPDATE evaluations SET metrics = metrics - 'stream' WHERE scenario_run_id = (SELECT id FROM scenario_runs WHERE scenario_id='F01')")
    d = summ(env)["realtime"]["durable_stream"]["catchup_consistent"]
    assert d["denominator"] == 1 and d["numerator"] == 1


def test_latest_evaluation_per_scenario_is_used_when_a_scenario_is_run_twice(env):
    finish(env, "F01"); finish(env, "F01")
    assert len(items(env)) == 1 and summ(env)["scope"]["evaluated"] == 1 and summ(env)["scope"]["run_records_by_status"]


def test_probe_record_is_idempotent_and_failure_never_changes_the_verdict(env, pg_url):
    import psycopg
    run = finish(env, "F01")
    before = items(env)[0]
    with psycopg.connect(pg_url, autocommit=True, row_factory=psycopg.rows.dict_row) as c:
        probe.record(c, run["run_id"], run["incident_id"], fault_start=None, recovered_at=None)
        probe.record(c, run["run_id"], run["incident_id"], fault_start=None, recovered_at=None)
    after = items(env)[0]
    assert after["verdict"] == before["verdict"] and after["stream"]["events"] >= before["stream"]["events"]


# ------------------------------------------------------------------ repeatable runner
def test_runner_script_writes_a_report_from_the_api_only(tmp_path):
    out = tmp_path / "e.json"
    env_ = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": ":".join(str(ROOT / p) for p in ("shared/python", "services/intelligence-engine", "services/incident-platform", "tests"))}
    p = subprocess.run([sys.executable, str(ROOT / "scripts/test/run_evaluation.py"), "--ids", "F01,F50", "--out", str(out)], capture_output=True, text=True, env=env_, timeout=300)
    assert p.returncode == 0, p.stderr[-800:]
    d = json.loads(out.read_text())
    assert d["summary"]["scope"]["evaluated"] == 2 and [i["scenario_id"] for i in d["items"]] == ["F01", "F50"] and d["summary"]["verdicts"]["NOT_EXECUTED"] == 48


def test_runner_override_changes_a_copy_and_never_the_repo(tmp_path):
    before = (ROOT / "shared/constants/impact.json").read_text()
    ov = tmp_path / "o.json"; ov.write_text(json.dumps({"impact": {"thresholds": {"high": 99, "medium": 98}}}))
    out = tmp_path / "e.json"
    env_ = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPATH": ":".join(str(ROOT / p) for p in ("shared/python", "services/intelligence-engine", "services/incident-platform", "tests"))}
    p = subprocess.run([sys.executable, str(ROOT / "scripts/test/run_evaluation.py"), "--ids", "F01", "--override", str(ov), "--out", str(out)], capture_output=True, text=True, env=env_, timeout=300)
    assert p.returncode == 0, p.stderr[-800:]
    assert (ROOT / "shared/constants/impact.json").read_text() == before
    assert json.loads(out.read_text())["items"][0]["priority"] == "LOW"                                # the override really took effect in the copy


# ------------------------------------------------------------------ UI (real Chromium, real server, real runs)
from test_ui import browser, live  # noqa: E402,F401


def _api(url, method, path, role, body=None, key=None):
    import urllib.error, urllib.request
    h = {"Authorization": "Bearer " + TOK[role], "Content-Type": "application/json"}
    if key: h["Idempotency-Key"] = key
    try:
        return json.loads(urllib.request.urlopen(urllib.request.Request(url + path, method=method, headers=h, data=json.dumps(body).encode() if body is not None else None)).read())
    except urllib.error.HTTPError as e:
        raise AssertionError(f"{method} {path} -> {e.code} {e.read().decode()[:300]}")


def test_evaluation_view_shows_exactly_the_stored_numbers_and_labels_simulation(live, browser):
    import time
    from playwright.sync_api import expect
    rids = {}
    for sid in ("F01", "F50"):
        rids[sid] = _api(live, "POST", f"/api/scenarios/{sid}/runs", "admin", {"parameters": {}, "reason": "ui evaluation test"}, key="ui-eval-run-" + sid)["run"]["run_id"]
    for sid, rid in rids.items():
        for _ in range(300):
            if _api(live, "GET", f"/api/scenario-runs/{rid}", "viewer")["run"]["status"] == "ACTIVE": break
            time.sleep(0.2)
        _api(live, "POST", f"/api/scenario-runs/{rid}/recover", "admin", key="ui-eval-rec-" + sid)
    s = _api(live, "GET", "/api/evaluations/summary", "viewer")["summary"]; its = _api(live, "GET", "/api/evaluations", "viewer")["items"]
    ctx = browser.new_context(viewport={"width": 1300, "height": 900})
    ctx.add_init_script(f"try{{sessionStorage.setItem('ii.token','{TOK['viewer']}');}}catch(e){{}}")
    pg = ctx.new_page(); pg.errors = []
    pg.on("console", lambda m: pg.errors.append(m.text) if m.type in ("error", "warning") else None)
    pg.on("pageerror", lambda e: pg.errors.append(str(e)))
    pg.goto(f"{live}/ui/#/evaluation")
    expect(pg.locator("#ev-pass")).to_be_visible()
    assert pg.locator("#ev-pass .tile-v").inner_text() == str(s["verdicts"]["PASS"]) and pg.locator("#ev-notexec .tile-v").inner_text() == "48"
    assert pg.locator("#ev-rca .tile-v").inner_text() == f"{s['rca']['accuracy']['rate'] * 100:.1f}%"
    assert pg.locator("#eval-rows tr").count() == len(its) == 2
    assert "simulated" in pg.locator("#eval-scope").inner_text().lower() and "not measured" in pg.locator("#eval-realtime-note").inner_text().lower()
    pg.select_option("#eval-filter", "FAIL"); assert "No scenarios match" in pg.locator("#eval-rows").inner_text()
    assert pg.errors == [], pg.errors
    ctx.close()
