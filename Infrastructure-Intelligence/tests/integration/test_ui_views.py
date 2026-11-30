"""Stage 23 - UI quality: Dashboard, Topology, Scenarios, Scenario run, Replay, Postmortem, plus responsive layout, themes and accessibility basics.
Real Chromium against a real uvicorn server on a throw-away database; incidents come from the REAL pipeline and runs from the REAL scenario engine. Every number the pages show is compared with the API."""
import json, re, time, urllib.request

import pytest
from api_helpers import K, TOK
from test_ui import browser, live, seed  # noqa: F401
from playwright.sync_api import expect

NAV = ["Overview", "Incidents", "Topology", "Scenarios", "Evaluation", "Handoff", "Settings"]


def api(url, path, role="viewer", method="GET", body=None, key=None):
    h = {"Authorization": "Bearer " + TOK[role], "Content-Type": "application/json"}
    if key: h["Idempotency-Key"] = key
    with urllib.request.urlopen(urllib.request.Request(url + path, method=method, headers=h, data=json.dumps(body).encode() if body is not None else None), timeout=30) as r:
        return json.loads(r.read())


def page(browser, url, hashpath, role="viewer", theme="light", size=(1300, 900)):
    ctx = browser.new_context(viewport={"width": size[0], "height": size[1]})
    ctx.add_init_script(f"try{{sessionStorage.setItem('ii.token','{TOK[role]}');localStorage.setItem('ii.theme','{theme}');}}catch(e){{}}")
    pg = ctx.new_page(); pg.errors = []
    pg.on("console", lambda m: pg.errors.append(m.text) if m.type in ("error", "warning") else None)
    pg.on("pageerror", lambda e: pg.errors.append(str(e)))
    pg.goto(f"{url}/ui/#/{hashpath}")
    return ctx, pg


def run_scenario(url, sid, recover=True):
    rid = api(url, f"/api/scenarios/{sid}/runs", "admin", "POST", {"parameters": {}, "reason": "ui view test"}, key="ui-view-" + sid + "-" + K())["run"]["run_id"]
    for _ in range(300):
        st = api(url, f"/api/scenario-runs/{rid}")["run"]["status"]
        if st in ("ACTIVE", "FAILED", "EXPIRED"): break
        time.sleep(0.2)
    if recover and st == "ACTIVE": api(url, f"/api/scenario-runs/{rid}/recover", "admin", "POST", key="ui-view-rec-" + K())
    return rid


def first_scenario(url): return api(url, "/api/scenarios")["items"][0]["scenario_id"]


# ---------------------------------------------------------------- static
def test_navigation_and_routes_cover_every_required_view():
    from api_helpers import ROOT
    app = (ROOT / "frontend/incident-room/js/app.js").read_text()
    for label in NAV: assert f'label: "{label}"' in app, label
    for route in ("incident:", "run:", "runs:", "replay:", "postmortem:"): assert route in app, route


# ---------------------------------------------------------------- dashboard
def test_dashboard_shows_exactly_the_servers_aggregates(live, browser):
    seed(live); seed(live, ago=900)
    d = api(live, "/api/dashboard")
    ctx, pg = page(browser, live, "dashboard")
    expect(pg.locator("#dash-active")).to_be_visible()
    t = lambda k: pg.locator(f"#dash-{k} .tile-v").inner_text()
    i = d["incidents"]
    assert t("active") == str(i["active"]) and t("high") == str(i["by_priority"]["HIGH"]) and t("medium") == str(i["by_priority"]["MEDIUM"]) and t("low") == str(i["by_priority"]["LOW"]) and t("overdue") == str(i["overdue_response"])
    assert i["active"] >= 2
    assert pg.locator("#dash-status li").count() == len(i["by_status"]) and pg.locator("#dash-heat li").count() == len(d["service_heat"]) >= 1
    assert pg.locator("#dash-recent tbody tr").count() == len(d["recent"])
    assert pg.locator("#dash-recent tbody tr").first.get_attribute("data-incident") == d["recent"][0]["incident_id"]
    pg.locator("#dash-recent a").first.click(); expect(pg.locator("#inc-title")).to_be_visible()                         # drills into the incident room
    assert pg.errors == [], pg.errors
    ctx.close()


def test_dashboard_with_no_incidents_says_so_and_invents_nothing(live, browser):
    ctx, pg = page(browser, live, "dashboard")
    expect(pg.locator("#dash-active")).to_be_visible()
    assert pg.locator("#dash-active .tile-v").inner_text() == "0" and "No incidents yet" in pg.inner_text("main") and pg.locator("#dash-recent").count() == 0
    assert pg.errors == [], pg.errors
    ctx.close()


