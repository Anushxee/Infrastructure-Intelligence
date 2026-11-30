"""Stage 16 - replay is reconstructed from durable events only."""
import copy
from datetime import datetime, timezone

from api_helpers import K, U, assert_error, call
from ii_platform.incident.replay import fold, is_gapless
from test_recovery_gate_f import advance, env, recover, run_active, status  # noqa: F401


def replay(env, iid, role="viewer"):
    r = call(env.api, "GET", f"/api/incidents/{iid}/replay", role); assert r.status_code == 200, r.text
    return r.json()


def full_story(env):
    run = run_active(env, "F01"); iid = run["incident_id"]
    advance(env, iid, "MITIGATING")
    t = call(env.api, "POST", f"/api/incidents/{iid}/tasks", "responder", {"title": "Check pool", "assignee": "alice"}, key=K()); assert t.status_code == 201, t.text
    assert call(env.api, "POST", f"/api/incidents/{iid}/comments", "responder", {"body": "pool at 100%"}, key=K()).status_code == 201
    assert recover(env, run["run_id"]).status_code == 200
    assert status(env, iid, "RESOLVED").status_code == 200
    return iid


def test_replay_is_exactly_the_durable_event_log_in_order_without_gaps_or_inventions(env):
    iid = full_story(env)
    rp = replay(env, iid)
    rows = env.db.execute("SELECT event_id, sequence, event_type, producer, occurred_at FROM incident_events WHERE incident_id=%s ORDER BY sequence", (iid,)).fetchall()
    tl = call(env.api, "GET", f"/api/incidents/{iid}/timeline", "viewer").json()["events"]
    assert [f["event_id"] for f in rp["frames"]] == [str(r["event_id"]) for r in rows] == [e["event_id"] for e in tl]
    assert [f["sequence"] for f in rp["frames"]] == list(range(1, len(rows) + 1)) and rp["gapless"] and rp["frame_count"] == len(rows) and not rp["truncated"]
    assert [f["producer"] for f in rp["frames"]] == [r["producer"] for r in rows]
    times = [f["occurred_at"] for f in rp["frames"]]
    assert all(f["occurred_at"] and f["headline"] for f in rp["frames"]) and times[0] and rp["first_at"] == times[0] and rp["last_at"] == times[-1]
    cats = {f["category"] for f in rp["frames"]}
    assert {"status", "intelligence", "task", "comment", "recovery"} <= cats
    assert any("RESOLVED" in f["headline"] for f in rp["frames"] if f["event_type"] == "INCIDENT_STATUS_CHANGED")


def test_replayed_final_state_matches_the_live_incident_and_every_step_state_is_consistent(env):
    iid = full_story(env)
    rp = replay(env, iid); live = call(env.api, "GET", f"/api/incidents/{iid}", "viewer").json()["incident"]
    assert rp["consistent_with_live"] is True and all(c["ok"] for c in rp["consistency"]) and {c["check"] for c in rp["consistency"]} == {"status", "tasks_total", "tasks_done", "comments", "sequence"}
    assert rp["frames"][-1]["state"]["status"] == live["status"] == "RESOLVED"
    path = [f["state"]["status"] for f in rp["frames"] if f["event_type"] in ("INCIDENT_CREATED", "INCIDENT_STATUS_CHANGED")]
    assert path[0] == "DETECTED" and path[-1] == "RESOLVED" and "RECOVERY_VERIFY" in path
    assert rp["frames"][-1]["state"]["recovery_verified"] is True and rp["frames"][-1]["state"]["tasks_total"] == 1 and rp["frames"][-1]["state"]["comments"] == 1
    assert rp["frames"][0]["state"]["recovery_verified"] is None                                    # earlier states do not know the future
    suspects = [f["state"]["primary_suspect"] for f in rp["frames"]]
    assert suspects[0] is None and suspects[-1]


def test_replay_reports_divergence_instead_of_hiding_it(env):
    iid = full_story(env)
    env.db.execute("UPDATE tasks SET status='DONE', completed_at=now() WHERE incident_id=%s", (iid,))                    # live row edited behind the event log's back
    rp = replay(env, iid)
    assert rp["consistent_with_live"] is False and [c["check"] for c in rp["consistency"] if not c["ok"]] == ["tasks_done"]


