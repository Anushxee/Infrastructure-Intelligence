// Dashboard: operational summary. Every number comes from GET /api/dashboard (server-side aggregates of stored rows); nothing is counted or invented here.
import { api } from "../api.js";
import { h, clear, card, empty, pill, priorityPill, fmtTime } from "../util.js";

const tile = (id, label, value, sub, cls) => h("div", { class: "tile " + (cls || ""), id: "dash-" + id }, h("div", { class: "tile-v" }, String(value)), h("div", { class: "tile-l" }, label), sub ? h("div", { class: "muted small" }, sub) : null);

export default async function view(main) {
  const body = h("div", { id: "dash-body" });
  const stamp = h("span", { class: "muted small right", id: "dash-time" });
  main.append(h("div", { class: "row" }, h("h1", {}, "Overview"), stamp), body);
  let timer = null, alive = true;

  async function load() {
    let d, scen;
    try { [d, scen] = await Promise.all([api.dashboard(), api.scenarios()]); }
    catch (e) { clear(body); body.append(h("div", { class: "callout bad", role: "alert" }, `${e.code}: ${e.message}`, e.status === 401 ? " - set your API token in Settings." : "")); return; }
    if (!alive) return;
    clear(body);
    stamp.textContent = "Server time " + fmtTime(d.server_time);
    const i = d.incidents;
    body.append(h("div", { class: "tiles" },
      tile("active", "Active incidents", i.active, `${i.closed} closed · ${i.total} total`),
      tile("high", "HIGH", i.by_priority.HIGH, null, i.by_priority.HIGH ? "HIGH" : ""),
      tile("medium", "MEDIUM", i.by_priority.MEDIUM, null, i.by_priority.MEDIUM ? "MEDIUM" : ""),
      tile("low", "LOW", i.by_priority.LOW, null, i.by_priority.LOW ? "LOW" : ""),
      tile("overdue", "Response overdue", i.overdue_response, "past deadline, nobody mitigating", i.overdue_response ? "bad" : "ok"),
      tile("scenarios", "Scenarios evaluated", `${d.scenarios.evaluated_scenarios}/${scen.count}`, "see Evaluation")));
    body.append(h("p", { class: "muted small", id: "dash-note" }, i.note));

    const statuses = Object.entries(i.by_status);
    const max = Math.max(1, ...statuses.map(([, n]) => n));
    const bars = statuses.length ? h("ul", { class: "bars", id: "dash-status" }, statuses.map(([s, n]) => h("li", { "data-status": s },
      h("span", { class: "bar-l" }, s), h("meter", { min: 0, max, value: n, "aria-label": `${s}: ${n}` }), h("strong", {}, String(n))))) : empty("No active incidents.");
    const heat = d.service_heat.length ? h("ul", { class: "bars", id: "dash-heat" }, d.service_heat.map((x) => h("li", { "data-service": x.service_id },
      h("a", { class: "bar-l mono", href: "#/topology" }, x.service_id), h("meter", { min: 0, max: Math.max(1, i.active), value: x.active_incidents, "aria-label": `${x.service_id}: ${x.active_incidents} active incident(s)` }),
      h("strong", {}, String(x.active_incidents)), x.suspect_incidents ? pill(`suspect in ${x.suspect_incidents}`, "bad") : null))) : empty("No service is affected by an active incident.");
    body.append(h("div", { class: "grid cols-2" }, card("Active incidents by status", null, bars), card("Services touched by active incidents", d.service_heat.length, heat)));

    body.append(card("Most recent incidents", d.recent.length, d.recent.length ? h("div", { class: "table-wrap" }, h("table", { id: "dash-recent" },
      h("thead", {}, h("tr", {}, ["Priority", "Title", "Status", "Deadline", "Detected"].map((c) => h("th", { scope: "col" }, c)))),
      h("tbody", {}, d.recent.map((r) => h("tr", { "data-incident": r.incident_id }, h("td", {}, priorityPill(r.priority)), h("td", {}, h("a", { href: "#/incident/" + r.incident_id }, r.title)),
        h("td", {}, pill(r.status, "info")), h("td", { class: "small" }, fmtTime(r.response_deadline)), h("td", { class: "small" }, fmtTime(r.detected_at))))))) :
      empty("No incidents yet. Start a scenario from Scenarios to produce one through the real detection pipeline.")));
    const runs = Object.entries(d.scenarios.runs_by_status);
    body.append(card("Scenario runs", null, runs.length ? h("div", { class: "row", id: "dash-runs" }, runs.map(([s, n]) => pill(`${s} ${n}`, s === "FAILED" ? "bad" : "info")), h("a", { href: "#/runs" }, "All runs")) : h("div", { class: "muted small" }, "No scenario has been run yet.")));
  }
  await load();
  timer = setInterval(load, 10000);
  return () => { alive = false; clearInterval(timer); };
}
