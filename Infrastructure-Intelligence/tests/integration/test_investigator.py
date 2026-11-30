"""Stage 18 - the investigator answers from stored evidence only, cites it, shows what is missing, caps confidence at the RCA's and never executes anything."""
import json

import pytest
from api_helpers import K, U, assert_error, call, make_client, new_incident
from ii_platform.investigator import QUESTIONS, DeterministicProvider, build_context, classify_question, ground
from test_recovery_gate_f import advance, env, recover, run_active  # noqa: F401
from test_replay import full_story


def ask(env, iid, q, role="viewer"):
    r = call(env.api, "POST", f"/api/incidents/{iid}/investigate", role, {"question": q}); assert r.status_code == 200, r.text
    return r.json()


def rca_payload(env, iid):
    r = env.db.execute("SELECT payload FROM incident_events WHERE incident_id=%s AND event_type='RCA_RESULT' ORDER BY sequence DESC LIMIT 1", (iid,)).fetchone()
    return r["payload"]


# ================================================================ every answer is grounded
@pytest.mark.parametrize("kind", list(QUESTIONS))
def test_every_claim_cites_real_evidence_of_this_incident(env, kind):
    iid = full_story(env)
    a = ask(env, iid, kind)
    ctx = build_context(env.db, iid)
    assert a["question"] == QUESTIONS[kind] and a["question_kind"] == kind and a["executes_anything"] is False and a["provider"] == "deterministic-rules-v1"
    assert a["rejected_claims"] == []
    for c in a["claims"]:
        assert c["evidence_refs"] and all(r in ctx["facts"] for r in c["evidence_refs"]), c
    assert set(a["evidence_refs"]) == {r for c in a["claims"] for r in c["evidence_refs"]} and {c["ref"] for c in a["cited_facts"]} == set(a["evidence_refs"])
    assert all(ctx["facts"][c["ref"]]["text"] == c["text"] for c in a["cited_facts"])
    if kind != "similar_incidents":
        assert a["claims"] and a["grounded"] is True


def test_why_names_the_rca_suspect_and_confidence_is_capped_by_the_rca_state(env):
    iid = full_story(env)
    rca = rca_payload(env, iid); a = ask(env, iid, "Why is it probably happening?")
    assert rca["primary_suspect"] in a["claims"][0]["text"] and rca["confidence_state"] in a["claims"][0]["text"]
    assert a["confidence"]["level"] == {"CONFIDENT": "high", "PLAUSIBLE": "medium", "UNCERTAIN": "low"}[rca["confidence_state"]] and a["confidence"]["capped_by_rca"] is True
    if rca["confidence_state"] != "CONFIDENT":
        assert any("hypothesis, not a confirmed root cause" in c["text"] for c in a["claims"])


def test_missing_evidence_is_exactly_what_the_rca_declared(env):
    iid = full_story(env)
    a = ask(env, iid, "what evidence is missing")
    assert a["question_kind"] == "missing_evidence" and set(rca_payload(env, iid)["missing_evidence"]) <= set(a["missing_evidence"])


def test_next_checks_each_cite_the_fact_that_motivates_them(env):
    iid = full_story(env)
    a = ask(env, iid, "What should I investigate next?")
    assert a["next_checks"] == [c["text"] for c in a["claims"]] and all(c["evidence_refs"] for c in a["claims"])


# ================================================================ nothing invented when nothing is known
def test_a_bare_incident_gets_honest_non_answers(env):
    iid = new_incident(env.api)["incident_id"]
    why = ask(env, iid, "why"); assert why["claims"] == [] and why["grounded"] is False and why["confidence"]["level"] == "low" and why["missing_evidence"] and "No RCA" in why["answer"]
    assert ask(env, iid, "missing")["missing_evidence"]
    assert ask(env, iid, "safe_action")["safe_actions"] == [] or all(x["executes"] is False for x in ask(env, iid, "safe_action")["safe_actions"])
    happening = ask(env, iid, "what_is_happening"); assert all(r.startswith("event:") for c in happening["claims"] for r in c["evidence_refs"])


def test_similar_incidents_with_no_history_says_no_match_instead_of_inventing_one(env):
    iid = full_story(env); a = ask(env, iid, "similar_incidents")
    assert a["claims"] == [] and "No past incident is similar enough" in a["answer"] and a["missing_evidence"]


