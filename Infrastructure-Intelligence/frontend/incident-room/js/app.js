import * as theme from "./theme.js";
import { api, getToken } from "./api.js";
import { h, clear } from "./util.js";
import { toast } from "./ui.js";
import incidents from "./views/incidents.js";
import room from "./views/room.js";
import settings from "./views/settings.js";
import handoff from "./views/handoff.js";
import evaluation from "./views/evaluation.js";
import dashboard from "./views/dashboard.js";
import topology from "./views/topology.js";
import scenarios from "./views/scenarios.js";
import run from "./views/run.js";
import replay from "./views/replay.js";
import postmortem from "./views/postmortem.js";
import ml from "./views/ml.js";
import features from "./views/features.js";
import monitoring from "./views/monitoring.js";
import faults from "./views/faults.js";

// nav: shown in the top bar. Detail routes (incident, run, replay, postmortem) take an id, are not in the bar, and highlight their parent.
const ROUTES = [
  { path: "dashboard", label: "Overview", view: dashboard },
  { path: "features", label: "Features", view: features },
  { path: "monitoring", label: "Monitoring", view: monitoring },
  { path: "topology", label: "Topology", view: topology },
  { path: "ml", label: "ML Detection", view: ml },
  { path: "faults", label: "Fault Lab", view: faults },
  { path: "incidents", label: "Incidents", view: incidents },
  { path: "scenarios", label: "Simulation", view: scenarios },
  { path: "evaluation", label: "Evaluation", view: evaluation },
  { path: "handoff", label: "Handoff", view: handoff },
  { path: "settings", label: "Settings", view: settings },
];
const DETAIL = {
  incident: { parent: "incidents", label: "Incident Room", view: room },
  runs: { parent: "scenarios", label: "Scenario runs", view: run },
  run: { parent: "scenarios", label: "Scenario run", view: run },
  replay: { parent: "incidents", label: "Replay", view: replay },
  postmortem: { parent: "incidents", label: "Postmortem", view: postmortem },
};
let cleanup = null;

function parse() {
  const parts = (location.hash.replace(/^#\/?/, "") || "dashboard").split("/");
  return { name: parts[0], arg: parts[1] };
}
function nav(active) {
  const n = document.getElementById("nav"); clear(n);
  for (const r of ROUTES) n.append(h("a", { href: "#/" + r.path, "aria-current": active === r.path ? "page" : null }, r.label));
}
async function route() {
  if (cleanup) { try { cleanup(); } catch (e) { /* ignore */ } cleanup = null; }
  const { name, arg } = parse();
  const main = document.getElementById("main");
  clear(main);
  const found = DETAIL[name] || ROUTES.find((r) => r.path === name) || ROUTES[0];
  nav(DETAIL[name] ? DETAIL[name].parent : found.path);
  const view = found.view;
  document.title = found.label + " – Infrastructure Intelligence";
  try { cleanup = (await view(main, arg)) || null; }
  catch (e) { main.append(h("div", { class: "callout bad", role: "alert" }, "Could not render this view: " + e.message)); }
}
async function heartbeat() {
  const c = document.getElementById("conn");
  try { const r = await api.health(); c.className = "pill " + (r.status === "ok" ? "ok" : "bad"); c.textContent = r.status === "ok" ? "API online" : "API degraded"; }
  catch (e) { c.className = "pill bad"; c.textContent = "API unreachable"; }
}
theme.init();
window.addEventListener("hashchange", route);
route(); heartbeat(); setInterval(heartbeat, 15000);
if (!getToken()) toast("No API token set - open Settings to enter one.", "error");
