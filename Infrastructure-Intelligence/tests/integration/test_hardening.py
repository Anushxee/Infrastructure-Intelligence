"""Stage 21 - hardening: randomised state-machine walks that must never break an invariant, API restart during an active incident, and two responders working one incident at once."""
import json, random, threading

import pytest
from api_helpers import K, ROOT, TOK, U, call, make_client, new_incident

SM = json.loads((ROOT / "shared/constants/incident_state_machine.json").read_text())
ALL = sorted({*SM["transitions"], *(t for v in SM["transitions"].values() for t in v)})
VISITED, ATTEMPTED = set(), set()                                                                    # filled by the walks; asserted by the last walk test so the walks cannot silently stay shallow
ROLES = ["viewer", "responder", "responder2", "admin", "service"]


def snap(api, iid):
    inc = call(api, "GET", f"/api/incidents/{iid}", "viewer").json()["incident"]
    tl = call(api, "GET", f"/api/incidents/{iid}/timeline?limit=1000", "viewer").json()
    return inc, tl["events"]


def check_stream(inc, evs):
    assert [e["sequence"] for e in evs] == list(range(1, len(evs) + 1)) and inc["last_sequence"] == len(evs)          # gapless, head matches the incident
    assert len({e["event_id"] for e in evs}) == len(evs)
    for e in (x for x in evs if x["event_type"] == "INCIDENT_STATUS_CHANGED"):
        assert e["payload"]["to_status"] in SM["transitions"]                                                         # every recorded change names a real state
    last = [e for e in evs if e["event_type"] == "INCIDENT_STATUS_CHANGED"]
    if last: assert last[-1]["payload"]["to_status"] == inc["status"]                                                 # the incident row agrees with its own log


# ------------------------------------------------------------------ randomised walks
@pytest.mark.parametrize("seed", range(20))
def test_random_transition_walks_never_break_an_invariant(db, pg_url, seed):
    rnd = random.Random(seed)
    with make_client(pg_url) as api:
        iid = new_incident(api)["incident_id"]
        for _ in range(40):
            before, evs_before = snap(api, iid)
            legal = SM["transitions"][before["status"]]
            target = rnd.choice(legal) if legal and rnd.random() < .6 else rnd.choice(ALL)                         # mostly legal moves, so walks reach deep states (RECOVERY_VERIFY, RESOLVED edges)
            role = rnd.choice(ROLES) if rnd.random() < .3 else "responder"
            if target == "FALSE_POSITIVE" and rnd.random() < .85: target = rnd.choice(ALL[:6] + legal[:1])
            body = {"status": target}
            if rnd.random() < .5: body["reason"] = rnd.choice(["because", "  ", "", "regressed after fix"])
            stale = rnd.random() < .2
            if rnd.random() < .6: body["expected_version"] = max(1, before["version"] - 1) if stale else before["version"]
            r = call(api, "PATCH", f"/api/incidents/{iid}/status", role, body, key=K())
            after, evs_after = snap(api, iid)
            assert r.status_code < 500, (seed, body, role, r.text)
            edge = f"{before['status']}->{target}"
            if r.status_code == 200:
                assert role in ("responder", "responder2", "admin")                                                   # only humans with the permission
                assert target in SM["transitions"][before["status"]], edge                                          # only edges the table allows
                assert edge not in SM["guards"], f"guarded edge {edge} succeeded without its evidence"             # no manual RESOLVED / REOPENED
                if edge in SM["reason_required"]: assert (body.get("reason") or "").strip(), edge                  # D-27
                assert after["status"] == target and after["last_sequence"] == before["last_sequence"] + 1
                assert not (stale and "expected_version" in body and body["expected_version"] != before["version"]), "stale version accepted"
            else:
                assert r.status_code in (400, 403, 409, 422), (r.status_code, r.text)
                assert (after["status"], after["last_sequence"], after["version"]) == (before["status"], before["last_sequence"], before["version"])    # refused = nothing changed
                assert len(evs_after) == len(evs_before)
                if role in ("viewer", "service"): assert r.status_code == 403
            check_stream(after, evs_after); VISITED.add(after["status"]); ATTEMPTED.add(edge)
        final, evs = snap(api, iid)
        assert final["status"] != "RESOLVED"                                                                          # nothing here supplied recovery evidence


def test_the_walks_were_deep_enough_to_try_the_guarded_edges():                                                # must run after the walks (same module, file order)
    assert {"MITIGATING", "RECOVERY_VERIFY"} <= VISITED, VISITED
    assert "RECOVERY_VERIFY->RESOLVED" in ATTEMPTED, "no walk ever tried to resolve without evidence"


