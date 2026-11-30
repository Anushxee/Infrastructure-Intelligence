// Scenarios: the catalog from GET /api/scenarios; details from GET /api/scenarios/{id}; starting a run sends ONLY {parameters, reason} (bounded numbers) - never a command.
import { api } from "../api.js";
import { h, clear, card, empty, pill, priorityPill } from "../util.js";
import { toast } from "../ui.js";

const MODE_CLS = { simulated: "simulated" };

export default async function view(main) {
  let list, me;
  try { [list, me] = await Promise.all([api.scenarios(), api.me()]); }
  catch (e) { main.append(h("h1", {}, "Scenarios"), h("div", { class: "callout bad", role: "alert" }, `${e.code}: ${e.message}`)); return; }
  const canRun = me.permissions.includes("scenario:run");
  const cats = [...new Set(list.items.map((s) => s.category))].sort();
  const st = { cat: "", q: "", open: null };
  const tbody = h("tbody", { id: "sc-rows" });
  const detail = h("div", { id: "sc-detail" });
  const count = h("span", { class: "muted small", id: "sc-count", role: "status" });

  const catSel = h("select", { id: "sc-cat", "aria-label": "Category", onchange: (e) => { st.cat = e.target.value; draw(); } }, h("option", { value: "" }, "All categories"), cats.map((c) => h("option", { value: c }, c)));
  const search = h("input", { id: "sc-q", type: "search", placeholder: "Search id, name or challenge", "aria-label": "Search scenarios", oninput: (e) => { st.q = e.target.value.toLowerCase(); draw(); } });
  main.append(h("div", { class: "row" }, h("h1", {}, "Scenarios"), h("a", { class: "right", href: "#/runs" }, "Scenario runs")),
    h("div", { class: "callout info", id: "sc-note" }, `${list.count} scenarios. Every run is simulated: the scenario's signal model feeds the real detector, correlator, RCA and impact engines; nothing is physically injected. ` + (canRun ? "You can start runs." : "Starting a run needs the admin role.")),
    h("div", { class: "row" }, catSel, search, count),
    h("div", { class: "card" }, h("div", { class: "table-wrap" }, h("table", { id: "sc-table" },
      h("thead", {}, h("tr", {}, ["ID", "Scenario", "Category", "Risk", "Expected priority", "Class", ""].map((c) => h("th", { scope: "col" }, c)))), tbody))), detail);

  function draw() {
    clear(tbody);
    const rows = list.items.filter((s) => (!st.cat || s.category === st.cat) && (!st.q || `${s.scenario_id} ${s.name} ${s.challenge}`.toLowerCase().includes(st.q)));
    count.textContent = `${rows.length} shown`;
    for (const s of rows) tbody.append(h("tr", { "data-scenario": s.scenario_id, class: "clickable" },
      h("td", { class: "mono" }, s.scenario_id), h("td", {}, s.name), h("td", {}, s.category), h("td", {}, pill(s.risk_level, s.risk_level === "high" ? "bad" : "info")),
      h("td", {}, priorityPill(s.expected_priority)), h("td", {}, pill(s.classification, MODE_CLS[s.execution_mode] || "")),
      h("td", {}, h("button", { class: "btn small", type: "button", "aria-label": "Details for " + s.scenario_id, onclick: () => open(s.scenario_id) }, "Details"))));
    if (!rows.length) tbody.append(h("tr", {}, h("td", { colspan: 7 }, "No scenario matches.")));
  }

  async function open(sid) {
    clear(detail);
    let r;
    try { r = await api.scenario(sid); } catch (e) { detail.append(h("div", { class: "callout bad", role: "alert" }, `${e.code}: ${e.message}`)); return; }
    const d = r.scenario, s = r.summary;
    const inputs = {};
    const reason = h("input", { id: "sc-reason", type: "text", maxlength: 500, placeholder: "Why are you running this?", "aria-label": "Reason" });
    const fields = Object.entries(s.parameter_bounds).map(([k, b]) => {
      const el = h("input", { id: "sc-p-" + k, type: "number", min: b.min, max: b.max, step: Number.isInteger(b.min) && Number.isInteger(b.max) ? 1 : "any", value: s.parameters[k] }); inputs[k] = el;
      return h("div", {}, h("label", { for: "sc-p-" + k }, k), el, h("div", { class: "muted small" }, `${b.min} – ${b.max}`));
    });
    const start = h("button", { class: "btn primary", id: "sc-start", type: "button", disabled: !canRun || null, onclick: async () => {
      start.disabled = true;
      try {
        const params = Object.fromEntries(Object.entries(inputs).map(([k, el]) => [k, Number(el.value)]));
        const run = await api.startRun(sid, { parameters: params, reason: reason.value.trim() || "started from the Scenarios view" });
        location.hash = "#/run/" + run.run.run_id;
      } catch (e) { toast(`${e.code}: ${e.message}`, "error"); start.disabled = !canRun; }
    } }, "Start run");
    detail.append(h("section", { class: "card", id: "sc-card", "data-scenario": sid },
      h("h2", {}, `${sid} · ${d.name}`, h("span", { class: "right" }, pill(s.execution_mode, "simulated"))),
      h("p", {}, d.description), h("p", { class: "small" }, h("strong", {}, "Why it is hard: "), d.challenge),
      h("div", { class: "grid cols-2" },
        h("div", {}, h("h3", {}, "Expected signal chain"), h("ol", { class: "list mono small", id: "sc-chain" }, d.expected_signal_chain.map((x) => h("li", {}, x)))),
        h("div", {}, h("h3", {}, "Expected impact"), h("ul", { class: "reasons", id: "sc-impact" }, d.expected_impact.map((x) => h("li", {}, x))),
          h("h3", {}, "Developer focus"), h("p", { class: "small", id: "sc-focus" }, d.developer_focus),
          h("h3", {}, "Recovery procedure"), h("ul", { class: "reasons" }, d.recovery.map((x) => h("li", {}, x))))),
      h("details", {}, h("summary", {}, "Judging data - used only to score a run afterwards, never as a signal"),
        h("pre", { class: "mono small", id: "sc-truth" }, JSON.stringify({ ground_truth: d.ground_truth, evaluation_rules: d.evaluation_rules }, null, 2))),
      h("h3", {}, "Run it"), h("div", { class: "row", id: "sc-form" }, fields, h("div", {}, h("label", { for: "sc-reason" }, "Reason"), reason), start),
      canRun ? null : h("div", { class: "muted small", id: "sc-denied" }, "Your role cannot start runs (admin only). The server enforces this regardless of what this page shows.")));
    detail.scrollIntoView({ block: "nearest" });
  }
  draw();
}
