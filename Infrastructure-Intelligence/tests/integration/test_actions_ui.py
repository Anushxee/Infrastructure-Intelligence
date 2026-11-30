"""Stage 13 - Incident Room: runbook guidance + actions panel (real Chromium, real server, real pipeline incident)."""
import json, urllib.request
import pytest
from api_helpers import TOK
from test_ui import browser, live, open_room, seed  # noqa: F401  (fixtures + helpers)


def http(live, method, path, role, body=None, key=None):
    h = {"Authorization": "Bearer " + TOK[role], "Content-Type": "application/json"}
    if key: h["Idempotency-Key"] = key
    try:
        return json.loads(urllib.request.urlopen(urllib.request.Request(live + path, method=method, headers=h, data=None if body is None else json.dumps(body).encode())).read())
    except urllib.error.HTTPError as e:
        return {"_status": e.code, **json.loads(e.read())}


def ask(live, iid, role="responder", atype="RESTART_SERVICE", sid="ii-order-service", reason="needs a restart", key="key-act-0000000001"):
    return http(live, "POST", f"/api/incidents/{iid}/actions", role, {"action_type": atype, "parameters": {"service_id": sid}, "reason": reason}, key=key)["action"]


def test_runbook_panel_shows_matched_guidance_and_prefills_a_request_without_running_it(live, browser):
    iid, rca, _ = seed(live)
    ctx, pg = open_room(browser, live, iid)
    pg.wait_for_selector("[data-runbook]")
    rb = http(live, "GET", f"/api/incidents/{iid}/runbook", "viewer")
    assert pg.locator("[data-runbook]").count() == len(rb["runbooks"]) >= 1
    assert pg.get_attribute("[data-runbook]", "data-runbook") == rb["runbooks"][0]["runbook_id"] and rb["primary_suspect"] in pg.inner_text("#runbook")
    assert "Guidance only" in pg.inner_text("#runbook")
    step = next(s for b in rb["runbooks"][:1] for s in b["steps"] if s["suggested_action"] and s["suggested_action"]["valid"])
    pg.click(f'[data-prefill="{step["step_id"]}"]')
    assert pg.input_value("#act-type") == step["suggested_action"]["action_type"] and pg.input_value("#act-target") == step["suggested_action"]["parameters"]["service_id"]
    assert pg.input_value("#act-reason")                                                       # prefilled, but nothing was submitted
    assert http(live, "GET", f"/api/incidents/{iid}/actions", "viewer")["count"] == 0
    assert pg.errors == [], pg.errors
    ctx.close()


def test_request_form_offers_only_catalog_actions_and_their_allowlisted_targets_and_no_command_field(live, browser):
    iid, _, _ = seed(live)
    ctx, pg = open_room(browser, live, iid)
    cat = http(live, "GET", "/api/actions/catalog", "viewer")
    assert pg.eval_on_selector_all("#act-type option", "o => o.map(x => x.value)") == [a["action_type"] for a in cat["actions"]]
    for a in cat["actions"]:
        pg.select_option("#act-type", a["action_type"])
        assert pg.eval_on_selector_all("#act-target option", "o => o.map(x => x.value)") == a["targets"]
    kinds = pg.eval_on_selector_all("#action-form input, #action-form select, #action-form textarea", "e => e.map(x => x.tagName + ':' + (x.type || ''))")
    assert sorted(kinds) == sorted(["SELECT:select-one", "SELECT:select-one", "INPUT:number", "INPUT:text"]), kinds       # types, target, bounded number, reason: nothing free-form but the reason
    assert "DRY RUN" in pg.inner_text("#actions-mode")
    ctx.close()


