import { api } from "../api.js";
import { connectLive } from "../live.js";
import { h, clear, card, empty, priorityPill, pill, fmtTime } from "../util.js";

const PRIORITIES = ["HIGH", "MEDIUM", "LOW"];

export default async function view(main) {
  const state = { status: "", priority: "" };
  const machine = await api.machine().catch(() => null);                    // statuses come from the server's state machine
  const statuses = machine ? Object.keys(machine.transitions) : [];
  const body = h("div", {});
  const sel = (name, label, options) => h("div", {}, h("label", { for: "f-" + name }, label),
    h("select", { id: "f-" + name, onchange: (e) => { state[name] = e.target.value; load(); } }, h("option", { value: "" }, "All"), options.map((o) => h("option", { value: o }, o))));
  main.append(h("div", { class: "row" }, h("h1", {}, "Incidents"), h("span", { class: "right" })),
    h("div", { class: "row" }, sel("status", "Status", statuses), sel("priority", "Priority", PRIORITIES),
      h("button", { class: "btn", type: "button", onclick: () => load() }, "Refresh")),
    h("div", { class: "card", id: "incident-list" }, body));

  async function load() {
    clear(body);
    try {
      const r = await api.list({ status: state.status, priority: state.priority, limit: 100 });
      body.append(h("p", { class: "muted small" }, `${r.count} of ${r.total} incident(s). Server time ${fmtTime(r.server_time)}.`));
      if (!r.items.length) { body.append(empty("No incidents match. Incidents are created from detected anomalies by the platform; nothing is shown that the backend does not hold.")); return; }
      body.append(h("div", { class: "table-wrap" }, h("table", {},
        h("thead", {}, h("tr", {}, ["Priority", "Title", "Status", "Suspect", "Services", "Deadline", "Detected"].map((c) => h("th", { scope: "col" }, c)))),
        h("tbody", {}, r.items.map((i) => {
          const go = () => { location.hash = "#/incident/" + i.incident_id; };
          return h("tr", { class: "clickable", onclick: go },
            h("td", {}, priorityPill(i.priority)),
            h("td", {}, h("a", { href: "#/incident/" + i.incident_id, onclick: (e) => e.stopPropagation() }, i.title)),
            h("td", {}, pill(i.status, "info")),
            h("td", { class: "mono" }, i.primary_suspect || h("span", { class: "muted" }, "none named")),
            h("td", {}, String(i.affected_services.length)),
            h("td", { class: "small" }, fmtTime(i.response_deadline)),
            h("td", { class: "small" }, fmtTime(i.detected_at)));
        })))));
    } catch (e) { body.append(h("div", { class: "callout bad", role: "alert" }, `${e.code}: ${e.message}`, e.status === 401 ? " - set your API token in Settings." : "")); }
  }
  await load();
  let t = null;
  const live = connectLive({ path: "/ws/feed", onMessage: (m) => { if (m.type === "change") { clearTimeout(t); t = setTimeout(load, 150); } } });
  return () => { clearTimeout(t); live.close(); };
}
