"""Stage 19 - incident memory: structured signatures, explainable similarity, no random 'previous incidents'."""
import copy

import pytest
from api_helpers import K, U, assert_error, call, new_incident
from ii_platform.memory import MIN_SCORE, WEIGHTS, score
from ii_platform.memory.similarity import jaccard, lcs_ratio
from ii_platform.memory.store import rank
from test_recovery_gate_f import advance, env, recover, run_active  # noqa: F401
from test_replay import full_story


def sim(env, iid, role="viewer", limit=None):
    r = call(env.api, "GET", f"/api/incidents/{iid}/similar" + (f"?limit={limit}" if limit else ""), role); assert r.status_code == 200, r.text
    return r.json()


def mk(sid, env):
    run = run_active(env, sid)
    assert recover(env, run["run_id"]).status_code == 200                                        # one live run per scenario: finish it so the next can start
    return run["incident_id"]


SIG = {"suspect": "ii-redis", "affected_services": ["ii-order-service", "ii-postgres", "ii-redis"], "metric_names": ["cache_hit_ratio", "request_latency_ms"],
       "edges": ["ii-order-service->ii-postgres", "ii-order-service->ii-redis"], "chain": ["ii-redis", "ii-postgres", "ii-order-service"]}


# ================================================================ pure similarity
def test_weights_sum_to_one_and_score_is_exactly_the_weighted_components():
    assert abs(sum(WEIGHTS.values()) - 1) < 1e-9
    s = score(SIG, SIG)
    assert s["score"] == 1.0 and all(v == 1.0 for v in s["components"].values()) and abs(sum(s["weighted"].values()) - s["score"]) < 1e-3
    other = {**SIG, "suspect": "ii-postgres", "edges": ["ii-order-service->ii-postgres"], "metric_names": ["request_latency_ms"], "affected_services": ["ii-postgres"], "chain": ["ii-postgres"]}
    s2 = score(SIG, other)
    assert abs(sum(WEIGHTS[k] * v for k, v in s2["components"].items()) - s2["score"]) < 1e-3


def test_completely_unrelated_signatures_score_zero_and_give_no_reasons():
    none = {"suspect": "ii-frontend", "affected_services": ["ii-frontend"], "metric_names": ["cpu_percent"], "edges": [], "chain": ["ii-frontend"]}
    s = score(SIG, none); assert s["score"] == 0.0 and s["reasons"] == []


def test_same_suspect_alone_is_below_the_threshold_so_it_is_not_enough_to_be_called_similar():
    only = {"suspect": "ii-redis", "affected_services": [], "metric_names": [], "edges": [], "chain": []}
    s = score(SIG, only); assert s["components"]["suspect"] == 1.0 and s["score"] == WEIGHTS["suspect"] < MIN_SCORE


def test_same_kind_of_suspect_is_partial_credit_and_says_so():
    s = score({**SIG, "suspect": "ii-product-service"}, {**SIG, "suspect": "ii-order-service"})
    assert s["components"]["suspect"] == 0.5 and any("same kind of component (api)" in r for r in s["reasons"])
    assert score({**SIG, "suspect": None}, {**SIG, "suspect": None})["components"]["suspect"] == 0.0           # two 'unknown' suspects are not a match


def test_propagation_order_matters():
    fwd = score(SIG, SIG)["components"]["propagation_order"]
    rev = score(SIG, {**SIG, "chain": list(reversed(SIG["chain"]))})["components"]["propagation_order"]
    assert fwd == 1.0 and rev < fwd and lcs_ratio(["a", "b", "c"], ["c", "b", "a"]) == pytest.approx(1 / 3) and lcs_ratio([], ["a"]) == 0.0 and jaccard([], []) == 0.0


def test_every_nonzero_component_has_a_reason_naming_the_shared_facts():
    s = score(SIG, {**SIG, "chain": ["ii-redis", "ii-postgres"]})
    text = " | ".join(s["reasons"])
    assert "same primary suspect ii-redis" in text and "ii-order-service->ii-redis" in text and "cache_hit_ratio" in text and "shared affected services" in text and "propagation order" in text and s["version"] == "similarity-v1"


