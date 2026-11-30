// Panels shared by the Incident Room (inline cards) and the stand-alone Replay / Postmortem pages. Both are built ONLY from the API:
// replay frames are reconstructed server-side from the durable event log; the postmortem is a server-built projection of stored data.
import { api } from "./api.js";
import { h, clear, append, card, empty, pill, fmtTime } from "./util.js";
import { toast } from "./ui.js";

export function replayPanel(incidentId) {
  const S = { rp: null };
  function stopReplay() { if (S.rp && S.rp.timer) { clearInterval(S.rp.timer); S.rp.timer = null; } }
  function paintReplay() { const host = document.getElementById("replay-host"); if (host) { clear(host); append(host, replayInner()); } else stopReplay(); }
  function replayGo(i) { const r = S.rp; r.idx = Math.max(0, Math.min(r.data.frames.length - 1, i)); if (r.idx === r.data.frames.length - 1) { r.playing = false; stopReplay(); } paintReplay(); }
  function replayPlay() {
    const r = S.rp; if (r.playing) { r.playing = false; stopReplay(); return paintReplay(); }
    if (r.idx >= r.data.frames.length - 1) r.idx = 0;
    r.playing = true; r.timer = setInterval(() => replayGo(r.idx + 1), r.speed); paintReplay();
  }
  async function loadReplay() {
    try { S.rp = { data: await api.replay(incidentId), idx: 0, playing: false, speed: 800, timer: null }; paintReplay(); }
    catch (e) { toast(`${e.code}: ${e.message}`, "error"); }
  }
  function replayInner() {
    const r = S.rp;
    if (!r) return [h("div", { class: "muted small" }, "Replays the incident from its durable event log - exactly what was recorded, in order. Nothing is scripted."),
      h("button", { class: "btn small", id: "replay-load", type: "button", onclick: loadReplay }, "Load replay")];
    const d = r.data, n = d.frames.length;
    if (!n) return [empty("This incident has no recorded events.")];
    const f = d.frames[r.idx], s = f.state;
    return [h("div", { class: "row small" }, pill(d.consistent_with_live ? "matches live state" : "DOES NOT match live state", d.consistent_with_live ? "ok" : "bad"), pill(d.gapless ? "gapless sequence" : "sequence gap", d.gapless ? "ok" : "bad"),
        h("span", { class: "muted" }, `${n} events · ${fmtTime(d.first_at)} → ${fmtTime(d.last_at)}`)),
      h("div", { class: "row" },
        h("button", { class: "btn small", id: "replay-reset", type: "button", onclick: () => { r.playing = false; stopReplay(); replayGo(0); } }, "⏮"),
        h("button", { class: "btn small", id: "replay-prev", type: "button", onclick: () => replayGo(r.idx - 1) }, "◀ Step"),
        h("button", { class: "btn small primary", id: "replay-play", type: "button", onclick: replayPlay }, r.playing ? "Pause" : "Play"),
        h("button", { class: "btn small", id: "replay-next", type: "button", onclick: () => replayGo(r.idx + 1) }, "Step ▶"),
        h("label", { class: "small" }, "Speed ", h("select", { id: "replay-speed", onchange: (ev) => { r.speed = Number(ev.target.value); if (r.playing) { stopReplay(); r.timer = setInterval(() => replayGo(r.idx + 1), r.speed); } } },
          [["Slow", 1600], ["Normal", 800], ["Fast", 250]].map(([t, v]) => h("option", { value: v, selected: v === r.speed }, t)))),
        h("input", { type: "range", id: "replay-scrub", min: 0, max: n - 1, value: r.idx, "aria-label": "Replay position", oninput: (ev) => { r.playing = false; stopReplay(); replayGo(Number(ev.target.value)); } })),
      h("div", { class: "hyp top", id: "replay-current", "data-index": r.idx, "data-sequence": f.sequence },
        h("div", { class: "row" }, pill(f.category, ""), h("strong", {}, `#${f.sequence} ${f.event_type}`), h("span", { class: "muted small" }, `${fmtTime(f.occurred_at)} · ${f.producer}${f.actor ? " · " + f.actor : ""}`)),
        h("div", {}, f.headline),
        h("div", { class: "small muted", id: "replay-state" }, `State after this event - status ${s.status || "-"} · suspect ${s.primary_suspect || "-"}${s.rca_confidence ? " (" + s.rca_confidence + ")" : ""} · anomalies ${s.anomalies} · tasks ${s.tasks_done}/${s.tasks_total} done · comments ${s.comments} · recovery ${s.recovery_verified === null ? "no evidence" : (s.recovery_verified ? "verified" : "NOT verified")}`)),
      h("ol", { class: "list", id: "replay-frames" }, d.frames.map((x) => h("li", { class: x.index === r.idx ? "current" : "", "data-index": x.index }, h("button", { class: "linkbtn small", type: "button", onclick: () => { r.playing = false; stopReplay(); replayGo(x.index); } }, `#${x.sequence} ${fmtTime(x.occurred_at)} `), x.headline)))];
  }
  function replayCard() { return card("Replay", null, h("div", { id: "replay-host" }, replayInner())); }

  return { card: replayCard, stop: stopReplay, load: loadReplay };
}