# ------------------------------------------------------------------ restart during an active incident
def test_api_restart_during_an_active_incident_loses_nothing_and_continues_the_sequence(db, pg_url):
    key = K()
    with make_client(pg_url) as a1:
        iid = new_incident(a1)["incident_id"]
        for s in ("ACKNOWLEDGED", "TRIAGED", "INVESTIGATING"): assert call(a1, "PATCH", f"/api/incidents/{iid}/status", "responder", {"status": s}, key=K()).status_code == 200
        t = call(a1, "POST", f"/api/incidents/{iid}/tasks", "responder", {"title": "check the pool"}, key=K()); assert t.status_code == 201, t.text
        c = call(a1, "POST", f"/api/incidents/{iid}/comments", "responder", {"body": "looking"}, key=key); assert c.status_code == 201
        inc1, evs1 = snap(a1, iid)
    with make_client(pg_url) as a2:                                                                                  # brand-new app instance, same database (process restart)
        inc2, evs2 = snap(a2, iid)
        assert inc2 == inc1 and evs2 == evs1                                                                         # identical durable state
        r = call(a2, "POST", f"/api/incidents/{iid}/comments", "responder", {"body": "looking"}, key=key)           # client retries the pre-restart request
        assert r.status_code in (200, 201) and r.json() == c.json() and len(snap(a2, iid)[1]) == len(evs1)         # replayed, not duplicated
        stale = call(a2, "PATCH", f"/api/incidents/{iid}/status", "responder", {"status": "MITIGATING", "expected_version": inc1["version"] - 1}, key=K())
        assert stale.status_code == 409
        ok = call(a2, "PATCH", f"/api/incidents/{iid}/status", "responder", {"status": "MITIGATING", "expected_version": inc1["version"]}, key=K()); assert ok.status_code == 200
        inc3, evs3 = snap(a2, iid)
        assert [e["sequence"] for e in evs3] == list(range(1, len(evs1) + 2)) and evs3[:len(evs1)] == evs1          # continued, history untouched
        catch = call(a2, "GET", f"/api/incidents/{iid}/timeline?after_sequence={inc1['last_sequence']}", "viewer").json()["events"]
        assert [e["sequence"] for e in catch] == [inc1["last_sequence"] + 1]                                         # a client reconnecting with its old cursor gets exactly what it missed


# ------------------------------------------------------------------ two responders at once
def test_two_responders_writing_one_incident_concurrently_lose_and_duplicate_nothing(db, pg_url):
    with make_client(pg_url) as api:
        iid = new_incident(api)["incident_id"]
        errs, N = [], 12
        def work(role, tag):
            try:
                for i in range(N):
                    r = call(api, "POST", f"/api/incidents/{iid}/comments", role, {"body": f"{tag}-{i}"}, key=K()); assert r.status_code == 201, r.text
                    r = call(api, "POST", f"/api/incidents/{iid}/tasks", role, {"title": f"{tag}-task-{i}"}, key=K()); assert r.status_code == 201, r.text
            except Exception as e:                                                                                   # noqa: BLE001
                errs.append(repr(e))
        ts = [threading.Thread(target=work, args=a) for a in (("responder", "alice"), ("responder2", "bob"))]
        [t.start() for t in ts]; [t.join(60) for t in ts]
        assert not errs, errs
        inc, evs = snap(api, iid)
        check_stream(inc, evs)
        assert len(evs) == 1 + 2 * 2 * N                                                                             # creation + every comment and task, none lost
        bodies = [c["body"] for c in call(api, "GET", f"/api/incidents/{iid}/comments", "viewer").json()["items"]]
        assert sorted(bodies) == sorted(f"{t}-{i}" for t in ("alice", "bob") for i in range(N))


def test_two_responders_racing_one_status_change_exactly_one_wins_and_the_loser_sees_the_truth(db, pg_url):
    with make_client(pg_url) as api:
        iid = new_incident(api)["incident_id"]; v = snap(api, iid)[0]["version"]
        res = {}
        def go(role, target): res[role] = call(api, "PATCH", f"/api/incidents/{iid}/status", role, {"status": target, "expected_version": v}, key=K())
        a, b = threading.Thread(target=go, args=("responder", "ACKNOWLEDGED")), threading.Thread(target=go, args=("responder2", "FALSE_POSITIVE"))
        a.start(); b.start(); a.join(30); b.join(30)
        codes = sorted(r.status_code for r in res.values()); assert codes == [200, 409], codes
        winner = [k for k, r in res.items() if r.status_code == 200][0]
        loser = res["responder2" if winner == "responder" else "responder"]
        assert loser.json()["error"]["code"] in ("VERSION_CONFLICT", "STALE_VERSION", "CONFLICT") or loser.status_code == 409
        inc, evs = snap(api, iid); check_stream(inc, evs)
        assert inc["status"] in ("ACKNOWLEDGED", "FALSE_POSITIVE") and len(evs) == 2
