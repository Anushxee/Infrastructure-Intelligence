"""Stage 13 - contextual runbooks: generic matching on stored incident data, validated suggestions, end-to-end follow-through."""
import json, re
import pytest
from api_helpers import K, call, make_client, new_incident
from ii_platform.actions import catalog
from ii_platform.actions.executor import Executor
from ii_platform.actions.runbooks import runbook_defs
from ii_shared import contracts
from test_impact_platform import chain
from test_correlation_platform import PG


@pytest.fixture
def api(db, pg_url):
    with make_client(pg_url, executor=Executor(mode="dry_run")) as c:
        yield c


def rb(api, iid, role="viewer"):
    r = call(api, "GET", f"/api/incidents/{iid}/runbook", role); assert r.status_code == 200, r.text
    return r.json()


def steps(book):
    return {s["step_id"]: s for s in book["steps"]}


def set_suspect(db, iid, suspect):
    db.execute("UPDATE incidents SET primary_suspect=%s WHERE id=%s", (suspect, iid))


# ============================================================ static consistency of the data file
def test_runbook_data_is_internally_consistent():
    d = runbook_defs(); cat = catalog.catalog()["actions"]
    ids = [b["runbook_id"] for b in d["runbooks"]]
    assert len(ids) == len(set(ids)) and sum(1 for b in d["runbooks"] if not b["applies_when"]) == 1          # exactly one generic fallback
    for b in d["runbooks"]:
        sids = [s["step_id"] for s in b["steps"]]
        assert len(sids) == len(set(sids)) and b["steps"][-1]["kind"] == "verify"
        assert any(s["kind"] == "verify" for s in b["steps"]), b["runbook_id"]
        for s in b["steps"]:
            assert s["kind"] in ("investigate", "action", "verify") and s["text"].strip()
            assert (s["kind"] == "action") == ("action" in s)
            if "action" in s:
                a = s["action"]; assert a["action_type"] in cat and set(a["parameters_from"].values()) <= {"primary_suspect"}
        # a kind-matched runbook must never suggest an action its own matched suspect cannot take (the suggestion would be dead on arrival)
        kinds = b["applies_when"].get("suspect_kinds") if b["applies_when"] and not b["applies_when"].get("metrics_any") else None
        for s in b["steps"]:
            if kinds and "action" in s:
                for svc, k in d["service_kinds"].items():
                    if k in kinds:
                        assert svc in cat[s["action"]["action_type"]]["targets"], (b["runbook_id"], s["step_id"], svc)


def test_runbooks_never_mention_scenarios_or_special_case_failures():
    text = (contracts.shared_dir() / "constants" / "runbooks.json").read_text() + open(__import__("ii_platform.actions.runbooks", fromlist=["x"]).__file__).read()
    assert not re.search(r"\bF\d{2}\b", text) and "scenario_id" not in text and "scenario ==" not in text


def test_declared_service_kinds_cover_the_known_services():
    kinds = runbook_defs()["service_kinds"]
    assert {"ii-postgres": "database", "ii-redis": "cache"}.items() <= kinds.items() and set(kinds.values()) <= {"frontend", "api", "database", "cache"}


# ============================================================ matching on a REAL pipeline incident
def test_real_incident_gets_the_database_runbook_from_its_stored_rca_suspect(api, db):
    iid, *_ = chain(api)
    out = rb(api, iid)
    assert out["primary_suspect"] == PG and out["suspect_kind"] == "database" and out["anomalous_metrics"]
    top = out["runbooks"][0]
    assert top["runbook_id"] == "database-unavailable-or-saturated" and any(PG in r and "database" in r for r in top["match_reasons"])
    st = steps(top)
    assert st["db-3"]["kind"] == "investigate" and st["db-3"]["suggested_action"] is None
    sug = st["db-4"]["suggested_action"]
    assert sug == {"action_type": "RESTART_DATABASE", "parameters": {"service_id": PG, "grace_seconds": 20}, "valid": True, "problem": None, "risk_level": "high",
                   "approval": "a different admin must approve", "open_action": None}
    assert "guidance only" in out["note"].lower() and rb(api, iid) == out                                  # deterministic, read-only