export function postmortemPanel(incidentId) {
  const S = { pm: null };
  async function loadPostmortem() {
    try { S.pm = await api.postmortem(incidentId); paintPm(); } catch (e) { toast(`${e.code}: ${e.message}`, "error"); }
  }
  function paintPm() { const host = document.getElementById("pm-host"); if (host) { clear(host); append(host, pmInner()); } }
  function pmInner() {
    const pm = S.pm;
    if (!pm) return [h("div", { class: "muted small" }, "A factual summary built only from what was recorded. Open incidents produce a DRAFT."), h("button", { class: "btn small", id: "pm-load", type: "button", onclick: loadPostmortem }, "Generate postmortem")];
    const t = pm.timing, r = pm.root_cause;
    return [h("div", { class: "row" }, pill(pm.state, pm.draft ? "bad" : "ok"), h("button", { class: "btn small", id: "pm-refresh", type: "button", onclick: loadPostmortem }, "Refresh")),
      h("ul", { class: "reasons", id: "pm-facts" },
        h("li", {}, `Detected ${fmtTime(t.detected_at)}; ` + (t.first_response_at ? `first response ${t.first_response_minutes} min later (target ${t.response_target_minutes} min: ${t.first_response_met_target ? "met" : "MISSED"})` : "no first response recorded")),
        h("li", {}, t.resolved_at ? `Resolved ${fmtTime(t.resolved_at)} - duration ${t.duration_minutes} min` : `Ongoing - ${t.elapsed_minutes_so_far} min so far`),
        h("li", { id: "pm-root" }, r.statement + (r.confidence_state ? ` (${r.confidence_state})` : "")),
        h("li", {}, `Recovery: ${pm.recovery.phase.replaceAll("_", " ")}`), h("li", {}, `Tasks ${pm.response_actions.tasks_done}/${pm.response_actions.tasks_total} done, ${pm.response_actions.actions.length} action(s), ${pm.response_actions.comments} comment(s)`)),
      pm.recommendations.length ? h("div", {}, h("h3", {}, "Suggested follow-ups (rule-based - each shows its basis)"), h("ul", { class: "reasons", id: "pm-recs" }, pm.recommendations.map((x) => h("li", {}, x.text, h("span", { class: "muted small" }, "  (basis: " + x.basis + ")"))))) : null,
      h("details", {}, h("summary", {}, "Markdown export"), h("pre", { class: "mono small", id: "pm-markdown" }, pm.markdown))];
  }
  function postmortemCard() { return card("Postmortem", null, h("div", { id: "pm-host" }, pmInner())); }

  return { card: postmortemCard, load: loadPostmortem };
}
