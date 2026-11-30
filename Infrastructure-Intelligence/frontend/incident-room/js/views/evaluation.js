// Evaluation: measured results of the scenario runs. Everything comes from GET /api/evaluations(/summary) (stored evaluation rows); nothing is computed or assumed here
// beyond formatting. Unmeasured metrics are shown as "not measured" with the server's reason, never as a number.
import { api } from "../api.js";
import { h, card, empty, pill, priorityPill } from "../util.js";

const pct = (r) => (r && r.rate !== null && r.rate !== undefined ? (r.rate * 100).toFixed(1) + "%" : "n/a");
const frac = (r) => (r ? `${r.numerator}/${r.denominator}` : "");
const num = (v, u = "") => (v === null || v === undefined ? "n/a" : v + u);
const tile = (id, label, value, sub, cls) => h("div", { class: "tile " + (cls || ""), id: "ev-" + id }, h("div", { class: "tile-v" }, value), h("div", { class: "tile-l" }, label), sub ? h("div", { class: "muted small" }, sub) : null);
const VCLS = { PASS: "ok", PARTIAL: "", FAIL: "bad" };

export default async function view(main) {
  const body = h("div", { id: "eval-body" });
  main.append(h("h1", {}, "Evaluation"), body);
  let s, items;
  try { s = (await api.evalSummary()).summary; items = (await api.evalList()).items; }
  catch (e) { body.append(h("div", { class: "callout bad", role: "alert" }, `${e.code || "ERROR"}: ${e.message}`)); return; }
  const v = s.verdicts, sc = s.scope;
  body.append(h("div", { class: "callout info", id: "eval-scope" }, `${sc.evaluated} of ${sc.catalog_scenarios} scenarios evaluated. ${sc.execution_mode.physical} physically injected, ${sc.execution_mode.simulated} simulated (telemetry-driven through the real detection pipeline). ${sc.note}`));
  body.append(h("div", { class: "tiles" },
    tile("pass", "Passed", v.PASS, null, "ok"), tile("partial", "Partial", v.PARTIAL), tile("fail", "Failed", v.FAIL, null, v.FAIL ? "bad" : ""), tile("notexec", "Not executed", v.NOT_EXECUTED, v.NOT_EXECUTED ? sc.not_executed.join(", ") : null),
    tile("detect", "Mean detection latency", num(s.detection_latency_s.mean, " s"), `median ${num(s.detection_latency_s.median)} · p95 ${num(s.detection_latency_s.p95)} (simulated time)`),
    tile("rca", "RCA accuracy", pct(s.rca.accuracy), `${frac(s.rca.accuracy)} · wrong ${frac(s.rca.wrong)} · abstained ${frac(s.rca.abstained)}`),
    tile("rca-prec", "RCA precision when asserting", pct(s.rca.precision_when_asserting), frac(s.rca.precision_when_asserting)),
    tile("priority", "Priority accuracy", pct(s.priority.accuracy), `${frac(s.priority.accuracy)} · ${s.priority.off_by_one_level} off by one level`),
    tile("recovery", "Recovery verified as expected", pct(s.recovery_verification.as_expected), `${frac(s.recovery_verification.as_expected)} (raw verified ${frac(s.recovery_verification.verified)})`),
    tile("fp", "Runs with false positives", pct(s.false_positives.runs_with_pre_fault_anomalies), frac(s.false_positives.runs_with_pre_fault_anomalies)),
    tile("compress", "Alert compression (mean)", num(s.alert_compression.mean, "x"), `${s.alert_compression.total_raw} raw -> ${s.alert_compression.total_grouped} grouped`),
    tile("stream", "Durable stream reliability", pct(s.realtime.durable_stream.catchup_consistent), "gapless · no duplicates · catch-up consistent")));
  body.append(h("div", { class: "callout", id: "eval-realtime-note" }, s.realtime.note));
  body.append(card("RCA and priority versions under test", null, h("div", { class: "small muted" }, Object.entries(s.versions).map(([k, x]) => `${k}: ${x}`).join(" · "))));
  const conf = s.priority.confusion_expected_by_actual, L = ["HIGH", "MEDIUM", "LOW"];
  body.append(card("Priority: expected (rows) vs assigned (columns)", null, h("table", { id: "eval-confusion" }, h("thead", {}, h("tr", {}, h("th", {}, "expected \\ assigned"), L.map((x) => h("th", {}, x)))),
    h("tbody", {}, L.map((e) => h("tr", {}, h("th", {}, priorityPill(e)), L.map((a) => h("td", { class: e === a ? "diag" : "" }, String(conf[e][a])))))))));
  const sel = h("select", { id: "eval-filter", "aria-label": "Filter by verdict" }, ["ALL", "PASS", "PARTIAL", "FAIL"].map((x) => h("option", { value: x }, x)));
  const tbody = h("tbody", { id: "eval-rows" });
  const draw = () => {
    tbody.replaceChildren();
    for (const r of items.filter((i) => sel.value === "ALL" || i.verdict === sel.value))
      tbody.append(h("tr", { "data-scenario": r.scenario_id },
        h("td", {}, h("strong", {}, r.scenario_id)), h("td", {}, r.name), h("td", {}, pill(r.verdict, VCLS[r.verdict] || "")), h("td", {}, `${r.rca_outcome} (${r.rca_state})`),
        h("td", {}, r.priority ? priorityPill(r.priority) : "-", r.priority_match ? "" : h("span", { class: "muted small" }, ` exp ${r.expected_priority}`)), h("td", {}, r.verification_state || "-"),
        h("td", {}, num(r.detection_latency_s)), h("td", {}, r.alert_compression ? "x" + r.alert_compression : "-"), h("td", { class: "small" }, r.failed_checks.length ? r.failed_checks.join(", ") : ""),
        h("td", {}, pill(r.execution_mode, "simulated"))));
    if (!tbody.children.length) tbody.append(h("tr", {}, h("td", { colspan: 10 }, "No scenarios match this filter.")));
  };
  sel.addEventListener("change", draw); draw();
  body.append(card("Per-scenario results", items.length, h("div", { class: "row small" }, h("label", { for: "eval-filter" }, "Verdict "), sel),
    h("div", { class: "table-wrap" }, h("table", { id: "eval-table" }, h("thead", {}, h("tr", {}, ["ID", "Scenario", "Verdict", "RCA", "Priority", "Recovery", "Detect (s)", "Compression", "Failed checks", "Mode"].map((x) => h("th", {}, x)))), tbody))));
  if (!items.length) body.append(empty("No scenario has been run and evaluated yet. Start one from the scenario catalog (POST /api/scenarios/{id}/runs)."));
}