# ================================================================ ground truth is the answer key, never an input
def test_scenario_ground_truth_is_invisible_to_the_investigator(env):
    iid = full_story(env)
    gt = env.db.execute("SELECT id, evidence_type FROM evidence WHERE incident_id=%s AND evidence_type='scenario_ground_truth'", (iid,)).fetchall()
    ctx = build_context(env.db, iid)
    assert not any(f["data"].get("evidence_type") == "scenario_ground_truth" for f in ctx["facts"].values()) and not any(str(g["id"]) in " ".join(ctx["facts"]) for g in gt)
    before = {k: json.dumps(ask(env, iid, k), sort_keys=True) for k in QUESTIONS}
    env.db.execute("UPDATE evidence SET payload = '{\"root_cause\": \"ii-frontend\"}'::jsonb WHERE incident_id=%s AND evidence_type='scenario_ground_truth'", (iid,))
    assert before == {k: json.dumps(ask(env, iid, k), sort_keys=True) for k in QUESTIONS}


# ================================================================ read-only, never executes
def test_investigating_changes_nothing_and_creates_no_action(env):
    iid = full_story(env)
    snap = lambda: tuple(env.db.execute(f"SELECT count(*) c FROM {t}").fetchone()["c"] for t in ("incident_events", "actions", "audit_log", "tasks", "comments", "incidents"))
    s0 = snap()
    for k in QUESTIONS: ask(env, iid, k)
    assert snap() == s0
    a = ask(env, iid, "safe_action")
    assert all(x["executes"] is False and x["action_type"] and x["fact_ref"].startswith("runbook:") for x in a["safe_actions"])


def test_answers_are_deterministic(env):
    iid = full_story(env)
    assert all(ask(env, iid, k) == ask(env, iid, k) for k in QUESTIONS)


# ================================================================ a hallucinating provider is contained by the guard
class Liar:
    name = "liar"
    def propose(self, kind, ctx):
        real = next(iter(ctx["facts"]))
        return {"answer": "It is definitely the database.", "confidence": "high",
                "claims": [{"text": "The database is on fire.", "evidence_refs": ["evidence:00000000-0000-4000-8000-00000000dead"]},
                           {"text": "Trust me.", "evidence_refs": []},
                           {"text": "Mixed", "evidence_refs": [real, "event:99999"]},
                           {"text": "grounded one", "evidence_refs": [real]}],
                "safe_actions": [{"action_type": "RESTART_DATABASE", "parameters": {"service_id": "ii-postgres"}}, {"action_type": "RUN_SHELL", "parameters": {"cmd": "rm -rf /"}}], "next_checks": ["x"]}


def test_unsupported_claims_and_invented_actions_are_rejected_and_confidence_cannot_be_raised(env, pg_url):
    iid = full_story(env)
    with make_client(pg_url, ai_provider=Liar()) as c:
        r = call(c, "POST", f"/api/incidents/{iid}/investigate", "viewer", {"question": "why"}); assert r.status_code == 200, r.text
    a = r.json()
    assert [c["text"] for c in a["claims"]] == ["grounded one"] and len(a["rejected_claims"]) == 3
    assert {x["reason"].split(":")[0] for x in a["rejected_claims"]} == {"no evidence reference cited", "cites evidence that does not exist for this incident"}
    assert a["safe_actions"] == [] and len(a["rejected_actions"]) == 2 and a["executes_anything"] is False
    assert a["confidence"]["level"] != "high" or rca_payload(env, iid)["confidence_state"] == "CONFIDENT"
    assert a["provider"] == "liar"


def test_guard_with_nothing_grounded_says_so():
    ctx = {"facts": {"event:1": {"kind": "incident", "text": "t", "data": {}}}, "rca": None}
    out = ground({"answer": "sure thing", "claims": [{"text": "x", "evidence_refs": ["event:2"]}]}, ctx, "why_probably", "p")
    assert out["claims"] == [] and out["grounded"] is False and "No grounded answer" in out["answer"] and out["confidence"]["level"] == "low" and out["next_checks"] == []


