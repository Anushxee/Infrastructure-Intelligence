// Stand-alone Postmortem page: the same panel the Incident Room embeds, loaded automatically.
import { api } from "../api.js";
import { postmortemPanel } from "../panels.js";
import { h } from "../util.js";

export default async function view(main, incidentId) {
  if (!incidentId) { main.append(h("h1", {}, "Postmortem"), h("div", { class: "callout info", id: "pm-pick" }, "Choose an incident, then open its postmortem.", " ", h("a", { href: "#/incidents" }, "Incidents"), " · ", h("a", { href: "#/handoff" }, "Morning handoff"))); return; }
  let inc;
  try { inc = (await api.incident(incidentId)).incident; } catch (e) { main.append(h("h1", {}, "Postmortem"), h("div", { class: "callout bad", role: "alert" }, `${e.code}: ${e.message}`)); return; }
  const p = postmortemPanel(incidentId);
  main.append(h("div", { class: "row" }, h("h1", {}, "Postmortem"), h("a", { class: "right", href: "#/incident/" + incidentId, id: "back-room" }, "Back to the incident room")), h("p", { class: "muted", id: "pm-title" }, inc.title), p.card());
  await p.load();
}