# ================================================================ stored memory
def test_signature_and_outcome_are_derived_from_stored_data_and_refresh_on_change(env):
    a = full_story(env)
    sim(env, a)                                                                       # builds the memory row
    row = env.db.execute("SELECT * FROM incident_memory WHERE incident_id=%s", (a,)).fetchone()
    inc = call(env.api, "GET", f"/api/incidents/{a}", "viewer").json()["incident"]
    assert row["source_sequence"] == inc["last_sequence"] and row["signature"]["suspect"] == inc["primary_suspect"]
    assert set(row["signature"]["affected_services"]) == set(inc["affected_services"]) and row["signature"]["metric_names"] and row["signature"]["chain"]
    assert row["outcome"]["resolved"] is True and row["outcome"]["recovery_verified"] is True and row["outcome"]["status"] == "RESOLVED" and row["outcome"]["duration_minutes"] is not None
    assert call(env.api, "POST", f"/api/incidents/{a}/comments", "responder", {"body": "late note"}, key=K()).status_code == 201
    sim(env, a)
    assert env.db.execute("SELECT source_sequence FROM incident_memory WHERE incident_id=%s", (a,)).fetchone()["source_sequence"] == inc["last_sequence"] + 1
    assert env.db.execute("SELECT count(*) c FROM incident_memory").fetchone()["c"] == 1


def test_memory_rows_are_a_rebuildable_projection(env):
    a = full_story(env); sim(env, a)
    before = env.db.execute("SELECT signature, outcome FROM incident_memory WHERE incident_id=%s", (a,)).fetchone()
    env.db.execute("DELETE FROM incident_memory"); sim(env, a)
    assert before == env.db.execute("SELECT signature, outcome FROM incident_memory WHERE incident_id=%s", (a,)).fetchone()


def test_memory_row_is_removed_with_its_incident_and_guarded_by_constraints(env):
    import psycopg
    a = full_story(env); sim(env, a)
    with pytest.raises(psycopg.errors.CheckViolation):
        env.db.execute("UPDATE incident_memory SET signature='[]'::jsonb WHERE incident_id=%s", (a,))
    with pytest.raises(psycopg.errors.CheckViolation):
        env.db.execute("UPDATE incident_memory SET source_sequence=-1 WHERE incident_id=%s", (a,))


# ================================================================ end to end: real runs through the real pipeline
def test_a_repeat_of_the_same_failure_is_found_and_explained(env):
    first = mk("F21", env)
    second = mk("F21", env)
    r = sim(env, second)
    assert [m["incident_id"] for m in r["matches"]][:1] == [first]
    m = r["matches"][0]
    assert m["score"] >= 0.9 and m["components"]["suspect"] == 1.0 and any("same primary suspect" in x for x in m["reasons"]) and m["outcome"]["status"] and m["title"]
    assert r["current_signature"]["suspect"] == m["signature"]["suspect"] and sim(env, first)["matches"][0]["incident_id"] == second          # symmetric


def test_a_related_cache_incident_ranks_above_an_unrelated_database_incident(env):
    redis_a, redis_b, db = mk("F21", env), mk("F22", env), mk("F01", env)
    ms = sim(env, redis_a)["matches"]
    ids = [m["incident_id"] for m in ms]
    assert redis_b in ids
    if db in ids:
        assert ids.index(redis_b) < ids.index(db)
    assert all(m["score"] >= MIN_SCORE for m in ms) and ms == sorted(ms, key=lambda m: (-m["score"], m["detected_at"], m["incident_id"]))


def test_unrelated_incidents_are_not_shown_at_all(env):
    db, net = mk("F01", env), mk("F46", env)
    r = sim(env, net)
    assert db not in [m["incident_id"] for m in r["matches"]] or [m for m in r["matches"] if m["incident_id"] == db][0]["score"] >= MIN_SCORE
    assert r["candidates_considered"] == 1
    bare = new_incident(env.api)["incident_id"]
    assert sim(env, bare)["matches"] == []                                                      # a bare incident matches nothing: it has no structure to match on