def test_dashboard_overdue_count_follows_the_server_clock_and_deadlines(live, browser):
    seed(live, ago=900)                                                                                                    # detected 15 min ago, response target 10 min, nobody responded
    d = api(live, "/api/dashboard")
    assert d["incidents"]["overdue_response"] == 1
    ctx, pg = page(browser, live, "dashboard")
    expect(pg.locator("#dash-overdue")).to_have_class(re.compile("bad")); assert pg.locator("#dash-overdue .tile-v").inner_text() == "1"
    ctx.close()


# ---------------------------------------------------------------- topology
def test_topology_graph_is_built_from_the_api_and_marks_affected_services(live, browser):
    iid, rca, imp = seed(live)
    topo, dash = api(live, "/api/topology"), api(live, "/api/dashboard")
    ctx, pg = page(browser, live, "topology")
    expect(pg.locator("#graph-svg")).to_be_visible()
    assert pg.locator("#graph-svg .node").count() == len(topo["services"]) and pg.locator("#graph-svg .edge").count() == len(topo["edges"])
    affected = {x["service_id"] for x in dash["service_heat"]}
    marked = set()
    for n in pg.locator("#graph-svg .node.symptom, #graph-svg .node.suspect").all(): marked.add(n.locator("text").first.text_content())
    assert marked == affected and pg.locator("#graph-svg .node.suspect").count() == 1 and rca["primary_suspect"] in pg.locator("#graph-svg .node.suspect").text_content()
    assert pg.locator("#graph-svg .node.simulated").count() == sum(1 for s in topo["services"] if s["simulated"])
    assert pg.locator("#topo-services tbody tr").count() == len(topo["services"]) and pg.locator("#topo-capabilities li").count() == len(topo["capabilities"])
    assert "catalog" in pg.inner_text("#topo-note").lower() or "design-time" in pg.inner_text("#topo-note").lower()          # honest about what this graph is
    assert pg.errors == [], pg.errors
    ctx.close()


def test_topology_without_incidents_marks_nothing(live, browser):
    ctx, pg = page(browser, live, "topology"); expect(pg.locator("#graph-svg")).to_be_visible()
    assert pg.locator("#graph-svg .node.symptom, #graph-svg .node.suspect").count() == 0
    ctx.close()


# ---------------------------------------------------------------- scenarios and runs
def test_scenario_catalog_filters_and_details_come_from_the_api(live, browser):
    cat = api(live, "/api/scenarios")
    ctx, pg = page(browser, live, "scenarios")
    expect(pg.locator("#sc-rows tr").first).to_be_visible()
    assert pg.locator("#sc-rows tr").count() == cat["count"] == 50
    c = cat["items"][0]["category"]; n = sum(1 for s in cat["items"] if s["category"] == c)
    pg.select_option("#sc-cat", c); assert pg.locator("#sc-rows tr").count() == n and pg.inner_text("#sc-count") == f"{n} shown"
    pg.select_option("#sc-cat", ""); pg.fill("#sc-q", "zzz-no-such-scenario"); assert "No scenario matches" in pg.inner_text("#sc-rows"); pg.fill("#sc-q", "")
    sid = cat["items"][0]["scenario_id"]
    pg.locator(f'#sc-rows tr[data-scenario="{sid}"] button').click(); expect(pg.locator("#sc-card")).to_be_visible()
    full = api(live, f"/api/scenarios/{sid}")["scenario"]
    assert pg.locator("#sc-chain li").count() == len(full["expected_signal_chain"]) and pg.inner_text("#sc-focus") == full["developer_focus"]
    assert "never as a signal" in pg.inner_text("#sc-card")                                                                 # ground truth is labelled as judging data
    expect(pg.locator("#sc-start")).to_be_disabled(); assert "admin" in pg.inner_text("#sc-denied").lower()                 # viewer cannot start (the server also refuses)
    assert pg.errors == [], pg.errors
    ctx.close()