def test_two_person_flow_in_the_browser_approve_then_execute_dry_run_is_honest(live, browser):
    iid, _, _ = seed(live)
    a = ask(live, iid)                                                                          # alice (responder) requests
    ctx, pg = open_room(browser, live, iid, role="admin")                                       # root (admin) can approve
    li = f'[data-action-id="{a["action_id"]}"]'
    assert "PENDING APPROVAL" in pg.inner_text(li) and pg.is_enabled(f"[data-approve='{a['action_id']}']")
    status_before = pg.inner_text(".room-title .pill.info")
    pg.click(f"[data-approve='{a['action_id']}']"); pg.wait_for_selector(f"{li}[data-status='APPROVED']")
    pg.click(f"[data-execute='{a['action_id']}']"); pg.wait_for_selector(f"{li}[data-status='SUCCEEDED']")
    txt = pg.inner_text(li)
    assert "DRY RUN - nothing changed" in txt and "DRY RUN: would run `docker restart" in txt and "NOT recovery" in txt
    assert pg.inner_text(".room-title .pill.info") == status_before                             # an action did not move the incident
    assert "No recovery evidence" in pg.inner_text("#recovery-none")
    assert pg.locator("#timeline li", has_text="action executed").count() == 1 and "DRY RUN" in pg.inner_text("#timeline")
    assert pg.locator("#audit tr", has_text="ACTION_EXECUTED").count() == 1
    assert pg.errors == [], pg.errors
    ctx.close()


def test_requester_cannot_approve_own_action_and_responder_sees_why(live, browser):
    iid, _, _ = seed(live)
    ctx, pg = open_room(browser, live, iid, role="admin")
    pg.select_option("#act-type", "RESTART_SERVICE")                                            # medium risk: needs a second person (the default option is the read-only health check)
    pg.fill("#act-reason", "pool is saturated"); pg.click("#action-form button[type=submit]")
    pg.wait_for_selector("#action-list li")
    aid = pg.get_attribute("#action-list li", "data-action-id")
    assert pg.is_disabled(f"[data-approve='{aid}']") and "different admin" in pg.get_attribute(f"[data-approve='{aid}']", "title")
    ctx.close()
    ctx2, pg2 = open_room(browser, live, iid, role="responder")
    assert pg2.locator("[data-approve]").count() == 0 and "Waiting for an admin" in pg2.inner_text("#action-list")
    ctx2.close()


def test_a_viewer_sees_actions_but_cannot_request_them(live, browser):
    iid, _, _ = seed(live)
    ask(live, iid)
    ctx, pg = open_room(browser, live, iid, role="viewer")
    assert pg.locator("#action-list li").count() == 1 and pg.locator("#action-form").count() == 0 and "Read-only role" in pg.inner_text("main")
    ctx.close()


def test_server_rejection_is_shown_not_swallowed(live, browser):
    iid, _, _ = seed(live)
    ctx, pg = open_room(browser, live, iid)
    pg.fill("#act-reason", "first"); pg.click("#action-form button[type=submit]"); pg.wait_for_selector("#action-list li")
    pg.fill("#act-reason", "again"); pg.click("#action-form button[type=submit]")
    pg.wait_for_selector(".toast.error"); assert "DUPLICATE_ACTION" in pg.inner_text(".toast.error")
    assert pg.locator("#action-list li").count() == 1
    ctx.close()


def test_other_users_decision_appears_live_and_a_half_typed_request_survives_the_redraw(live, browser):
    iid, _, _ = seed(live)
    a = ask(live, iid, sid="ii-frontend")
    ctx, pg = open_room(browser, live, iid, role="responder")
    pg.select_option("#act-type", "FLUSH_CACHE"); pg.fill("#act-reason", "half typed reason")
    http(live, "POST", f"/api/actions/{a['action_id']}/approve", "admin")                       # another user acts
    pg.wait_for_selector(f"[data-action-id='{a['action_id']}'][data-status='APPROVED']", timeout=15000)
    assert pg.input_value("#act-type") == "FLUSH_CACHE" and pg.input_value("#act-reason") == "half typed reason"
    ctx.close()


def test_hostile_action_reason_is_text_not_markup(live, browser):
    iid, _, _ = seed(live)
    evil = '<img src=x onerror="window.__pwn=1">'
    ask(live, iid, reason=evil)
    ctx, pg = open_room(browser, live, iid)
    assert evil in pg.inner_text("#action-list") and pg.evaluate("window.__pwn") is None and pg.locator("#action-list img").count() == 0
    ctx.close()