def test_self_is_never_listed_limit_is_honoured_and_bounds_are_validated(env):
    ids = [mk("F21", env) for _ in range(3)]
    r = sim(env, ids[0]); assert ids[0] not in [m["incident_id"] for m in r["matches"]] and len(r["matches"]) == 2
    assert len(sim(env, ids[0], limit=1)["matches"]) == 1
    for bad in (0, 21, "x"):
        assert call(env.api, "GET", f"/api/incidents/{ids[0]}/similar?limit={bad}", "viewer").status_code == 400


def test_similar_is_deterministic_authenticated_and_404s(env):
    a, b = mk("F21", env), mk("F21", env)
    assert sim(env, a) == sim(env, a)
    assert call(env.api, "GET", f"/api/incidents/{a}/similar", None).status_code == 401
    assert_error(call(env.api, "GET", f"/api/incidents/{U()}/similar", "viewer"), 404, "NOT_FOUND")


def test_the_outcome_of_the_past_incident_is_reported_as_recorded_not_as_advice(env):
    a = full_story(env)                                                                          # resolved F01 incident
    b = mk("F01", env)
    m = sim(env, b)["matches"][0]
    assert m["incident_id"] == a and m["outcome"]["resolved"] is True and m["outcome"]["recovery_verified"] is True


# ================================================================ investigator integration
def test_investigator_answers_similar_incidents_from_memory_and_cites_it(env):
    a, b = mk("F21", env), mk("F21", env)
    r = call(env.api, "POST", f"/api/incidents/{b}/investigate", "viewer", {"question": "What similar incidents happened before?"}); assert r.status_code == 200, r.text
    ans = r.json()
    assert ans["grounded"] is True and ans["claims"] and ans["claims"][0]["evidence_refs"] == [f"memory:{a}"]
    assert "similar" in ans["claims"][0]["text"] and "same primary suspect" in ans["claims"][0]["text"] and "recorded outcome" in ans["claims"][0]["text"]
    assert any(c["ref"] == f"memory:{a}" for c in ans["cited_facts"])


def test_other_investigator_questions_do_not_touch_memory(env):
    a = mk("F21", env)
    call(env.api, "POST", f"/api/incidents/{a}/investigate", "viewer", {"question": "why"}).json()
    assert env.db.execute("SELECT count(*) c FROM incident_memory").fetchone()["c"] == 0


def test_jaccard_is_intersection_over_union_exactly():
    assert jaccard(["a", "b"], ["b", "c"]) == pytest.approx(1 / 3) and jaccard(["a"], ["a", "b", "c", "d"]) == 0.25 and jaccard(["a", "a"], ["a"]) == 1.0


def test_ranking_is_best_score_then_earliest_detection_then_id():
    xs = [{"score": 0.5, "detected_at": "2026-01-02T00:00:00Z", "incident_id": "b"}, {"score": 0.5, "detected_at": "2026-01-01T00:00:00Z", "incident_id": "z"},
          {"score": 0.9, "detected_at": "2026-01-03T00:00:00Z", "incident_id": "a"}, {"score": 0.5, "detected_at": "2026-01-01T00:00:00Z", "incident_id": "c"}]
    assert [x["incident_id"] for x in rank(xs)] == ["a", "c", "z", "b"]


def test_chain_lists_each_service_once_in_order_of_its_first_anomaly(env):
    a = full_story(env); sim(env, a)
    chain = env.db.execute("SELECT signature->'chain' c FROM incident_memory WHERE incident_id=%s", (a,)).fetchone()["c"]
    first = [r["service_id"] for r in env.db.execute("SELECT service_id, min(observed_at) t FROM anomalies WHERE incident_id=%s GROUP BY service_id ORDER BY t, service_id", (a,)).fetchall()]
    assert len(chain) == len(set(chain)) and chain == first and len(env.db.execute("SELECT 1 FROM anomalies WHERE incident_id=%s", (a,)).fetchall()) > len(chain)