def test_replay_is_read_only_authenticated_and_404s(env):
    iid = full_story(env)
    before = env.db.execute("SELECT count(*) c FROM incident_events").fetchone()["c"], env.db.execute("SELECT count(*) c FROM audit_log").fetchone()["c"]
    replay(env, iid); replay(env, iid, "responder")
    assert before == (env.db.execute("SELECT count(*) c FROM incident_events").fetchone()["c"], env.db.execute("SELECT count(*) c FROM audit_log").fetchone()["c"])
    assert call(env.api, "GET", f"/api/incidents/{iid}/replay", None).status_code == 401
    assert call(env.api, "POST", f"/api/incidents/{iid}/replay", "admin").status_code in (404, 405)
    assert_error(call(env.api, "GET", f"/api/incidents/{U()}/replay", "viewer"), 404, "NOT_FOUND")


def test_replay_is_deterministic(env):
    iid = full_story(env)
    assert replay(env, iid) == replay(env, iid)


# ---- pure fold
def ev(seq, et, payload, producer="p"):
    return {"event_id": U(), "sequence": seq, "event_type": et, "occurred_at": datetime(2026, 10, 20, 10, 0, seq, tzinfo=timezone.utc), "producer": producer, "actor": None, "payload": payload}


def test_fold_sorts_by_sequence_does_not_mutate_input_and_handles_unknown_types():
    evs = [ev(2, "INCIDENT_STATUS_CHANGED", {"from_status": "DETECTED", "to_status": "ACKNOWLEDGED", "actor": "a", "reason": None}),
           ev(1, "INCIDENT_CREATED", {"title": "T", "status": "DETECTED", "priority": "HIGH", "priority_source": "manual"}),
           ev(3, "SOMETHING_NEW", {"x": 1}),
           ev(4, "TASK_CREATED", {"task_id": "t1", "title": "x", "status": "OPEN", "assignee": None, "created_by": "a"}),
           ev(5, "TASK_UPDATED", {"task_id": "t1", "status": "DONE", "changes": {"status": "DONE"}, "updated_by": "b"})]
    snap = copy.deepcopy(evs)
    fr = fold(evs)
    assert evs == snap and [f["sequence"] for f in fr] == [1, 2, 3, 4, 5]
    assert fr[0]["state"]["status"] == "DETECTED" and fr[1]["state"]["status"] == "ACKNOWLEDGED" and fr[2]["category"] == "other" and fr[2]["headline"] == "SOMETHING_NEW"
    assert fr[3]["state"]["tasks_total"] == 1 and fr[3]["state"]["tasks_done"] == 0 and fr[4]["state"]["tasks_done"] == 1 and fr[4]["actor"] == "b"
    assert fold([]) == []


def test_fold_failed_recovery_headline_names_the_failed_checks_and_states_are_per_frame_copies():
    fr = fold([ev(1, "RECOVERY_EVIDENCE", {"scenario_run_id": None, "verified": False, "checks": [{"check": "regression", "passed": False, "observed_at": "x", "detail": "d"}]}),
               ev(2, "ACTION_REQUESTED", {"action_id": "a1", "action_type": "RESTART_SERVICE", "requested_by": "alice"}),
               ev(3, "ACTION_EXECUTED", {"action_id": "a1", "action_type": "RESTART_SERVICE", "executed_by": "bob"})])
    assert "NOT verified" in fr[0]["headline"] and "regression" in fr[0]["headline"] and fr[0]["state"]["recovery_verified"] is False
    assert fr[1]["state"]["actions"] == {"a1": "requested"} and fr[2]["state"]["actions"] == {"a1": "executed"} and fr[1]["state"]["actions"] is not fr[2]["state"]["actions"]


def test_gap_detection():
    assert is_gapless([1, 2, 3]) and is_gapless([]) and is_gapless([5]) and not is_gapless([1, 3]) and not is_gapless([1, 2, 2]) and not is_gapless([2, 1])
