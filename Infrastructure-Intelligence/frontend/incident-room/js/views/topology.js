// Topology: the catalog dependency graph (source depends on target) coloured by what the backend says about ACTIVE incidents. Layout is the only thing computed here.
import { api } from "../api.js";
import { render } from "../graph.js";
import { h, card, empty, pill, priorityPill } from "../util.js";

export default async function view(main) {
  const host = h("div", { id: "topo-host" });
  main.append(h("h1", {}, "Topology"), h("div", { id: "topo-body" }, host));
  const body = document.getElementById("topo-body");
  let topo, dash;
  try { [topo, dash] = await Promise.all([api.topology(), api.dashboard()]); }
  catch (e) { body.append(h("div", { class: "callout bad", role: "alert" }, `${e.code}: ${e.message}`)); return; }
  const heat = Object.fromEntries(dash.service_heat.map((x) => [x.service_id, x]));
  const nodes = topo.services.map((s) => {
    const t = heat[s.id];
    const role = [t && t.suspect_incidents ? "suspect" : t ? "symptom" : "", s.simulated ? "simulated" : ""].filter(Boolean).join(" ");
    return { id: s.id, role, sub: `${s.kind} · ${s.criticality}${s.simulated ? " · simulated" : ""}` };
  });
  const edges = topo.edges.map((e) => ({ source: e.source, target: e.target, port: e.port, status: "ACTIVE" }));
  body.prepend(h("div", { class: "callout info", id: "topo-note" }, topo.note));
  render(host, nodes, edges);
  body.append(h("div", { class: "legend", id: "topo-legend" },
    h("span", {}, "▢ no active incident"), h("span", {}, "▢ thick red outline: affected by an active incident"), h("span", {}, "▢ thick blue outline: named suspect of an active incident"),
    h("span", {}, "▢ dashed outline: simulated service (no real container)"), h("span", {}, "Arrow: source depends on target")));

  body.append(card("Services", topo.services.length, h("div", { class: "table-wrap" }, h("table", { id: "topo-services" },
    h("thead", {}, h("tr", {}, ["Service", "Kind", "Criticality", "Real / simulated", "Depends on", "Depended on by", "Active incidents"].map((c) => h("th", { scope: "col" }, c)))),
    h("tbody", {}, topo.services.map((s) => {
      const t = heat[s.id];
      return h("tr", { "data-service": s.id },
        h("td", { class: "mono" }, s.id), h("td", {}, s.kind), h("td", {}, pill(s.criticality, s.criticality === "critical" ? "bad" : "info")), h("td", {}, s.simulated ? pill("simulated", "simulated") : pill("real", "ok")),
        h("td", { class: "small mono" }, topo.edges.filter((e) => e.source === s.id).map((e) => e.target).join(", ") || "-"),
        h("td", { class: "small mono" }, topo.edges.filter((e) => e.target === s.id).map((e) => e.source).join(", ") || "-"),
        h("td", {}, t ? t.incident_ids.map((id, i) => h("a", { href: "#/incident/" + id, class: "small" }, (i ? ", " : "") + "incident " + id.slice(0, 8))) : h("span", { class: "muted" }, "none")));
    }))))));
  body.append(card("Customer-facing paths", topo.capabilities.length, topo.capabilities.length ? h("ul", { class: "reasons", id: "topo-capabilities" }, topo.capabilities.map((c) =>
    h("li", {}, h("strong", {}, c.name), " ", pill(c.criticality, c.criticality === "critical" ? "bad" : "info"), c.customer_facing ? pill("customer-facing", "predicted") : null, h("div", { class: "mono small" }, c.path.join(" → "))))) : empty("No capabilities defined.")));
}
