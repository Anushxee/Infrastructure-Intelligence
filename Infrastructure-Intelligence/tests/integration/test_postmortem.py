"""Stage 17 - postmortem + morning handoff are built only from stored data; nothing is invented."""
from api_helpers import K, U, assert_error, call, new_incident
from test_recovery_gate_f import advance, env, recover, run_active, status  # noqa: F401
from test_replay import full_story


def norm(p):                                                                                  # the generation time is the ONLY thing allowed to differ between two reads (it is also printed in the markdown header)
    return {**p, "generated_at": 0, "markdown": p["markdown"].replace(p["generated_at"], "T")}


def pm(env, iid, role="viewer"):
    r = call(env.api, "GET", f"/api/incidents/{iid}/postmortem", role); assert r.status_code == 200, r.text
    return r.json()


def handoff(env, hours=12):
    r = call(env.api, "GET", f"/api/handoff?window_hours={hours}", "viewer"); assert r.status_code == 200, r.text
    return r.json()


def shift_back(env, iid, minutes):
    env.db.execute("UPDATE incidents SET detected_at = detected_at - make_interval(mins => %s), response_deadline = response_deadline - make_interval(mins => %s) WHERE id=%s", (minutes, minutes, iid))


def test_final_postmortem_of_a_resolved_scenario_incident_matches_the_stored_facts(env):
    iid = full_story(env)
    p = pm(env, iid); inc = call(env.api, "GET", f"/api/incidents/{iid}", "viewer").json()["incident"]
    assert p["draft"] is False and p["state"].startswith("FINAL") and p["incident_id"] == iid
    w, t, r = p["what_happened"], p["timing"], p["root_cause"]
    assert (w["title"], w["status"], w["priority"], w["affected_services"]) == (inc["title"], "RESOLVED", inc["priority"], inc["affected_services"])
    assert t["detected_at"] == inc["detected_at"] and t["resolved_at"] == inc["resolved_at"][:19] + "Z" and t["ongoing"] is False and t["duration_minutes"] >= 0
    assert r["primary_suspect"] == inc["primary_suspect"] and (r["established"] or "not independently confirmed" in r["statement"])
    assert r["established"] == (r["confidence_state"] == "CONFIDENT")                      # 'established' is never stronger than the RCA's own confidence state
    hist = [(h["from"], h["to"]) for h in p["status_history"]]
    assert hist[0][0] == "DETECTED" and hist[-1][1] == "RESOLVED" and ("MITIGATING", "RECOVERY_VERIFY") in hist
    assert p["recovery"]["phase"] == "RESOLVED" and p["recovery"]["failed_checks"] == [] and p["recovery"]["latest"]["verified"] is True
    assert p["impact"]["observed"] and "predicted_NOT_OBSERVED" in p["impact"] and p["what_happened"]["alerts"]["raw"] >= p["what_happened"]["alerts"]["grouped"] >= 1
    assert p["response_actions"]["tasks_total"] == 1 and p["response_actions"]["comments"] == 1 and len(p["remaining_tasks"]) == 1
    assert any("Complete or close task: Check pool" in x["text"] and "task " in x["basis"] for x in p["recommendations"])
    assert p["supporting_evidence"]["recorded"] and p["supporting_evidence"]["items"]
    md = p["markdown"]
    assert md.startswith(f"# Postmortem: {inc['title']}") and "## Root cause" in md
    assert ("PREDICTED (not observed)" in md) == bool(p["impact"]["predicted_NOT_OBSERVED"]) and md.count("- Observed:") == len(p["impact"]["observed"])


def test_every_recommendation_names_the_recorded_fact_that_triggered_it(env):
    p = pm(env, full_story(env))
    assert p["recommendations"] and all(x["basis"] and x["kind"].startswith("suggested follow-up") for x in p["recommendations"])


def test_open_incident_is_a_draft_and_says_nobody_has_responded(env):
    run = run_active(env, "F01"); iid = run["incident_id"]
    p = pm(env, iid)
    assert p["draft"] is True and p["state"].startswith("DRAFT") and p["timing"]["ongoing"] is True and p["timing"]["resolved_at"] is None and p["timing"]["duration_minutes"] is None
    assert p["timing"]["first_response_at"] is None and p["timing"]["first_response_met_target"] is None
    assert any(x["text"].startswith("Acknowledge") for x in p["recommendations"])
    assert "Ongoing" in p["markdown"]