def test_admin_starts_a_run_from_the_ui_watches_it_and_recovers_it(live, browser):
    sid = first_scenario(live)
    ctx, pg = page(browser, live, "scenarios", role="admin")
    expect(pg.locator("#sc-rows tr").first).to_be_visible()
    pg.locator(f'#sc-rows tr[data-scenario="{sid}"] button').click(); expect(pg.locator("#sc-start")).to_be_enabled()
    pg.fill("#sc-reason", "ui test run"); pg.locator("#sc-start").click()
    expect(pg.locator("#run-scenario")).to_have_text(sid, timeout=15000)
    rid = pg.url.split("/run/")[1]
    expect(pg.locator('#run-steps [data-step="ACTIVE"]')).to_have_class(re.compile("now"), timeout=30000)
    expect(pg.locator("#run-incident")).to_be_visible(timeout=15000)
    pg.locator("#run-recover").click()
    expect(pg.locator('#run-steps [data-step="COMPLETED"]')).to_have_class(re.compile("now"), timeout=30000)
    expect(pg.locator("#run-verdict")).to_be_visible(timeout=15000)
    srv = api(live, f"/api/scenario-runs/{rid}")["run"]
    assert srv["status"] == "COMPLETED" and pg.inner_text("#run-verdict") == srv["result"]["evaluation"]["verdict"]
    assert pg.inner_text("#run-flags") == f"{srv['injected']} / {srv['recovered']} / {srv['verified']}".lower()
    assert pg.locator("#run-checks li").count() == len((srv["result"]["evaluation"].get("metrics") or {}).get("checks") or [])
    pg.locator("#run-incident").click(); expect(pg.locator("#inc-title")).to_be_visible()
    assert pg.errors == [], pg.errors
    ctx.close()


def test_run_list_and_unknown_run(live, browser):
    sid = first_scenario(live); rid = run_scenario(live, sid)
    ctx, pg = page(browser, live, "runs")
    expect(pg.locator("#runs-list tbody tr").first).to_be_visible()
    assert pg.locator(f'#runs-list tr[data-run="{rid}"]').count() == 1
    pg.goto(f"{live}/ui/#/run/{'0' * 8}-0000-0000-0000-{'0' * 12}"); expect(pg.locator("[role=alert]")).to_be_visible()
    ctx.close()


def test_a_viewer_sees_run_details_but_cannot_recover(live, browser):
    rid = run_scenario(live, first_scenario(live), recover=False)
    ctx, pg = page(browser, live, f"run/{rid}", role="viewer")
    expect(pg.locator("#run-recover")).to_be_disabled(timeout=15000)
    ctx.close()


# ---------------------------------------------------------------- replay and postmortem pages
def test_replay_page_loads_the_durable_replay_automatically(live, browser):
    iid, _, _ = seed(live)
    rep = api(live, f"/api/incidents/{iid}/replay")
    ctx, pg = page(browser, live, f"replay/{iid}")
    expect(pg.locator("#replay-current")).to_be_visible(timeout=15000)
    assert pg.locator("#replay-frames li").count() == len(rep["frames"]) and "matches live state" in pg.inner_text("#replay-host")
    pg.locator("#replay-next").click(); assert pg.get_attribute("#replay-current", "data-index") == "1"
    assert pg.inner_text("#replay-title") == api(live, f"/api/incidents/{iid}")["incident"]["title"]
    pg.locator("#back-room").click(); expect(pg.locator("#inc-title")).to_be_visible()
    assert pg.errors == [], pg.errors
    ctx.close()


def test_postmortem_page_shows_the_servers_postmortem(live, browser):
    iid, _, _ = seed(live)
    pm = api(live, f"/api/incidents/{iid}/postmortem")
    ctx, pg = page(browser, live, f"postmortem/{iid}")
    expect(pg.locator("#pm-facts")).to_be_visible(timeout=15000)
    assert pm["state"] in pg.inner_text("#pm-host") and pg.locator("#pm-recs li").count() == len(pm["recommendations"])
    assert pg.locator("#pm-root").inner_text().startswith(pm["root_cause"]["statement"])
    ctx.close()


def test_replay_and_postmortem_without_an_id_point_to_the_incident_list_and_unknown_ids_are_errors(live, browser):
    for r in ("replay", "postmortem"):
        ctx, pg = page(browser, live, r); expect(pg.locator("main a[href='#/incidents']")).to_be_visible(); ctx.close()
        ctx, pg = page(browser, live, f"{r}/{'0' * 8}-0000-0000-0000-{'0' * 12}"); expect(pg.locator("[role=alert]")).to_be_visible(); ctx.close()


# ---------------------------------------------------------------- responsive, themes, accessibility
ROUTES_TO_CHECK = ["dashboard", "incidents", "topology", "scenarios", "runs", "evaluation", "handoff", "settings", "replay", "postmortem"]


@pytest.mark.parametrize("size", [(375, 800), (768, 900), (1300, 900)], ids=["phone", "tablet", "desktop"])
def test_no_page_scrolls_sideways_at_phone_tablet_or_desktop_width(live, browser, size):
    iid, _, _ = seed(live); run_scenario(live, first_scenario(live))
    for r in ROUTES_TO_CHECK + [f"incident/{iid}", f"replay/{iid}", f"postmortem/{iid}"]:
        ctx, pg = page(browser, live, r, role="admin", size=size)
        pg.wait_for_selector("main > *"); pg.wait_for_timeout(300)
        over = pg.evaluate("document.documentElement.scrollWidth - document.documentElement.clientWidth")
        assert over <= 1, f"{r} overflows by {over}px at {size}"
        assert pg.errors == [], (r, pg.errors)
        ctx.close()


