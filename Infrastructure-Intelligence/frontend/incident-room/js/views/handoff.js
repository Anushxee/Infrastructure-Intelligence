// Morning handoff: what needs attention, in priority order. Everything comes from GET /api/handoff (stored data only); next steps are rule-derived server-side, each with its basis.
import { api } from "../api.js";
import { h, card, empty, pill, priorityPill, fmtTime, fmtSeconds, short } from "../util.js";

export default async function view(main) {
  const hoursSel = h("select", { id: "handoff-window", "aria-label": "Recently-closed window" }, [[12, "12 h"], [24, "24 h"], [72, "3 days"]].map(([v, t]) => h("option", { value: v }, t)));
  const body = h("div", { id: "handoff-body" });
  main.append(h("h1", {}, "Morning handoff"), h("div", { class: "row small" }, h("label", { for: "handoff-window" }, "Recently closed within "), hoursSel), body);
  async function load() {
    body.replaceChildren();
    let d;
    try { d = await api.handoff(Number(hoursSel.value)); } catch (e) { body.append(h("div", { class: "callout bad", role: "alert" }, `${e.code || "ERROR"}: ${e.message}`)); return; }
    const s = d.summary;
    body.append(h("div", { class: "row", id: "handoff-summary" }, pill(`${s.active} active`, s.active ? "bad" : "ok"), pill(`${s.overdue} response overdue`, s.overdue ? "bad" : "ok"), pill(`${s.high} HIGH`, s.high ? "bad" : ""),
      pill(`${s.recovery_unverified} recovery unverified`, s.recovery_unverified ? "bad" : ""), pill(`${s.recently_closed} recently closed`, ""), h("span", { class: "muted small" }, "generated " + fmtTime(d.generated_at))));
    body.append(card("Needs attention", d.active.length, d.active.length ? d.active.map((a) => h("div", { class: "hyp" + (a.response_overdue ? " top" : ""), "data-incident": a.incident_id },
      h("div", { class: "row" }, priorityPill(a.priority), h("a", { href: "#/incident/" + a.incident_id }, h("strong", {}, a.title)), pill(a.status, ""), a.response_overdue ? pill("RESPONSE OVERDUE", "bad") : null,
        h("span", { class: "muted small" }, a.seconds_to_deadline >= 0 ? "respond within " + fmtSeconds(a.seconds_to_deadline) : "deadline passed " + fmtSeconds(a.seconds_to_deadline) + " ago")),
      h("div", { class: "small muted" }, `suspect ${a.primary_suspect || "none yet"} · ${a.open_tasks} open task(s), ${a.unassigned_tasks} unassigned · recovery ${a.recovery_phase.replaceAll("_", " ")} · last event ${a.last_event ? a.last_event.type + " " + fmtTime(a.last_event.at) : "-"}`),
      h("ul", { class: "reasons" }, a.next_steps.length ? a.next_steps.map((n) => h("li", {}, n.text, h("span", { class: "muted small" }, "  (basis: " + n.basis + ")"))) : [h("li", {}, "No outstanding step derived from the recorded state.")]))) : [empty("No active incidents.")]));
    body.append(card("Recently closed", d.recently_closed.length, d.recently_closed.length ? h("ul", { class: "list" }, d.recently_closed.map((c) => h("li", {}, priorityPill(c.priority), " ", h("a", { href: "#/incident/" + c.incident_id }, c.title), " ", pill(c.status, "ok"), h("span", { class: "muted small" }, " closed " + fmtTime(c.closed_at))))) : empty("Nothing closed in this window.")));
  }
  hoursSel.addEventListener("change", load);
  await load();
}
