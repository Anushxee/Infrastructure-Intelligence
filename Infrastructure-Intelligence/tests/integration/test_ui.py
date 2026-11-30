"""Stage 10 - Incident Room UI.
Static guarantees (CSP, no inline code, no innerHTML, no hardcoded incident/service names, theme tokens) + the state-machine meta endpoint always run.
Browser tests drive a REAL Chromium against a REAL uvicorn server on a throw-away database filled by the REAL pipeline (scripts/demo/seed_incident_room.py);
they skip only when Playwright/Chromium is not installed (set II_REQUIRE_BROWSER=1 to make that a failure)."""
import importlib.util, json, os, re, socket, threading, time
from pathlib import Path
import pytest
from api_helpers import PRINCIPALS, ROOT, TOK, assert_error, call, make_client

UI = ROOT / "frontend" / "incident-room"
JS = sorted(UI.rglob("*.js"))


@pytest.fixture
def api(db, pg_url):
    with make_client(pg_url) as c:
        yield c


def hexlum(h):
    r, g, b = (int(h[i:i + 2], 16) / 255 for i in (1, 3, 5))
    f = lambda c: c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b)


def contrast(a, b):
    la, lb = sorted((hexlum(a), hexlum(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


def tokens(theme):
    css = (UI / "css" / "theme.css").read_text()
    block = re.search(r':root\[data-theme="dark"\]\s*\{(.*?)\}' if theme == "dark" else r':root, :root\[data-theme="light"\]\s*\{(.*?)\}', css, re.S).group(1)
    return dict(re.findall(r"--([\w-]+):\s*(#[0-9a-fA-F]{6})", block))


# ================================================================= static
def test_ui_is_served_with_a_strict_csp(api):
    r = api.get("/ui/")
    assert r.status_code == 200 and "text/html" in r.headers["content-type"]
    csp = r.headers["content-security-policy"]
    assert "script-src 'self'" in csp and "style-src 'self'" in csp and "default-src 'none'" in csp and "unsafe-inline" not in csp and "unsafe-eval" not in csp
    assert r.headers["x-content-type-options"] == "nosniff"
    for path in ("/ui/js/app.js", "/ui/css/theme.css", "/ui/css/app.css", "/ui/js/views/room.js"):
        assert api.get(path).status_code == 200, path
    assert api.get("/", follow_redirects=False).status_code in (302, 307)


def test_static_assets_contain_no_data_and_api_stays_authenticated(api):
    assert_error(api.get("/api/incidents"), 401, "UNAUTHENTICATED")          # the static mount did not weaken the API


def test_no_inline_script_style_or_external_origin_in_html():
    html = (UI / "index.html").read_text()
    assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", html), "inline <script>"
    assert "<style" not in html and not re.search(r'\sstyle="', html) and "on" + "click=" not in html
    assert not re.search(r"(?:src|href)=\"https?://", html), "external resource"


@pytest.mark.parametrize("f", JS, ids=lambda p: p.name)
def test_js_never_uses_unsafe_sinks(f):
    s = f.read_text()
    for bad in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function", "setAttribute(\"style\""):
        assert bad not in s, f"{f.name} uses {bad}"
    assert not re.search(r"https?://", re.sub(r"http://www\.w3\.org/2000/svg", "", s)), f"{f.name} references an external origin"


def test_js_hardcodes_no_incident_service_or_scenario_values():
    """Generic UI: no Nimbus service names, no scenario ids, no scripted incident text."""
    text = "\n".join(f.read_text() for f in JS)
    for forbidden in ("ii-postgres", "ii-order", "ii-product", "ii-frontend", "ii-api-gateway", "nimbus", "F01", "postgres", "probe_success"):
        assert forbidden not in text, forbidden
    assert not re.search(r"\bF\d{2}\b", text)


def test_theme_tokens_light_and_dark_define_the_same_variables_and_dark_is_charcoal_not_black():
    light, dark = tokens("light"), tokens("dark")
    assert set(light) == set(dark) and len(light) > 30
    for name in ("bg", "surface", "surface-2", "code-bg", "graph-node"):
        r, g, b = (int(dark[name][i:i + 2], 16) for i in (1, 3, 5))
        assert dark[name].lower() != "#000000" and min(r, g, b) >= 0x18, f"dark {name} {dark[name]} is too close to pitch black"
        assert max(r, g, b) <= 0x50, f"dark {name} {dark[name]} is not dark"


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_text_and_status_colors_meet_wcag_aa_contrast_in_both_themes(theme):
    t = tokens(theme)
    pairs = [("text", "bg"), ("text", "surface"), ("text-2", "surface"), ("text-3", "surface"), ("text-3", "bg"), ("accent", "surface"), ("accent-text", "accent"),
             ("high-fg", "high-bg"), ("med-fg", "med-bg"), ("low-fg", "low-bg"), ("info-fg", "info-bg"), ("code-fg", "code-bg"),
             ("text", "surface-2"), ("observed", "surface"), ("predicted", "surface"), ("simulated", "surface"), ("high", "surface")]
    bad = [(a, b, round(contrast(t[a], t[b]), 2)) for a, b in pairs if contrast(t[a], t[b]) < 4.5]
    assert not bad, f"{theme}: insufficient contrast {bad}"


def test_theme_toggle_exists_and_theme_is_applied_before_first_paint():
    html = (UI / "index.html").read_text()
    assert 'id="theme-toggle"' in html and html.index("theme-boot.js") < html.index("theme.css")
    boot = (UI / "js" / "theme-boot.js").read_text()
    assert "try" in boot and "ii.theme" in boot                                  # storage access is guarded


# ================================================================= state-machine meta endpoint
def test_state_machine_meta_matches_the_enforced_config_and_needs_auth(api):
    assert_error(call(api, "GET", "/api/meta/state-machine", None), 401, "UNAUTHENTICATED")
    r = call(api, "GET", "/api/meta/state-machine", "viewer")
    assert r.status_code == 200
    cfg = json.loads((ROOT / "shared/constants/incident_state_machine.json").read_text())
    m = r.json()
    assert m["transitions"] == cfg["transitions"] and m["order"] == cfg["order"] and sorted(m["backward"]) == sorted(cfg["backward"])
    assert sorted(m["reason_required"]) == sorted(cfg["reason_required"]) and m["guards"] == cfg["guards"] and m["terminal"] == ["FALSE_POSITIVE"]


# ================================================================= browser (real Chromium, real server, real pipeline)
try:
    from playwright.sync_api import expect, sync_playwright
    _PW = True
except Exception:                                                                # noqa: BLE001
    _PW = False


def _seed_module():
    spec = importlib.util.spec_from_file_location("seed_incident_room", ROOT / "scripts/demo/seed_incident_room.py")
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m); return m


@pytest.fixture
def live(db, pg_url):
    import uvicorn
    from ii_platform.api.app import Settings, create_app
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(create_app(Settings(database_url=pg_url, tokens=PRINCIPALS)), host="127.0.0.1", port=port, log_level="warning"))
    th = threading.Thread(target=server.run, daemon=True); th.start()
    for _ in range(100):
        if server.started: break
        time.sleep(0.1)
    assert server.started
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True; th.join(timeout=10)


@pytest.fixture
def browser():
    if not _PW:
        if os.environ.get("II_REQUIRE_BROWSER") == "1": pytest.fail("playwright missing")
        pytest.skip("playwright not installed")
    with sync_playwright() as p:
        try:
            b = p.chromium.launch(args=["--no-sandbox"])
        except Exception as e:                                                   # noqa: BLE001
            if os.environ.get("II_REQUIRE_BROWSER") == "1": raise
            pytest.skip(f"chromium unavailable: {e}")
        yield b
        b.close()


def seed(url, ago=90, close_before_impact=False):
    sd = _seed_module()
    chain, corr, g = sd.build(ago)
    iid = None
    for e in chain:
        iid = iid or sd.call(url, TOK["service"], "POST", "/api/events", e).get("incident_id")
    from ii_intel.rca import rca_and_emit
    from ii_intel.impact import impact_and_emit
    rca, ev = rca_and_emit(g, corr, incident_id=iid)
    for e in ev: sd.call(url, TOK["service"], "POST", "/api/events", e)
    if close_before_impact:
        import urllib.request
        urllib.request.urlopen(urllib.request.Request(f"{url}/api/incidents/{iid}/status", method="PATCH", data=json.dumps({"status": "FALSE_POSITIVE"}).encode(),
                               headers={"Authorization": "Bearer " + TOK["admin"], "Content-Type": "application/json"})).read()
    imp, ev2 = impact_and_emit(g, corr, incident_id=iid, rca=rca.payload)
    for e in ev2: sd.call(url, TOK["service"], "POST", "/api/events", e)
    return iid, rca.payload, imp.payload


def open_room(browser, url, iid, role="responder", theme=None):
    ctx = browser.new_context(viewport={"width": 1300, "height": 900})
    init = f"try{{sessionStorage.setItem('ii.token','{TOK[role]}');" + (f"localStorage.setItem('ii.theme','{theme}');" if theme else "") + "}catch(e){}"
    ctx.add_init_script(init)
    pg = ctx.new_page(); pg.errors = []
    pg.on("console", lambda m: pg.errors.append(m.text) if m.type in ("error", "warning") else None)
    pg.on("pageerror", lambda e: pg.errors.append(str(e)))
    pg.goto(f"{url}/ui/#/incident/{iid}"); pg.wait_for_selector("#inc-title")
    return ctx, pg


def test_room_renders_only_backend_values_without_console_errors(live, browser):
    iid, rca, imp = seed(live)
    ctx, pg = open_room(browser, live, iid)
    import urllib.request
    api = lambda p: json.loads(urllib.request.urlopen(urllib.request.Request(live + p, headers={"Authorization": "Bearer " + TOK["viewer"]})).read())
    inc = api(f"/api/incidents/{iid}")["incident"]
    assert pg.inner_text("#inc-title") == inc["title"]
    assert pg.inner_text("#suspect") == rca["primary_suspect"] and rca["primary_suspect"] == inc["primary_suspect"]
    assert pg.inner_text("#confidence") == f"{round(inc['confidence'] * 100)}%"
    assert pg.inner_text("#affected-count") == str(len(inc["affected_services"]))
    assert pg.locator("#rationale li").count() == len(inc["priority_rationale"])
    assert pg.locator("#observed-impact li").count() == len(imp["observed_impact"]) and pg.locator("#predicted-impact li").count() == len(imp["predicted_impact"])
    assert pg.locator(".hyp").count() == len(api(f"/api/incidents/{iid}/hypotheses")["items"])
    assert pg.locator("#evidence-list li").count() == len(api(f"/api/incidents/{iid}/evidence")["items"])
    assert pg.locator("#timeline li").count() == inc["last_sequence"]
    assert pg.locator("#graph-svg .node").count() == len(set(inc["affected_services"]) | {h["entity_id"] for h in api(f"/api/incidents/{iid}/hypotheses")["items"]})
    assert pg.locator("#graph-svg .node.suspect").count() == 1 and rca["primary_suspect"] in pg.locator("#graph-svg .node.suspect").text_content()
    assert pg.locator("#missing-evidence li").count() == len(rca["missing_evidence"]) >= 1                   # uncertainty is shown
    assert "No recovery evidence" in pg.inner_text("#recovery-none")                                         # recovery is never claimed without evidence
    expect(pg.locator("#recovery-phase")).to_have_attribute("data-phase", "NOT_IN_RECOVERY"); assert "blocked" in pg.inner_text("#recovery-phase")
    assert pg.locator("#observed-impact").inner_text() and "observed" in pg.inner_text("main").lower() and "predicted" in pg.inner_text("main").lower()
    assert pg.errors == [], pg.errors                                                                        # no console errors, no CSP violations
    ctx.close()


def test_countdown_runs_down_then_shows_overdue_using_server_time(live, browser):
    iid, _, _ = seed(live, ago=90)
    ctx, pg = open_room(browser, live, iid)
    t1 = pg.inner_text("#countdown"); assert re.fullmatch(r"\d\d:\d\d", t1), t1
    time.sleep(2.2); t2 = pg.inner_text("#countdown")
    to_s = lambda s: int(s[:2]) * 60 + int(s[3:])
    assert to_s(t2) < to_s(t1)                                                                                # ticking
    ctx.close()
    # a clock skewed browser must not change the countdown: server_time is the reference
    iid2, _, _ = seed(live, ago=900)                                                                          # detected 15 min ago, target 10 min
    ctx, pg = open_room(browser, live, iid2)
    assert pg.inner_text("#countdown").startswith("OVERDUE +") and "overdue" in pg.get_attribute("#countdown", "class")
    ctx.close()


def test_theme_toggle_switches_and_persists_across_reload_and_dark_is_not_black(live, browser):
    iid, _, _ = seed(live)
    ctx, pg = open_room(browser, live, iid)
    assert pg.evaluate("document.documentElement.dataset.theme") == "light"
    pg.click("#theme-toggle")
    assert pg.evaluate("document.documentElement.dataset.theme") == "dark"
    bg = pg.evaluate("getComputedStyle(document.body).backgroundColor"); r, g, b = (int(x) for x in re.findall(r"\d+", bg)[:3])
    assert (r, g, b) != (0, 0, 0) and min(r, g, b) >= 24
    pg.reload(); pg.wait_for_selector("#inc-title")
    assert pg.evaluate("document.documentElement.dataset.theme") == "dark"                                    # persisted
    assert pg.evaluate("localStorage.getItem('ii.theme')") == "dark"
    pg.click("#theme-toggle"); pg.reload(); pg.wait_for_selector("#inc-title")
    assert pg.evaluate("document.documentElement.dataset.theme") == "light"
    ctx.close()


def test_theme_works_when_storage_is_blocked(live, browser):
    ctx = browser.new_context(); ctx.add_init_script("Object.defineProperty(window,'localStorage',{get(){throw new Error('blocked')}})")
    pg = ctx.new_page(); errs = []; pg.on("pageerror", lambda e: errs.append(str(e)))
    pg.goto(live + "/ui/"); pg.wait_for_selector("#theme-toggle"); pg.click("#theme-toggle")
    assert pg.evaluate("document.documentElement.dataset.theme") in ("dark", "light") and errs == []
    ctx.close()


def test_hostile_incident_text_is_rendered_as_text_not_markup(live, browser):
    evil = '<img src=x onerror="window.__pwn=1"><script>window.__pwn=2</script>'
    import urllib.request
    req = urllib.request.Request(live + "/api/incidents", method="POST", data=json.dumps({"title": evil, "priority": "LOW", "affected_services": []}).encode(),
                                 headers={"Authorization": "Bearer " + TOK["responder"], "Content-Type": "application/json", "Idempotency-Key": "key-xss-000001"})
    iid = json.loads(urllib.request.urlopen(req).read())["incident"]["incident_id"]
    ctx, pg = open_room(browser, live, iid)
    pg.fill("#comment-body", evil); pg.click("text=Post comment"); pg.wait_for_selector("#comments li")
    assert pg.inner_text("#inc-title") == evil and evil in pg.inner_text("#comments")
    assert pg.evaluate("window.__pwn") is None and pg.locator("main img").count() == 0
    ctx.close()


def test_responder_can_comment_task_and_transition_and_viewer_is_refused_by_the_server(live, browser):
    iid, _, _ = seed(live)
    ctx, pg = open_room(browser, live, iid, "responder")
    pg.fill("#comment-body", "checking"); pg.click("text=Post comment"); pg.wait_for_selector("#comments li")
    pg.fill("#task-title", "restart db"); pg.click("text=Add task"); pg.wait_for_selector("#tasks li")
    pg.click("button[data-to=ACKNOWLEDGED]"); expect(pg.locator(".step.now")).to_have_text("ACKNOWLEDGED")
    assert "within" in pg.inner_text("#countdown-note") or "AFTER" in pg.inner_text("#countdown-note")        # first response recorded from the timeline
    assert pg.locator(".toast.error").count() == 0
    ctx.close()
    ctx, pg = open_room(browser, live, iid, "viewer")
    pg.fill("#comment-body", "nope"); pg.click("text=Post comment"); pg.wait_for_selector(".toast.error")
    assert "FORBIDDEN" in pg.inner_text(".toast.error")                                                       # authorization is the server's, not the UI's
    ctx.close()


def test_backward_transition_asks_for_a_reason_and_sends_it(live, browser):
    iid, _, _ = seed(live)
    import urllib.request
    def patch(to, role="responder", reason=None):
        body = {"status": to}; body.update({"reason": reason} if reason else {})
        req = urllib.request.Request(f"{live}/api/incidents/{iid}/status", method="PATCH", data=json.dumps(body).encode(), headers={"Authorization": "Bearer " + TOK[role], "Content-Type": "application/json"})
        urllib.request.urlopen(req).read()
    for s in ("ACKNOWLEDGED", "TRIAGED", "INVESTIGATING", "MITIGATING"): patch(s)
    ctx, pg = open_room(browser, live, iid)
    pg.click("button[data-to=INVESTIGATING]")                                                                  # MITIGATING -> INVESTIGATING is backward
    pg.wait_for_selector("[role=dialog]")
    pg.fill("#m-reason", "mitigation did not help"); pg.click("text=Apply")
    expect(pg.locator(".step.now")).to_have_text("INVESTIGATING")
    api = json.loads(urllib.request.urlopen(urllib.request.Request(f"{live}/api/incidents/{iid}/timeline", headers={"Authorization": "Bearer " + TOK["viewer"]})).read())
    last = [e for e in api["events"] if e["event_type"] == "INCIDENT_STATUS_CHANGED"][-1]["payload"]
    assert last["to_status"] == "INVESTIGATING" and last["reason"] == "mitigation did not help"
    ctx.close()


def test_layout_is_usable_on_a_phone_without_horizontal_scroll_in_both_themes(live, browser):
    iid, _, _ = seed(live)
    for theme in ("light", "dark"):
        ctx = browser.new_context(viewport={"width": 390, "height": 800})
        ctx.add_init_script(f"try{{sessionStorage.setItem('ii.token','{TOK['viewer']}');localStorage.setItem('ii.theme','{theme}')}}catch(e){{}}")
        pg = ctx.new_page(); pg.goto(f"{live}/ui/#/incident/{iid}"); pg.wait_for_selector("#graph-svg")
        assert pg.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1"), theme
        ctx.close()


def test_countdown_uses_server_time_even_when_the_browser_clock_is_wrong(live, browser):
    iid, _, _ = seed(live, ago=90)
    shown = []
    for skew_ms in (0, 3_600_000, -3_600_000):
        ctx = browser.new_context(viewport={"width": 1300, "height": 900})
        ctx.add_init_script(f"try{{sessionStorage.setItem('ii.token','{TOK['viewer']}')}}catch(e){{}};{{const n=Date.now.bind(Date);Date.now=()=>n()+({skew_ms});}}")
        pg = ctx.new_page(); pg.goto(f"{live}/ui/#/incident/{iid}"); pg.wait_for_selector("#inc-title")
        t = pg.inner_text("#countdown"); assert re.fullmatch(r"\d\d:\d\d", t), (skew_ms, t)
        shown.append(int(t[:2]) * 60 + int(t[3:])); ctx.close()
    assert max(shown) - min(shown) <= 5, shown                                          # a wrong local clock does not change the countdown


def test_predicted_and_observed_points_are_labelled_exactly_as_the_backend_tags_them(live, browser):
    iid, _, imp = seed(live)
    ctx, pg = open_room(browser, live, iid)
    want_pred = sum("[PREDICTED]" in r for r in imp["priority_rationale"]); want_obs = sum("[OBSERVED]" in r for r in imp["priority_rationale"])
    assert want_pred >= 1 and want_obs >= 1
    assert pg.locator("#rationale .pill.predicted").count() == want_pred and pg.locator("#rationale .pill.observed").count() == want_obs
    ctx.close()


def test_closed_incident_shows_that_the_latest_impact_did_not_set_the_priority(live, browser):
    iid, _, _ = seed(live, close_before_impact=True)
    ctx, pg = open_room(browser, live, iid)
    assert "NOT what set the current priority" in pg.inner_text("main")
    assert "First response" in pg.inner_text("#countdown-note") and "closed" in pg.get_attribute("#countdown", "class")
    ctx.close()


def test_replay_card_steps_plays_pauses_and_scrubs_through_the_real_event_log(live, browser):
    iid, _, _ = seed(live, ago=30)
    ctx, pg = open_room(browser, live, iid)
    pg.click("#replay-load")
    expect(pg.locator("#replay-current")).to_have_attribute("data-index", "0")
    total = pg.locator("#replay-frames li").count(); assert total >= 3
    pg.click("#replay-next"); expect(pg.locator("#replay-current")).to_have_attribute("data-index", "1")
    pg.click("#replay-prev"); expect(pg.locator("#replay-current")).to_have_attribute("data-index", "0")
    pg.select_option("#replay-speed", "250"); pg.click("#replay-play")
    expect(pg.locator("#replay-current")).to_have_attribute("data-index", str(total - 1), timeout=15000)
    expect(pg.locator("#replay-play")).to_have_text("Play")                                          # stops at the end
    assert "State after this event" in pg.inner_text("#replay-state") and "matches live state" in pg.inner_text("#replay-host")
    pg.click("#replay-play"); expect(pg.locator("#replay-current")).to_have_attribute("data-index", "0")        # pressing Play at the end restarts from the beginning
    pg.click("#replay-play"); expect(pg.locator("#replay-play")).to_have_text("Play")                         # ... and Pause really pauses
    pg.locator("#replay-scrub").fill("1"); expect(pg.locator("#replay-current")).to_have_attribute("data-index", "1")
    pg.click("#replay-reset"); expect(pg.locator("#replay-current")).to_have_attribute("data-index", "0")
    assert pg.errors == [], pg.errors
    ctx.close()


def test_postmortem_card_and_handoff_page_render_stored_facts(live, browser):
    iid, _, _ = seed(live, ago=30)
    ctx, pg = open_room(browser, live, iid)
    pg.click("#pm-load")
    expect(pg.locator("#pm-facts")).to_be_visible()
    assert "DRAFT" in pg.inner_text("#pm-host") and "Detected" in pg.inner_text("#pm-facts") and ("root cause" in pg.inner_text("#pm-root").lower())
    assert pg.locator("#pm-recs li").count() >= 1 and "basis:" in pg.inner_text("#pm-recs")
    pg.goto(f"{live}/ui/#/handoff")
    expect(pg.locator("#handoff-summary")).to_be_visible()
    assert pg.locator(".hyp[data-incident]").count() >= 1 and iid in pg.locator(".hyp[data-incident]").first.get_attribute("data-incident")
    assert pg.errors == [], pg.errors
    ctx.close()


def test_investigator_card_shows_grounded_answers_with_evidence_refs_and_no_execute_control(live, browser):
    iid, _, _ = seed(live, ago=30)
    ctx, pg = open_room(browser, live, iid)
    expect(pg.locator("#ai-questions button")).to_have_count(7)
    pg.click('#ai-questions button[data-kind="why_probably"]')
    expect(pg.locator("#ai-answer")).to_have_attribute("data-kind", "why_probably")
    expect(pg.locator("#ai-answer")).to_have_attribute("data-grounded", "true")
    assert pg.locator("#ai-claims li").count() >= 1 and pg.locator("#ai-claims .mono").count() >= 1
    assert "RCA" in pg.inner_text("#ai-claims") and "confidence" in pg.inner_text("#ai-answer")
    pg.click('#ai-questions button[data-kind="missing_evidence"]'); expect(pg.locator("#ai-answer")).to_have_attribute("data-kind", "missing_evidence")
    pg.click('#ai-questions button[data-kind="similar_incidents"]'); expect(pg.locator("#ai-answer")).to_have_attribute("data-kind", "similar_incidents"); assert "No past incident is similar enough" in pg.inner_text("#ai-answer")
    pg.click('#ai-questions button[data-kind="safe_action"]'); expect(pg.locator("#ai-answer")).to_have_attribute("data-kind", "safe_action")
    assert pg.locator("#ai-host button").all_inner_texts() and not any("xecute" in t or "Run" in t for t in pg.locator("#ai-host button").all_inner_texts())
    assert pg.errors == [], pg.errors
    ctx.close()