def test_nothing_is_invented_when_intelligence_has_not_run(env):
    inc = new_incident(env.api, "Manual incident"); p = pm(env, inc["incident_id"])
    assert p["root_cause"] == {"recorded": False, "statement": "No RCA result has been recorded for this incident."}
    assert p["impact"]["recorded"] is False and p["supporting_evidence"] == {"recorded": False, "items": [], "evidence_total_in_incident": 0}
    assert p["missing_evidence"] == [] and p["what_happened"]["alerts"] is None and p["what_happened"]["anomaly_count"] == 0
    assert "No RCA result" in p["markdown"]


def test_partial_recovery_postmortem_says_recovery_is_not_verified(env):
    run = run_active(env, "F50"); iid = run["incident_id"]; advance(env, iid, "MITIGATING"); assert recover(env, run["run_id"]).status_code == 200
    p = pm(env, iid)
    assert p["recovery"]["phase"] == "NOT_VERIFIED" and p["recovery"]["failed_checks"] and p["state"].startswith("DRAFT")
    assert any(x["text"].startswith("Recovery is not verified") for x in p["recommendations"])


def test_a_missed_first_response_target_is_reported_with_numbers(env):
    run = run_active(env, "F01"); iid = run["incident_id"]
    shift_back(env, iid, 600)
    assert status(env, iid, "ACKNOWLEDGED").status_code == 200
    p = pm(env, iid); t = p["timing"]
    assert t["first_response_met_target"] is False and t["first_response_minutes"] > t["response_target_minutes"]
    assert any("exceeded the target" in x["text"] and "target" in x["basis"] for x in p["recommendations"])
    assert "MISSED" in p["markdown"]


def test_postmortem_is_read_only_deterministic_authenticated(env):
    iid = full_story(env)
    cnt = lambda: (env.db.execute("SELECT count(*) c FROM incident_events").fetchone()["c"], env.db.execute("SELECT count(*) c FROM audit_log").fetchone()["c"])
    a = cnt(); p1, p2 = pm(env, iid), pm(env, iid); assert a == cnt() and norm(p1) == norm(p2)
    assert call(env.api, "GET", f"/api/incidents/{iid}/postmortem", None).status_code == 401
    assert_error(call(env.api, "GET", f"/api/incidents/{U()}/postmortem", "viewer"), 404, "NOT_FOUND")


# ---- handoff
def test_handoff_orders_overdue_first_then_priority_and_lists_next_steps_with_basis(env):
    a = run_active(env, "F21")["incident_id"]                                   # HIGH-ish scenario incident, never acknowledged
    shift_back(env, a, 600)
    b = new_incident(env.api, "Low thing", "LOW")["incident_id"]; assert status(env, b, "ACKNOWLEDGED").status_code == 200
    c = new_incident(env.api, "Medium thing", "MEDIUM")["incident_id"]
    done = full_story(env)
    h = handoff(env)
    ids = [x["incident_id"] for x in h["active"]]
    assert ids[0] == a and set(ids) == {a, b, c} and done not in ids
    first = h["active"][0]
    assert first["response_overdue"] is True and first["seconds_to_deadline"] < 0 and any("MISSED" in n["text"] for n in first["next_steps"]) and all(n["basis"] for n in first["next_steps"])
    order = [x["priority"] for x in h["active"][1:]]
    assert order == sorted(order, key=["HIGH", "MEDIUM", "LOW"].index)
    shift_back(env, b, 600)                                                       # its deadline has now passed, but it WAS acknowledged: not overdue
    low = next(x for x in handoff(env)["active"] if x["incident_id"] == b)
    assert low["seconds_to_deadline"] < 0
    assert low["first_response_recorded"] is True and low["response_overdue"] is False and low["next_steps"] == []
    assert h["summary"]["active"] == 3 and h["summary"]["overdue"] == 1 and h["summary"]["recently_closed"] == 1 and h["recently_closed"][0]["incident_id"] == done


def test_handoff_surfaces_pending_actions_unassigned_tasks_and_verified_recovery(env):
    run = run_active(env, "F01"); iid = run["incident_id"]; advance(env, iid, "MITIGATING")
    assert call(env.api, "POST", f"/api/incidents/{iid}/tasks", "responder", {"title": "Look at pool"}, key=K()).status_code == 201
    assert recover(env, run["run_id"]).status_code == 200
    h = handoff(env); x = next(i for i in h["active"] if i["incident_id"] == iid)
    texts = " | ".join(n["text"] for n in x["next_steps"])
    assert x["unassigned_tasks"] == 1 and "Assign task: Look at pool" in texts and "Recovery is verified" in texts and x["recovery_phase"] == "VERIFIED"


