// Scenario run (GET /api/scenario-runs/{id}) and the run list (GET /api/scenario-runs). Status, evaluation and verification are shown exactly as the server recorded them.
import { api } from "../api.js";
import { h, clear, card, empty, pill, fmtTime, fmtSeconds, pretty } from "../util.js";
import { toast } from "../ui.js";

const STEPS = ["PENDING", "INJECTING", "ACTIVE", "RECOVERING", "COMPLETED"];
const END = ["COMPLETED", "FAILED", "EXPIRED"];

export async function runList(main) {
  main.append(h("div", { class: "row" }, h("h1", {}, "Scenario runs"), h("a", { class: "right", href: "#/scenarios" }, "Scenario catalog")));
  const host = h("div", { class: "card", id: "runs-list" }); main.append(host);
  try {
    const r = await api.runs({ limit: 100 });
    if (!r.items.length) { host.append(empty("No scenario run yet. Start one from the catalog.")); return; }
    host.append(h("div", { class: "table-wrap" }, h("table", {}, h("thead", {}, h("tr", {}, ["Run", "Scenario", "Status", "Requested by", "Started", "Verified", "Incident"].map((c) => h("th", { scope: "col" }, c)))),
      h("tbody", {}, r.items.map((x) => h("tr", { "data-run": x.run_id }, h("td", {}, h("a", { href: "#/run/" + x.run_id, class: "mono" }, x.run_id.slice(0, 8))), h("td", { class: "mono" }, x.scenario_id),
        h("td", {}, pill(x.status, x.status === "FAILED" || x.status === "EXPIRED" ? "bad" : "info")), h("td", {}, x.requested_by), h("td", { class: "small" }, fmtTime(x.started_at)),
        h("td", {}, x.verified ? pill("verified", "ok") : pill(x.recovered ? "not verified" : "-", x.recovered ? "bad" : "")),
        h("td", {}, x.incident_id ? h("a", { href: "#/incident/" + x.incident_id }, "open") : "-")))))));
  } catch (e) { host.append(h("div", { class: "callout bad", role: "alert" }, `${e.code}: ${e.message}`)); }
}

export default async function view(main, runId) {
  if (!runId) return runList(main);
  const body = h("div", { id: "run-body" });
  main.append(h("div", { class: "row" }, h("h1", {}, "Scenario run"), h("a", { class: "right", href: "#/runs" }, "All runs")), body);
  let alive = true, timer = null, skew = 0, me = null;
  try { me = await api.me(); } catch (e) { /* the run request below reports auth problems */ }
  const canRecover = !!me && me.permissions.includes("scenario:recover");

  async function load() {
    let env;
    try { env = await api.run(runId); } catch (e) { clear(body); body.append(h("div", { class: "callout bad", role: "alert" }, `${e.code}: ${e.message}`)); stop(); return; }
    if (!alive) return;
    skew = new Date(env.server_time).getTime() - Date.now();
    paint(env.run);
    if (END.includes(env.run.status) || env.run.status === "ACTIVE") { if (env.run.status !== "ACTIVE") stop(); }
  }
  function stop() { clearInterval(timer); timer = null; }

  function paint(r) {
    clear(body);
    const idx = STEPS.indexOf(r.status);
    body.append(h("div", { class: "row" }, h("h2", { class: "mono", id: "run-scenario" }, r.scenario_id), pill(r.status, r.status === "FAILED" || r.status === "EXPIRED" ? "bad" : "info"), pill(r.execution_mode, "simulated"),
      h("span", { class: "muted small mono" }, r.run_id)));
    body.append(h("div", { class: "stepper", id: "run-steps", role: "list" }, STEPS.map((s, i) => h("span", { class: "step " + (idx === i ? "now" : (idx > i || r.status === "COMPLETED") ? "done" : ""), role: "listitem", "data-step": s, "aria-current": idx === i ? "step" : null }, s))));
    if (r.status === "FAILED" || r.status === "EXPIRED") body.append(h("div", { class: "callout bad", id: "run-problem" }, r.status === "EXPIRED" ? "The injection expired before it was recovered; recovery was never verified for this run." : "The run failed before it finished: " + ((r.result && r.result.error) || "see the server log"), ));
    const remaining = Math.floor((new Date(r.expires_at).getTime() - (Date.now() + skew)) / 1000);
    body.append(card("Run", null, h("dl", { class: "kv", id: "run-facts" },
      h("dt", {}, "Requested by"), h("dd", {}, r.requested_by), h("dt", {}, "Reason"), h("dd", {}, r.reason || "-"), h("dt", {}, "Started"), h("dd", {}, fmtTime(r.started_at)),
      h("dt", {}, "Expires"), h("dd", { id: "run-expiry" }, fmtTime(r.expires_at) + (["ACTIVE", "INJECTING", "PENDING"].includes(r.status) ? (remaining > 0 ? ` (in ${fmtSeconds(remaining)})` : " (expired)") : "")),
      h("dt", {}, "Injected / recovered / verified"), h("dd", { id: "run-flags" }, `${r.injected} / ${r.recovered} / ${r.verified}`),
      h("dt", {}, "Parameters"), h("dd", { class: "mono small", id: "run-params" }, pretty(r.parameters)),
      h("dt", {}, "Incident"), h("dd", {}, r.incident_id ? h("a", { id: "run-incident", href: "#/incident/" + r.incident_id }, "Open the incident room") : "none yet"))));
    if (r.status === "ACTIVE") {
      const btn = h("button", { class: "btn primary", id: "run-recover", type: "button", disabled: !canRecover || null, onclick: async () => {
        btn.disabled = true;
        try { await api.recoverRun(runId); toast("Recovery recorded - verification result below.", "info"); await load(); } catch (e) { toast(`${e.code}: ${e.message}`, "error"); btn.disabled = !canRecover; }
      } }, "Recover and verify");
      body.append(card("Recover", null, h("p", { class: "small" }, "Ends the injected fault and checks recovery from telemetry. The incident can only resolve if the measured evidence supports it."), btn,
        canRecover ? null : h("div", { class: "muted small" }, "Recovering needs the admin role.")));
    }
    const ev = r.result && r.result.evaluation;
    if (ev) {
      const m = ev.metrics || {};
      body.append(card("Evaluation", null, h("div", { class: "row" }, pill(ev.verdict, ev.verdict === "PASS" ? "ok" : ev.verdict === "FAIL" ? "bad" : "info"), h("span", { class: "small", id: "run-verdict" }, ev.verdict)),
        h("ul", { class: "reasons", id: "run-checks" }, (m.checks || []).map((c) => h("li", {}, (c.ok ? "✔ " : "✘ ") + c.check + (c.detail ? " - " + c.detail : "")))),
        h("details", {}, h("summary", {}, "All recorded metrics"), h("pre", { class: "mono small" }, pretty(m)))));
    }
  }
  await load();
  timer = setInterval(load, 1500);
  return () => { alive = false; stop(); };
}
