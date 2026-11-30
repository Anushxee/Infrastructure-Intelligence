"""Drive scenario runs through the REAL HTTP API (start -> wait -> recover) and collect what the platform recorded. Used by the Gate H test and by
scripts/test/scenario_sweep.py (which writes docs/scenarios/STATUS.md and the golden verdict file). Never touches the database directly."""
import time
import uuid

BATCH = 3                                          # the platform allows 3 runs in progress at once


def _wait(call, client, rid, until, timeout=120):
    end = time.time() + timeout
    while time.time() < end:
        r = call(client, "GET", f"/api/scenario-runs/{rid}", "viewer").json()["run"]
        if r["status"] in until:
            return r
        time.sleep(0.2)
    raise AssertionError(f"run {rid} stuck in {r['status']}")


def sweep(client, call, ids, params=None):
    """-> {scenario_id: final run record (as returned by the API)}"""
    out = {}
    ids = list(ids)
    for i in range(0, len(ids), BATCH):
        batch, started = ids[i:i + BATCH], {}
        for sid in batch:
            r = call(client, "POST", f"/api/scenarios/{sid}/runs", "admin", {"parameters": (params or {}).get(sid, {}), "reason": "full scenario sweep"}, key="sweep-" + uuid.uuid4().hex)
            assert r.status_code == 202, (sid, r.text)
            started[sid] = r.json()["run"]["run_id"]
        for sid, rid in started.items():
            run = _wait(call, client, rid, ("ACTIVE", "FAILED", "EXPIRED"))
            if run["status"] == "ACTIVE":
                r = call(client, "POST", f"/api/scenario-runs/{rid}/recover", "admin", None, key="rec-" + uuid.uuid4().hex)
                assert r.status_code == 200, (sid, r.text)
                run = r.json()["run"]
            out[sid] = run
    return out


def digest(run):
    """The comparable essence of one run (what the golden file records)."""
    ev = (run.get("result") or {}).get("evaluation") or {}
    m = ev.get("metrics") or {}
    return {"status": run["status"], "verdict": ev.get("verdict"), "rca_outcome": m.get("rca_outcome"), "rca_state": m.get("rca_state"), "verification_state": m.get("verification_state"),
            "priority_match": m.get("priority_match"), "detection_latency_s": m.get("detection_latency_s"), "alert_compression": m.get("alert_compression")}