def test_handoff_window_excludes_old_closures_and_validates_input(env):
    done = full_story(env)
    env.db.execute("UPDATE incidents SET updated_at = now() - interval '30 hours', resolved_at = now() - interval '30 hours' WHERE id=%s", (done,))
    assert handoff(env, 12)["recently_closed"] == [] and len(handoff(env, 72)["recently_closed"]) == 1
    assert call(env.api, "GET", "/api/handoff?window_hours=0", "viewer").status_code == 400 and call(env.api, "GET", "/api/handoff?window_hours=9999", "viewer").status_code == 400
    assert call(env.api, "GET", "/api/handoff", None).status_code == 401


def test_empty_handoff_is_honest(env):
    h = handoff(env)
    assert h["active"] == [] and h["recently_closed"] == [] and h["summary"] == {"active": 0, "overdue": 0, "high": 0, "recovery_unverified": 0, "recently_closed": 0}


def test_postmortem_impact_matches_the_stored_impact_event_including_predicted_items(env):
    for sid in ("F21", "F46", "F31", "F26"):
        iid = run_active(env, sid)["incident_id"]
        stored = env.db.execute("SELECT payload FROM incident_events WHERE incident_id=%s AND event_type='IMPACT_RESULT' ORDER BY sequence DESC LIMIT 1", (iid,)).fetchone()["payload"]
        im = pm(env, iid)["impact"]
        assert im["predicted_NOT_OBSERVED"] == stored["predicted_impact"] and im["observed"] == stored["observed_impact"]
        if stored["predicted_impact"]:
            return
    raise AssertionError("none of the sampled scenarios produced predicted impact; pick another sample")


def test_an_overdue_low_priority_incident_is_listed_before_a_non_overdue_high_one(env):
    low = new_incident(env.api, "Old low", "LOW")["incident_id"]; shift_back(env, low, 600)
    high = new_incident(env.api, "Fresh high", "HIGH")["incident_id"]
    ids = [x["incident_id"] for x in handoff(env)["active"]]
    assert ids == [low, high]


def test_every_rca_listed_missing_evidence_item_becomes_a_follow_up_naming_the_rca_event(env):
    iid = run_active(env, "F01")["incident_id"]
    p = pm(env, iid)
    assert p["missing_evidence"]
    recs = [r for r in p["recommendations"] if r["text"].startswith("Collect missing evidence: ")]
    assert [r["text"].removeprefix("Collect missing evidence: ") for r in recs] == p["missing_evidence"] and all("RCA event seq" in r["basis"] for r in recs)


def test_finished_tasks_are_not_listed_as_remaining_anywhere(env):
    iid = new_incident(env.api, "Tasks", "MEDIUM")["incident_id"]
    mk = lambda title, who: call(env.api, "POST", f"/api/incidents/{iid}/tasks", "responder", {"title": title, "assignee": who}, key=K()).json()["task"]
    done, open_ = mk("finished work", "alice"), mk("still to do", None)
    for st_ in ("IN_PROGRESS", "DONE"):
        r = call(env.api, "PATCH", f"/api/tasks/{done['task_id']}", "responder", {"status": st_, "expected_version": call(env.api, "GET", f"/api/incidents/{iid}/tasks", "viewer").json()["items"][0]["version"]}, key=K())
        assert r.status_code == 200, r.text
    p = pm(env, iid)
    assert [t["title"] for t in p["remaining_tasks"]] == ["still to do"] and p["response_actions"]["tasks_done"] == 1 and p["response_actions"]["tasks_total"] == 2
    assert not any("finished work" in r["text"] for r in p["recommendations"]) and any("still to do" in r["text"] for r in p["recommendations"])
    h = next(x for x in handoff(env)["active"] if x["incident_id"] == iid)
    assert h["open_tasks"] == 1 and h["unassigned_tasks"] == 1


def test_an_expired_action_becomes_a_follow_up_naming_the_action(env):
    iid = new_incident(env.api)["incident_id"]
    r = call(env.api, "POST", f"/api/incidents/{iid}/actions", "responder", {"action_type": "RESTART_SERVICE", "parameters": {"service_id": "ii-product-service"}, "reason": "pool wait stays high"}, key=K())
    assert r.status_code == 201, r.text; aid = r.json()["action"]["action_id"]
    env.clock.advance(seconds=901)
    assert_error(call(env.api, "POST", f"/api/actions/{aid}/approve", "admin", None, key=K()), 409, "ACTION_EXPIRED")
    recs = [x for x in pm(env, iid)["recommendations"] if "RESTART_SERVICE" in x["text"]]
    assert len(recs) == 1 and "EXPIRED" in recs[0]["text"] and aid in recs[0]["basis"]