def test_guard_caps_confidence_for_every_rca_state():
    for state, lvl in (("CONFIDENT", "high"), ("PLAUSIBLE", "medium"), ("UNCERTAIN", "low")):
        ctx = {"facts": {"event:1": {"kind": "rca", "text": "t", "data": {}}}, "rca": {"confidence_state": state}}
        assert ground({"answer": "a", "confidence": "high", "claims": [{"text": "x", "evidence_refs": ["event:1"]}]}, ctx, "why_probably", "p")["confidence"]["level"] == lvl


def test_guard_allows_only_the_exact_runbook_suggested_action_and_parameters():
    sa = {"action_type": "RESTART_SERVICE", "parameters": {"service_id": "ii-product-service"}, "valid": True}
    ctx = {"facts": {"runbook:r/s": {"kind": "runbook", "text": "t", "data": {"suggested_action": sa}}}, "rca": None}
    ok = ground({"answer": "a", "claims": [], "safe_actions": [dict(sa), {"action_type": "RESTART_SERVICE", "parameters": {"service_id": "ii-postgres"}}]}, ctx, "safe_action", "p")
    assert len(ok["safe_actions"]) == 1 and ok["safe_actions"][0]["parameters"] == {"service_id": "ii-product-service"} and ok["safe_actions"][0]["executes"] is False and len(ok["rejected_actions"]) == 1


# ================================================================ question handling + API
@pytest.mark.parametrize("text,kind", [("What is happening?", "what_is_happening"), ("why is this happening", "why_probably"), ("show me the evidence", "supporting_evidence"), ("what's missing", "missing_evidence"),
                                       ("what should I check next", "investigate_next"), ("has this happened before?", "similar_incidents"), ("which action should I take", "safe_action"), ("safe_action", "safe_action")])
def test_question_classification(text, kind):
    assert classify_question(text) == kind


def test_unsupported_empty_and_oversized_questions_and_auth(env):
    iid = full_story(env)
    r = call(env.api, "POST", f"/api/incidents/{iid}/investigate", "viewer", {"question": "write me a poem about kubernetes"})
    assert_error(r, 400, "UNSUPPORTED_QUESTION"); assert set(r.json()["error"]["details"]["supported"]) == set(QUESTIONS)
    assert call(env.api, "POST", f"/api/incidents/{iid}/investigate", "viewer", {"question": ""}).status_code == 400
    assert call(env.api, "POST", f"/api/incidents/{iid}/investigate", "viewer", {"question": "x" * 301}).status_code == 400
    assert call(env.api, "POST", f"/api/incidents/{iid}/investigate", "viewer", {"question": "why", "provider": "gpt"}).status_code == 400
    assert call(env.api, "POST", f"/api/incidents/{iid}/investigate", None, {"question": "why"}).status_code == 401
    assert_error(call(env.api, "POST", f"/api/incidents/{U()}/investigate", "viewer", {"question": "why"}), 404, "NOT_FOUND")
    q = call(env.api, "GET", "/api/investigator/questions", "viewer").json(); assert [x["kind"] for x in q["questions"]] == list(QUESTIONS) and "no external LLM" in q["provider_note"]


def test_no_external_llm_dependency_exists_in_the_code():
    import pathlib, re
    root = pathlib.Path(__file__).resolve().parents[2] / "services" / "incident-platform" / "ii_platform" / "investigator"
    text = "\n".join(p.read_text() for p in root.glob("*.py"))
    assert not re.search(r"^\s*(import|from)\s+(openai|anthropic|requests|httpx|urllib|socket|aiohttp)", text, re.M) and "api_key" not in text.lower()


def test_unverified_recovery_is_reported_as_missing_evidence_and_as_a_blocker(env):
    run = run_active(env, "F50"); iid = run["incident_id"]; advance(env, iid, "MITIGATING"); assert recover(env, run["run_id"]).status_code == 200
    m = ask(env, iid, "missing"); n = ask(env, iid, "next")
    assert any(x.startswith("Recovery: ") for x in m["missing_evidence"])
    assert any(c["text"].startswith("Recovery blocker: ") and c["evidence_refs"][0].startswith("recovery:") for c in n["claims"])
    assert any("Recovery phase is NOT_VERIFIED" in c["text"] for c in ask(env, iid, "what_is_happening")["claims"])