def test_following_a_suggestion_goes_through_the_normal_gates_and_links_back(api, db):
    iid, *_ = chain(api)
    sug = steps(rb(api, iid)["runbooks"][0])["db-4"]["suggested_action"]
    r = call(api, "POST", f"/api/incidents/{iid}/actions", "responder", {"action_type": sug["action_type"], "parameters": sug["parameters"], "reason": "runbook step db-4"}, key=K())
    assert r.status_code == 201 and r.json()["action"]["status"] == "PENDING_APPROVAL"                    # NOT executed by merely being suggested
    aid = r.json()["action"]["action_id"]
    assert steps(rb(api, iid)["runbooks"][0])["db-4"]["suggested_action"]["open_action"] == {"action_id": aid, "status": "PENDING_APPROVAL"}
    assert call(api, "POST", f"/api/actions/{aid}/approve", "admin", None, key=K()).status_code == 200
    done = call(api, "POST", f"/api/actions/{aid}/execute", "responder").json()["action"]
    assert done["status"] == "SUCCEEDED" and done["result"]["mode"] == "dry_run" and done["result"]["effects_applied"] is False
    assert call(api, "GET", f"/api/incidents/{iid}", "viewer").json()["incident"]["status"] == "DETECTED"   # still not 'recovered'


@pytest.mark.parametrize("suspect,expected_top,sug_step,sug_valid", [
    ("ii-redis", "cache-degradation", "cache-3", True),
    ("ii-product-service", "service-errors-or-latency", "svc-3", True),
    ("ii-frontend", "service-errors-or-latency", "svc-2", True),
])
def test_matching_is_generic_over_the_declared_service_kind(api, db, suspect, expected_top, sug_step, sug_valid):
    iid = new_incident(api)["incident_id"]; set_suspect(db, iid, suspect)
    out = rb(api, iid)
    assert out["suspect_kind"] == runbook_defs()["service_kinds"][suspect] and out["runbooks"][0]["runbook_id"] == expected_top
    sug = steps(out["runbooks"][0])[sug_step]["suggested_action"]
    assert sug["valid"] is sug_valid and sug["parameters"]["service_id"] == suspect and sug["problem"] is None


def test_an_invalid_suggestion_is_shown_as_invalid_with_the_reason_not_hidden(api, db):
    iid = new_incident(api)["incident_id"]; set_suspect(db, iid, "ii-postgres")
    db.execute("INSERT INTO anomalies(id,incident_id,service_id,metric,observed_value,severity,confidence,observed_at,payload) VALUES (gen_random_uuid(),%s,'ii-postgres','cpu_percent',99,'high',0.9,now(),'{}')", (iid,))
    out = rb(api, iid)
    ids = [b["runbook_id"] for b in out["runbooks"]]
    assert ids[0] == "database-unavailable-or-saturated" and "resource-pressure" in ids
    bad = steps(next(b for b in out["runbooks"] if b["runbook_id"] == "resource-pressure"))["res-3"]["suggested_action"]
    assert bad["valid"] is False and bad["parameters"] is None and "not an allowed target" in bad["problem"] and "RESTART_SERVICE" in bad["problem"]
    assert any("cpu_percent" in r for b in out["runbooks"] if b["runbook_id"] == "resource-pressure" for r in b["match_reasons"])


def test_metric_match_alone_selects_a_runbook_without_any_suspect(api, db):
    iid = new_incident(api)["incident_id"]
    db.execute("INSERT INTO anomalies(id,incident_id,service_id,metric,observed_value,severity,confidence,observed_at,payload) VALUES (gen_random_uuid(),%s,'ii-order-service','queue_depth',900,'high',0.9,now(),'{}')", (iid,))
    out = rb(api, iid)
    assert out["primary_suspect"] is None and out["suspect_kind"] is None and out["anomalous_metrics"] == ["queue_depth"]
    assert [b["runbook_id"] for b in out["runbooks"]] == ["queue-backlog"]


def test_no_suspect_and_no_matching_metric_falls_back_to_generic_triage_and_says_why(api, db):
    iid = new_incident(api)["incident_id"]
    out = rb(api, iid)
    assert [b["runbook_id"] for b in out["runbooks"]] == ["generic-triage"] and "no specific runbook matched" in out["runbooks"][0]["match_reasons"][0]
    sug = steps(out["runbooks"][0])["gen-3"]["suggested_action"]
    assert sug["valid"] is False and "no primary suspect" in sug["problem"]                                  # cannot invent a target
    set_suspect(db, iid, "some-undeclared-service")
    out2 = rb(api, iid)
    assert out2["suspect_kind"] is None and out2["runbooks"][0]["runbook_id"] == "generic-triage"
    assert not steps(out2["runbooks"][0])["gen-3"]["suggested_action"]["valid"]


def test_runbook_endpoint_404_and_read_access(api, db):
    assert call(api, "GET", "/api/incidents/00000000-0000-4000-8000-0000000000ee/runbook", "viewer").status_code == 404
    iid = new_incident(api)["incident_id"]
    assert all(call(api, "GET", f"/api/incidents/{iid}/runbook", r).status_code == 200 for r in ("viewer", "responder", "admin"))
    assert call(api, "GET", f"/api/incidents/{iid}/runbook", "service").status_code == 403
