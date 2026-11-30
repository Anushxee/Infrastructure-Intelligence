// Stand-alone Replay page: the same panel the Incident Room embeds, loaded automatically.
import { api } from "../api.js";
import { replayPanel } from "../panels.js";
import { h } from "../util.js";

export default async function view(main, incidentId) {
  if (!incidentId) { main.append(h("h1", {}, "Replay"), h("div", { class: "callout info", id: "replay-pick" }, "Choose an incident, then open its replay.", " ", h("a", { href: "#/incidents" }, "Incidents"))); return; }
  let inc;
  try { inc = (await api.incident(incidentId)).incident; } catch (e) { main.append(h("h1", {}, "Replay"), h("div", { class: "callout bad", role: "alert" }, `${e.code}: ${e.message}`)); return; }
  const p = replayPanel(incidentId);
  main.append(h("div", { class: "row" }, h("h1", {}, "Replay"), h("a", { class: "right", href: "#/incident/" + incidentId, id: "back-room" }, "Back to the incident room")), h("p", { class: "muted", id: "replay-title" }, inc.title), p.card());
  await p.load();
  return () => p.stop();
}