def test_phone_navigation_reaches_every_view(live, browser):
    ctx, pg = page(browser, live, "dashboard", size=(375, 800))
    pg.wait_for_selector("#nav a")
    assert [a.inner_text() for a in pg.locator("#nav a").all()] == NAV
    pg.evaluate("document.querySelector('#nav a:last-child').scrollIntoView()")
    pg.locator("#nav a", has_text="Scenarios").click(); expect(pg.locator("#sc-table")).to_be_visible()
    ctx.close()


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_every_view_renders_in_both_themes_without_errors_and_dark_is_not_black(live, browser, theme):
    iid, _, _ = seed(live); rid = run_scenario(live, first_scenario(live))
    for r in ROUTES_TO_CHECK + [f"incident/{iid}", f"replay/{iid}", f"postmortem/{iid}", f"run/{rid}"]:
        ctx, pg = page(browser, live, r, theme=theme)
        pg.wait_for_selector("main > *"); pg.wait_for_timeout(200)
        assert pg.get_attribute("html", "data-theme") == theme
        bg = pg.evaluate("getComputedStyle(document.body).backgroundColor")
        if theme == "dark": assert bg != "rgb(0, 0, 0)" and int(re.findall(r"\d+", bg)[0]) > 15, bg
        assert pg.errors == [], (r, pg.errors)
        ctx.close()


def test_pages_have_one_h1_labelled_controls_and_text_that_meets_contrast_in_both_themes(live, browser):
    iid, _, _ = seed(live)
    js = """() => {
      const out = [];
      const lum = (c) => { const [r,g,b] = c.map(v => { v/=255; return v <= .03928 ? v/12.92 : Math.pow((v+.055)/1.055, 2.4); }); return .2126*r + .7152*g + .0722*b; };
      const parse = (s) => (s.match(/[\\d.]+/g) || []).map(Number);
      const bgOf = (el) => { while (el) { const c = parse(getComputedStyle(el).backgroundColor); if (c.length >= 3 && (c.length < 4 || c[3] > .9)) return c.slice(0, 3); el = el.parentElement; } return parse(getComputedStyle(document.body).backgroundColor).slice(0, 3); };
      const h1s = document.querySelectorAll('main h1').length; if (h1s !== 1) out.push('h1 count ' + h1s);
      for (const el of document.querySelectorAll('button, a')) if (!(el.textContent.trim() || el.getAttribute('aria-label'))) out.push('unnamed ' + el.tagName);
      for (const el of document.querySelectorAll('input, select')) { const id = el.id; if (!(el.getAttribute('aria-label') || (id && document.querySelector('label[for="' + id + '"]')))) out.push('unlabelled ' + (id || el.tagName)); }
      for (const el of document.querySelectorAll('main p, main td, main li, main h1, main h2, main h3, main label, main .tile-l, main .tile-v, main .pill, main a')) {
        if (!el.textContent.trim() || el.children.length > 2) continue;
        const cs = getComputedStyle(el), fg = parse(cs.color).slice(0, 3), bg = bgOf(el);
        const a = lum(fg), b = lum(bg), ratio = (Math.max(a, b) + .05) / (Math.min(a, b) + .05);
        if (ratio < 4.5) out.push('contrast ' + ratio.toFixed(2) + ' ' + el.tagName + '.' + el.className + ' "' + el.textContent.trim().slice(0, 24) + '"');
      }
      return out.slice(0, 12);
    }"""
    for theme in ("light", "dark"):
        for r in ("dashboard", "incidents", "topology", "scenarios", "evaluation", f"incident/{iid}"):
            ctx, pg = page(browser, live, r, theme=theme); pg.wait_for_selector("main > *"); pg.wait_for_timeout(250)
            problems = pg.evaluate(js)
            assert problems == [], (theme, r, problems)
            ctx.close()


def test_dashboard_and_topology_api_match_the_database(live, db):
    seed(live); seed(live, ago=900)
    d, t = api(live, "/api/dashboard"), api(live, "/api/topology")
    n = db.execute("SELECT count(*) AS n FROM incidents").fetchone()["n"]
    assert d["incidents"]["total"] == n and sum(d["incidents"]["by_priority"].values()) == d["incidents"]["active"] and d["incidents"]["total"] == d["incidents"]["active"] + d["incidents"]["closed"]
    ids = {s["id"] for s in t["services"]}
    assert all(e["source"] in ids and e["target"] in ids for e in t["edges"]) and all(x["service_id"] in ids for x in d["service_heat"])
