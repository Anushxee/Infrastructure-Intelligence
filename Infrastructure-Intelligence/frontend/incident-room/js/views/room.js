// Incident Room. Every value rendered here comes from the platform API (incident, timeline, evidence, hypotheses, impact, anomalies, tasks, comments,
// audit, state machine). There are no incident, service or scenario names in this file, and no scenario-specific branches.
import { api } from "../api.js";
import { h, clear, append, card, empty, priorityPill, pill, fmtTime, fmtSeconds, pct, num, short, pretty } from "../util.js";
import { toast, modal } from "../ui.js";
import { render as renderGraph } from "../graph.js";
import { connectLive } from "../live.js";
import { replayPanel, postmortemPanel } from "../panels.js";

const CLOSED = ["RESOLVED", "FALSE_POSITIVE"];
const latest = (events, type) => [...events].reverse().find((e) => e.event_type === type);

export default async function view(main, incidentId) {
  if (!incidentId) { location.hash = "#/incidents"; return; }
  const st = { data: null, skew: 0, lastSeq: 0, ticker: null, poller: null, alive: true };
  const root = h("div", { id: "room" });
  main.append(root);

  async function fetchAll() {
    // ORDER MATTERS: the timeline (and so the cursor) is read FIRST. Everything fetched after it is at least as new, so state >= cursor and a
    // reconnect from the cursor can never skip an event the screen does not yet reflect (a later event just triggers one more reload).
    const tl = await api.timeline(incidentId);
    const cursor = tl.last_sequence;
    const [env, evidence, hyps, impact, anomalies, tasks, comments, audit, machine, actions, runbook, me, catalog, runs, scenarios, recov, similar] = await Promise.all([
      api.incident(incidentId), api.evidence(incidentId), api.hypotheses(incidentId), api.impact(incidentId),
      api.anomalies(incidentId), api.tasks(incidentId), api.comments(incidentId), api.audit(incidentId), api.machine(),
      api.actions(incidentId), api.runbook(incidentId), api.me(), api.actionCatalog(), api.scenarioRuns(incidentId), api.scenarios(), api.recovery(incidentId), api.similar(incidentId)]);
    st.skew = new Date(env.server_time).getTime() - Date.now();                 // server clock - local clock: the countdown never trusts the browser clock alone
    st.lastSeq = cursor;
    st.data = { recov, similar, inc: env.incident, events: tl.events, evidence: evidence.items, hyps: hyps.items, impact, anomalies: anomalies.items, tasks: tasks.items, comments: comments.items, audit: audit.items, machine,
      actions: actions.items, runbook, me, catalog, runs: runs.items, scenarioIndex: Object.fromEntries(scenarios.items.map((x) => [x.scenario_id, x])) };
    st.actionSkew = new Date(actions.server_time).getTime() - Date.now();
    if (st.live) st.live.advance(cursor);
  }
  async function refresh(showError = true) {
    try { await fetchAll(); draw(); }
    catch (e) {
      if (!st.data) { clear(root); root.append(h("div", { class: "callout bad", role: "alert" }, `${e.code || "ERROR"}: ${e.message}`, e.status === 401 ? " - set your API token in Settings." : "")); }
      else if (showError) toast(`${e.code}: ${e.message}`, "error");
    }
  }
  let refreshTimer = null;
  function scheduleRefresh() { clearTimeout(refreshTimer); refreshTimer = setTimeout(() => refresh(false), 120); }     // coalesce a burst of events into one reload
  function liveAttrs() {                                                       // integrity counters exposed for diagnostics / tests
    const n = document.getElementById("live-state");
    if (n && st.live) for (const [k, v] of [["cursor", st.live.cursor], ["duplicates", st.live.stats.duplicates], ["gaps", st.live.stats.gaps], ["resyncs", st.live.stats.resyncs], ["applied", st.live.stats.applied], ["last-close", st.live.stats.lastClose]]) n.setAttribute("data-" + k, String(v));
  }
  function setLive(state) {
    st.liveState = state; const n = document.getElementById("live-state");
    liveAttrs();
    if (n) { n.textContent = state === "live" ? "Live" : (state === "denied" ? "Live updates denied" : "Reconnecting - polling"); n.className = "pill " + (state === "live" ? "ok" : "bad"); }
  }
  async function poll() {                                                      // safety net only: runs while the WebSocket is not live (no push => poll)
    if (!st.alive || !st.data || (st.live && st.live.open)) return;
    try { const t = await api.timeline(incidentId, st.lastSeq); if (t.events.length) await refresh(false); } catch (e) { /* transient; next tick retries */ }
  }
  async function act(fn, ok) {
    try { await fn(); if (ok) toast(ok); await refresh(); } catch (e) { toast(`${e.code}: ${e.message}`, "error"); if (e.code === "VERSION_CONFLICT") await refresh(false); }
  }

  // ------------------------------------------------------------------ derived (all from backend data)
  function derived() {
    const { inc, events, evidence, anomalies } = st.data;
    const rca = latest(events, "RCA_RESULT"), corr = latest(events, "CORRELATION_RESULT");
    const changes = events.filter((e) => e.event_type === "INCIDENT_STATUS_CHANGED");
    const firstResponse = changes.find((e) => e.payload.from_status === "DETECTED");
    const recovery = events.filter((e) => e.event_type === "RECOVERY_EVIDENCE");
        return { rca: rca && rca.payload, corr: corr && corr.payload, firstResponse, recovery, simulated: evidence.filter((e) => e.provenance === "simulated") };
  }

  // ------------------------------------------------------------------ countdown
  function tickCountdown() {
    liveAttrs();
    for (const n of document.querySelectorAll(".act-remain")) n.textContent = fmtSeconds(Math.max(0, (new Date(n.getAttribute("data-expires")).getTime() - (Date.now() + st.skew)) / 1000));
    const node = document.getElementById("countdown"), note = document.getElementById("countdown-note");
    if (!node || !st.data) return;
    const { inc } = st.data, d = derived();
    const deadline = new Date(inc.response_deadline).getTime();
    if (d.firstResponse) {
      const at = new Date(d.firstResponse.occurred_at).getTime(), met = at <= deadline;
      node.className = "countdown closed"; node.textContent = fmtSeconds((at - new Date(inc.detected_at).getTime()) / 1000);
      note.textContent = `First response ${met ? "within" : "AFTER"} the ${inc.response_target_minutes} min target (${met ? "met" : "missed"}) - ${fmtTime(d.firstResponse.occurred_at)}`;
      return;
    }
    if (CLOSED.includes(inc.status)) { node.className = "countdown closed"; node.textContent = "closed"; note.textContent = `Incident ${inc.status}.`; return; }
    const remain = (deadline - (Date.now() + st.skew)) / 1000;
    node.className = "countdown" + (remain < 0 ? " overdue" : "");
    node.textContent = (remain < 0 ? "OVERDUE +" : "") + fmtSeconds(remain);
    note.textContent = `Response deadline ${fmtTime(inc.response_deadline)} - a ${inc.response_target_minutes} min TARGET for first response, not a repair-time estimate.`;
  }

  // ------------------------------------------------------------------ panels
  function header() {
    const { inc, machine } = st.data;
    const order = machine.order, idx = order.indexOf(inc.status);
    const next = machine.transitions[inc.status] || [];
    return h("div", { class: "card room-head" },
      h("div", { class: "room-title" }, h("h1", { id: "inc-title" }, inc.title), priorityPill(inc.priority), pill(inc.status, "info"),
        h("span", { id: "live-state", class: "pill", role: "status", "aria-live": "polite" }, "..."),
        h("span", { class: "muted small" }, `incident ${short(inc.incident_id)} - v${inc.version} - priority source: ${inc.priority_source.replace(/_/g, " ")}`),
        h("span", { class: "small room-links" }, h("a", { id: "open-replay", href: "#/replay/" + inc.incident_id }, "Replay page"), " · ", h("a", { id: "open-postmortem", href: "#/postmortem/" + inc.incident_id }, "Postmortem page"), " · ", h("a", { href: "#/topology" }, "Topology"))),
      h("div", { class: "row" }, h("div", {}, h("div", { class: "countdown", id: "countdown", role: "timer", "aria-label": "Time to response deadline" }, "--:--"),
        h("div", { class: "muted small", id: "countdown-note" })),
        h("div", { class: "right row", id: "actions" }, next.length ? [h("span", { class: "muted small" }, "Move to:"), ...next.map((to) => {
          const back = machine.backward.includes(`${inc.status}->${to}`), needReason = machine.reason_required.includes(`${inc.status}->${to}`);
          return h("button", { class: "btn small" + (back ? " danger" : ""), type: "button", "data-to": to, onclick: () => transition(to, needReason, back) }, (back ? "↩ " : "") + to);
        })] : h("span", { class: "muted small" }, "Terminal status - no transitions."))),
      h("div", { class: "stepper", "aria-label": "Lifecycle" }, order.map((s, i) => h("span", { class: "step" + (s === inc.status ? " now" : (idx > i ? " done" : "")), "aria-current": s === inc.status ? "step" : null }, s))));
  }
  async function transition(to, needReason, back) {
    const { inc, machine } = st.data;
    const guard = machine.guards[`${inc.status}->${to}`];
    let reason = null;
    if (needReason || back) {
      const v = await modal(`${back ? "Move back to " : "Move to "}${to}`, [{ name: "reason", label: "Reason", type: "textarea", required: true }], "Apply",
        back ? "This is a backward transition. The reason is stored in the audit trail." : "A reason is required and is stored in the audit trail.");
      if (!v) return;
      reason = v.reason;
    } else if (guard) {
      reason = null;
    }
    await act(() => api.changeStatus(incidentId, { status: to, expected_version: inc.version, reason }), `Status -> ${to}`);
  }

  function summary() {
    const { inc, hyps } = st.data, d = derived();
    const top = hyps[0];
    const conf = d.rca ? d.rca.confidence_state : null;
    return h("div", { class: "grid cols-4" },
      h("div", { class: "card stat" }, h("div", { class: "label" }, "Primary suspect"), h("div", { class: "value mono", id: "suspect" }, inc.primary_suspect || "none named"),
        h("div", { class: "muted small" }, inc.primary_suspect ? "from the RCA result" : "evidence does not support naming one")),
      h("div", { class: "card stat" }, h("div", { class: "label" }, "Confidence"), h("div", { class: "value", id: "confidence" }, inc.confidence === null ? "unknown" : pct(inc.confidence)),
        conf ? pill(conf, conf === "CONFIDENT" ? "ok" : "") : null,
        inc.confidence !== null ? h("div", { class: "bar", "aria-hidden": "true" }, h("span", { "data-w": Math.round(inc.confidence * 100) })) : null,
        h("div", { class: "muted small" }, "heuristic score, not a calibrated probability")),
      h("div", { class: "card stat" }, h("div", { class: "label" }, "Affected services"), h("div", { class: "value", id: "affected-count" }, String(inc.affected_services.length)),
        h("div", { class: "small mono" }, inc.affected_services.join(", ") || "-")),
      h("div", { class: "card stat" }, h("div", { class: "label" }, "Blast radius"),
        h("div", { class: "value" }, st.data.impact.impact ? pct(st.data.impact.impact.blast_radius) : "not computed"),
        h("div", { class: "muted small" }, st.data.impact.impact ? "share of known services affected or at risk (PREDICTED part included)" : "impact analysis has not run yet")));
  }

  function priorityCard() {
    const { inc, impact } = st.data;
    const items = inc.priority_rationale.map((line) => {
      const m = line.match(/^(\S+) \[(OBSERVED|PREDICTED)\] ([+-]\d+): (.*)$/);
      if (m) return h("li", {}, h("span", { class: "pts" }, m[3]), h("div", {}, pill(m[2].toLowerCase(), m[2].toLowerCase()), " ", h("strong", {}, m[1].replace(/_/g, " ")), ": ", m[4]));
      return h("li", { class: "total" }, line);
    });
    return card("Why this priority", null,
      h("ul", { class: "list rationale", id: "rationale" }, items.length ? items : empty("No rationale recorded.")),
      !impact.applied && impact.impact ? h("div", { class: "callout" }, "The latest impact analysis is NOT what set the current priority (a manual priority or a closed incident takes precedence).") : null);
  }

  function impactCard() {
    const { impact } = st.data;
    if (!impact.impact) return card("Impact", null, empty("Impact analysis has not run for this incident. The priority shown is provisional."));
    const i = impact.impact, ev = new Map(st.data.evidence.map((e) => [e.evidence_id, e]));
    return card("Impact", null,
      h("div", { class: "row small" }, h("span", {}, "Capability: ", h("strong", {}, i.business_capability || "-")), h("span", {}, "Customer path: ", h("span", { class: "mono" }, (i.customer_path || []).join(" → ") || "-"))),
      h("div", { class: "grid cols-2" },
        h("div", {}, h("h3", {}, pill("observed", "observed"), " Seen in evidence"),
          h("ul", { class: "list", id: "observed-impact" }, i.observed_impact.length ? i.observed_impact.map((o) => h("li", {}, o.description,
            h("div", { class: "small muted" }, "evidence: ", o.evidence_refs.map((r) => h("span", { class: "mono", title: ev.has(r) ? ev.get(r).evidence_type : "not in this incident" }, short(r) + " "))))) : [empty("Nothing observed.")])),
        h("div", {}, h("h3", {}, pill("predicted", "predicted"), " Inferred - NOT yet observed"),
          h("ul", { class: "list", id: "predicted-impact" }, i.predicted_impact.length ? i.predicted_impact.map((q) => h("li", {}, q.description,
            h("div", { class: "small muted" }, "basis: " + q.basis))) : [empty("No predicted impact. (Predicted impact always carries a stated basis and is never presented as observed.)")]))));
  }

  function hypothesesCard() {
    const { hyps } = st.data, d = derived();
    return card("Hypotheses", hyps.length,
      hyps.length ? hyps.map((x, i) => h("div", { class: "hyp" + (i === 0 ? " top" : ""), "data-entity": x.entity_id },
        h("div", { class: "row" }, h("strong", { class: "mono" }, `#${x.rank} ${x.entity_id}`), pill("score " + num(x.score), ""), pill("confidence " + num(x.confidence), ""), h("span", { class: "muted small" }, `${x.evidence_refs.length} evidence`)),
        h("details", {}, h("summary", {}, "Why (ranking rationale)"), h("ul", { class: "reasons" }, x.reasons.map((r) => h("li", {}, String(r))))))) : [empty("No hypotheses yet - RCA has not produced a result.")],
      d.rca && d.rca.missing_evidence.length ? h("div", { id: "missing-evidence" }, h("h3", {}, "Missing evidence (uncertainty is shown, not hidden)"),
        h("ul", { class: "reasons" }, d.rca.missing_evidence.map((m) => h("li", {}, m)))) : null);
  }

  function evidenceCard() {
    const { evidence } = st.data;
    return card("Evidence", evidence.length, h("div", { class: "scroll", id: "evidence-list" }, evidence.length ? h("ul", { class: "list" }, evidence.map((e) => {
      const { _summary, _observed_at, _confidence, ...rest } = e.payload;
      return h("li", { "data-evidence-id": e.evidence_id }, h("div", { class: "row" }, pill(e.evidence_type, "info"), pill(e.provenance, e.provenance), h("span", { class: "muted small mono" }, short(e.evidence_id)),
        _observed_at ? h("span", { class: "muted small" }, fmtTime(_observed_at)) : null),
        h("div", {}, _summary || e.source_ref),
        h("details", {}, h("summary", {}, "Raw payload"), h("pre", { class: "code" }, pretty(rest))));
    })) : empty("No evidence stored for this incident.")));
  }

  function graphCard() {
    const { inc, evidence, anomalies, hyps } = st.data;
    const edgesByKey = new Map();
    for (const e of evidence.filter((x) => x.evidence_type === "topology_edge")) edgesByKey.set(e.source_ref, { source: e.payload.source, target: e.payload.target, port: e.payload.remote_port, status: e.payload.status });
    const edges = [...edgesByKey.values()];
    const symptom = new Map(); for (const a of anomalies) symptom.set(a.service_id, `${a.metric} (${a.severity})`);
    const ids = new Set([...inc.affected_services, ...edges.flatMap((e) => [e.source, e.target]), ...hyps.map((x) => x.entity_id)]);
    const nodes = [...ids].map((id) => ({ id, role: id === inc.primary_suspect ? "suspect" : (symptom.has(id) ? "symptom" : ""),
      sub: id === inc.primary_suspect ? "suspect" + (symptom.has(id) ? " · " + symptom.get(id) : "") : (symptom.get(id) || "no anomaly") }));
    const box = h("div", { id: "graph" });
    const ok = renderGraph(box, nodes, edges);
    return card("Dependency graph", edges.length + " edges", ok ? box : empty("No services to draw."),
      h("div", { class: "legend" }, h("span", {}, "Arrow: depends on"), h("span", {}, "Thick blue outline: suspect"), h("span", {}, "Red outline: anomalous"), h("span", {}, "Dashed red line: BROKEN dependency")),
      !edges.length ? h("div", { class: "callout" }, "No dependency evidence is stored for this incident, so no edges are drawn.") : null);
  }

  function timelineCard() {
    const { events } = st.data;
    const describe = (e) => {
      const p = e.payload || {};
      switch (e.event_type) {
        case "INCIDENT_STATUS_CHANGED": return `${p.from_status} → ${p.to_status}${p.reason ? " - " + p.reason : ""}`;
        case "ANOMALY_DETECTED": return `${p.metric} on ${p.service_id}: ${p.severity} (${num(p.deviation, 1)}σ)`;
        case "CORRELATION_RESULT": return `${p.alert_count_raw} alerts → ${p.alert_count_grouped} incident; confidence ${pct(p.confidence)}`;
        case "RCA_RESULT": return `suspect ${p.primary_suspect || "none"} (${p.confidence_state})`;
        case "IMPACT_RESULT": return `priority ${p.priority}; ${(p.observed_impact || []).length} observed / ${(p.predicted_impact || []).length} predicted impact`;
        case "EVIDENCE_ADDED": return `${p.evidence_type} (${p.provenance})`;
        case "COMMENT_ADDED": return `comment by ${e.actor || "?"}`;
        case "TASK_CREATED": case "TASK_UPDATED": return p.title || p.status || "";
        case "ACTION_REQUESTED": return `${p.action_type} on ${(p.parameters || {}).service_id} (${p.risk_level} risk) requested by ${p.requested_by}`;
        case "ACTION_APPROVED": return `${p.action_type} approved by ${p.approved_by}`;
        case "ACTION_REJECTED": return `${p.action_type} rejected by ${p.rejected_by}: ${p.reason}`;
        case "ACTION_EXPIRED": return `${p.action_type} expired while ${p.expired_from_status}`;
        case "ACTION_EXECUTED": return `${p.action_type} ${p.status}${p.mode === "dry_run" ? " (DRY RUN - nothing changed)" : ""}: ${p.summary}`;
        default: return "";
      }
    };
    return card("Timeline", events.length, h("div", { class: "scroll" }, events.length ? h("ol", { class: "timeline", id: "timeline" }, events.map((e) =>
      h("li", { "data-seq": e.sequence }, h("div", { class: "t" }, `#${e.sequence} - ${fmtTime(e.occurred_at)} - ${e.producer}${e.actor ? " - " + e.actor : ""}`),
        h("div", {}, h("strong", {}, e.event_type.replace(/_/g, " ").toLowerCase()), " ", describe(e)))) ) : empty("No events.")));
  }

  function tasksCard() {
    const { tasks, machine } = st.data;
    const title = h("input", { id: "task-title", placeholder: "New task", maxlength: 300, "aria-label": "New task title" });
    const assignee = h("input", { id: "task-assignee", placeholder: "assignee (optional)", maxlength: 64, "aria-label": "Assignee" });
    const statuses = ["OPEN", "ASSIGNED", "IN_PROGRESS", "BLOCKED", "DONE"];
    return card("Tasks & assignments", tasks.length,
      tasks.length ? h("ul", { class: "list", id: "tasks" }, tasks.map((t) => h("li", { "data-task-id": t.task_id }, h("div", { class: "row" }, h("strong", {}, t.title), pill(t.status, "info"), h("span", { class: "muted small" }, t.assignee ? "assigned to " + t.assignee : "unassigned")),
        h("div", { class: "row" }, statuses.filter((s) => s !== t.status).map((s) => h("button", { class: "btn small", type: "button", onclick: () => act(() => api.updateTask(t.task_id, { status: s, expected_version: t.version }), `Task -> ${s}`) }, s)))))) : empty("No tasks yet."),
      h("form", { class: "row", onsubmit: (e) => { e.preventDefault(); if (!title.value.trim()) return; act(() => api.addTask(incidentId, { title: title.value.trim(), assignee: assignee.value.trim() || null }), "Task added"); } },
        title, assignee, h("button", { class: "btn primary", type: "submit" }, "Add task")));
  }

  function commentsCard() {
    const { comments } = st.data;
    const box = h("textarea", { id: "comment-body", maxlength: 4000, "aria-label": "Comment", placeholder: "Add a comment (shown with your authenticated identity)" });
    return card("Comments", comments.length,
      comments.length ? h("ul", { class: "list", id: "comments" }, comments.map((c) => h("li", {}, h("div", { class: "small muted" }, `${c.author} - ${fmtTime(c.created_at)}`), h("div", {}, c.body)))) : empty("No comments yet."),
      h("form", { onsubmit: (e) => { e.preventDefault(); if (!box.value.trim()) return; act(() => api.addComment(incidentId, { body: box.value.trim() }), "Comment added"); } },
        box, h("div", { class: "row" }, h("button", { class: "btn primary", type: "submit" }, "Post comment"))));
  }

  function recoveryCard() {
    const { inc } = st.data, d = derived();
    const rec = d.recovery;
    const rv = st.data.recov;
    return card("Recovery state", null,
      h("div", { class: "row", id: "recovery-phase", "data-phase": rv.phase }, pill(rv.phase.replaceAll("_", " "), rv.phase === "VERIFIED" || rv.phase === "RESOLVED" ? "ok" : (rv.phase === "NOT_IN_RECOVERY" ? "" : "bad")),
        h("span", { class: "small" }, rv.can_resolve ? "Recovery is verified - the incident may be resolved." : rv.reopen_allowed ? "Verified regression - the incident may be reopened." : "Resolving is blocked until recovery is verified.")),
      rv.blocking.length ? h("ul", { class: "reasons", id: "recovery-blocking" }, rv.blocking.map((b) => h("li", {}, b))) : null,
      !rec.length ? h("div", { class: "callout", id: "recovery-none" }, "No recovery evidence has been recorded. Recovery is not claimed - an incident cannot be resolved without objective verification.") :
        rec.map((r) => h("div", { class: "hyp" }, h("div", { class: "row" }, pill(r.payload.verified ? "verified" : "NOT verified", r.payload.verified ? "ok" : "bad"), h("span", { class: "muted small" }, fmtTime(r.occurred_at))),
          h("ul", { class: "list" }, r.payload.checks.map((c) => h("li", {}, pill(c.passed ? "pass" : "fail", c.passed ? "ok" : "bad"), " ", h("strong", {}, c.check), " - ", c.detail))))),
      h("div", { class: "muted small" }, `Status: ${inc.status}${inc.resolved_at ? " - resolved at " + fmtTime(inc.resolved_at) : ""}`));
  }

  const replayP = replayPanel(incidentId), pmP = postmortemPanel(incidentId);   // js/panels.js (also used by the stand-alone #/replay and #/postmortem pages)

  // ------------------------------------------------------------------ investigator (evidence-grounded assistant; read-only, never executes anything)
  function paintAi() { const host = document.getElementById("ai-host"); if (host) { clear(host); append(host, aiInner()); } }
  async function askAi(kind) {
    st.ai = Object.assign(st.ai || {}, { busy: kind, error: null }); paintAi();
    try { st.ai.answer = await api.investigate(incidentId, kind); } catch (e) { st.ai.error = `${e.code}: ${e.message}`; }
    st.ai.busy = null; paintAi();
  }
  async function loadAiQuestions() { try { st.ai = Object.assign(st.ai || {}, { questions: (await api.investigatorQuestions()).questions }); } catch (e) { st.ai = Object.assign(st.ai || {}, { error: `${e.code}: ${e.message}` }); } paintAi(); }
  function aiInner() {
    const a = st.ai || {};
    if (!a.questions) { if (!a.loading) { a.loading = true; st.ai = a; loadAiQuestions(); } return [empty("Loading questions...")]; }
    const ans = a.answer, cited = ans ? new Map(ans.cited_facts.map((c) => [c.ref, c])) : new Map();
    return [h("div", { class: "muted small" }, "Assistant over STORED evidence only. It is not a source of truth, every claim cites evidence, and it never runs actions."),
      h("div", { class: "row", id: "ai-questions" }, a.questions.map((q) => h("button", { class: "btn small", type: "button", "data-kind": q.kind, disabled: !!a.busy, onclick: () => askAi(q.kind) }, q.text))),
      a.error ? h("div", { class: "callout bad", role: "alert" }, a.error) : null,
      ans ? h("div", { class: "hyp top", id: "ai-answer", "data-kind": ans.question_kind, "data-grounded": String(ans.grounded) },
        h("div", { class: "row" }, h("strong", {}, ans.question), pill("confidence " + ans.confidence.level, ""), pill(ans.grounded ? "grounded" : "NOT grounded", ans.grounded ? "ok" : "bad"), h("span", { class: "muted small" }, ans.confidence.basis)),
        h("div", {}, ans.answer),
        ans.claims.length ? h("ul", { class: "list", id: "ai-claims" }, ans.claims.map((c) => h("li", {}, c.text, h("div", { class: "small muted" }, "evidence: ", c.evidence_refs.map((r) => h("span", { class: "mono", title: cited.has(r) ? cited.get(r).text : r }, r + " ")))))) : null,
        ans.missing_evidence.length ? h("div", { id: "ai-missing" }, h("h3", {}, "Missing evidence"), h("ul", { class: "reasons" }, ans.missing_evidence.map((m) => h("li", {}, m)))) : null,
        ans.safe_actions.length ? h("div", { id: "ai-actions" }, h("h3", {}, "Suggested safe actions (NOT executed)"), h("ul", { class: "list" }, ans.safe_actions.map((x) => h("li", {}, h("span", { class: "mono" }, x.action_type + " " + JSON.stringify(x.parameters)), h("div", { class: "small muted" }, x.requires))))) : null,
        ans.rejected_claims.length ? h("div", { class: "callout bad", id: "ai-rejected" }, `${ans.rejected_claims.length} unsupported claim(s) were rejected by the evidence guard.`) : null) : null];
  }
  function aiCard() { return card("Investigator", null, h("div", { id: "ai-host" }, aiInner())); }

  function similarCard() {
    const sm = st.data.similar, W = { suspect: "suspect", dependency_edges: "dependency edges", metrics: "metrics", affected_services: "affected services", propagation_order: "propagation order" };
    return card("Similar past incidents", sm.matches.length,
      sm.matches.length ? h("ul", { class: "list", id: "similar-list" }, sm.matches.map((m) => h("li", { "data-incident": m.incident_id },
        h("div", { class: "row" }, h("a", { href: "#/incident/" + m.incident_id }, m.title), pill("similarity " + num(m.score), ""), pill(m.outcome.resolved ? "resolved" : m.outcome.status, m.outcome.resolved ? "ok" : ""),
          h("span", { class: "muted small" }, fmtTime(m.detected_at))),
        h("div", { class: "small" }, h("strong", {}, "Why similar: "), m.reasons.join(" · ")),
        h("div", { class: "small muted" }, Object.entries(m.components).map(([k, v]) => `${W[k]} ${Math.round(v * 100)}%`).join(" · ")),
        h("div", { class: "small muted" }, `Outcome: recovery verified = ${m.outcome.recovery_verified}` + (m.outcome.duration_minutes !== null ? `, duration ${m.outcome.duration_minutes} min` : "") +
          (m.outcome.actions.length ? "; actions: " + m.outcome.actions.map((a) => `${a.action_type} [${a.status}]`).join(", ") : "; no actions recorded"))))) :
        empty(`No past incident reaches the similarity threshold (${sm.min_score}); ${sm.candidates_considered} other incident(s) compared. Unrelated incidents are not shown.`));
  }

  function contextCard() {
    const d = derived();
    return card("Scenario & correlation", null,
      h("h3", {}, "Scenario"),
      st.data.runs.length || d.simulated.length ? h("div", { id: "scenario-info" },
        st.data.runs.map((r) => {
          const sc = st.data.scenarioIndex[r.scenario_id] || {}, rec = r.result && r.result.recovery, ev = r.result && r.result.evaluation;
          return h("div", { class: "rb-item", "data-run": r.run_id },
            h("div", { class: "row" }, h("strong", {}, sc.name || r.scenario_id), pill(r.execution_mode.toUpperCase(), "simulated"), pill(r.status, r.status === "COMPLETED" ? "ok" : (r.status === "ACTIVE" ? "info" : "bad"))),
            h("div", { class: "muted small" }, [sc.category, sc.injector_type, sc.classification].filter(Boolean).join(" · ")),
            sc.description ? h("div", { class: "small" }, sc.description) : null,
            h("div", { class: "muted small" }, "run ", h("span", { class: "mono" }, short(r.run_id)), ` started by ${r.requested_by} at ${fmtTime(r.started_at)}; injection expires ${fmtTime(r.expires_at)}`),
            rec ? h("div", { class: "small" }, `Scenario-level recovery check: ${rec.state}`, ev ? ` · judged ${ev.verdict}` : "", h("span", { class: "muted" }, " (does not change this incident's status)")) : h("div", { class: "muted small" }, "Recovery has not been run for this scenario run."));
        }),
        d.simulated.length ? h("div", {}, pill("simulated", "simulated"), ` ${d.simulated.length} evidence item(s) are SIMULATED (injected by a scenario), not physically observed.`) : null)
        : h("div", { class: "empty" }, "No scenario is linked to this incident; everything shown is from live observation."),
      h("h3", {}, "Correlation"), d.corr ? h("div", { class: "small" }, `${d.corr.alert_count_raw} raw alert(s) grouped into ${d.corr.alert_count_grouped} incident; correlation confidence ${pct(d.corr.confidence)}; topology ${d.corr.topology_stale ? "STALE" : "fresh"}${d.corr.topology_available ? "" : " / unavailable"}.`)
        : h("div", { class: "empty" }, "No correlation result recorded (manually created incident)."));
  }


  // ------------------------------------------------------------------ runbook + actions (Stage 13)
  const STATUS_CLASS = { SUCCEEDED: "ok", FAILED: "bad", REJECTED: "bad", EXPIRED: "bad", EXECUTING: "info", APPROVED: "info", PENDING_APPROVAL: "" };
  const riskPill = (r) => pill("risk " + r, r === "high" ? "HIGH" : (r === "medium" ? "MEDIUM" : "LOW"));
  function runbookCard() {
    const { runbook } = st.data;
    return card("Runbook guidance", runbook.runbooks.length, h("div", { id: "runbook" },
      h("div", { class: "muted small" }, runbook.primary_suspect ? `Matched on suspect ${runbook.primary_suspect}${runbook.suspect_kind ? " (" + runbook.suspect_kind + ")" : ""}` : "No primary suspect yet",
        runbook.anomalous_metrics.length ? "; anomalous metrics: " + runbook.anomalous_metrics.join(", ") : "", "."),
      runbook.runbooks.map((b) => h("div", { class: "rb-item", "data-runbook": b.runbook_id },
        h("strong", {}, b.title), h("div", { class: "muted small" }, "why: " + b.match_reasons.join("; ")),
        h("ol", { class: "reasons" }, b.steps.map((step) => {
          const a = step.suggested_action;
          return h("li", { "data-step": step.step_id }, pill(step.kind, step.kind === "verify" ? "ok" : "info"), " ", step.text,
            a ? h("div", { class: "row small" }, h("span", { class: "mono" }, a.action_type + (a.parameters ? " " + a.parameters.service_id : "")), a.risk_level ? riskPill(a.risk_level) : null,
              a.valid ? (a.open_action ? pill("already " + a.open_action.status.toLowerCase().replace(/_/g, " "), "info")
                : h("button", { class: "btn small", type: "button", "data-prefill": step.step_id, onclick: () => prefill(a) }, "Prefill request"))
                : pill("not available", "bad"), a.valid ? null : h("span", { class: "muted" }, a.problem)) : null);
        })))),
      h("div", { class: "muted small" }, runbook.note)));
  }
  function prefill(a) {
    const t = document.getElementById("act-type"); if (!t) return;
    t.value = a.action_type; t.dispatchEvent(new Event("change"));
    const tg = document.getElementById("act-target"); if (tg) tg.value = a.parameters.service_id;
    const g = document.getElementById("act-grace"); if (g && a.parameters.grace_seconds !== undefined) g.value = a.parameters.grace_seconds;
    const r = document.getElementById("act-reason"); if (r) { if (!r.value) r.value = "Runbook step suggested " + a.action_type; r.focus(); }
  }
  function actionsCard() {
    const { actions, catalog, me } = st.data;
    const canAsk = me.permissions.includes("action:request"), canApprove = me.permissions.includes("action:approve"), canRun = me.permissions.includes("action:execute");
    const now = Date.now() + (st.actionSkew || 0);
    const list = actions.length ? h("ul", { class: "list", id: "action-list" }, actions.map((a) => {
      const open = a.status === "PENDING_APPROVAL" || a.status === "APPROVED";
      const self = me.actor === a.requested_by;
      return h("li", { "data-action-id": a.action_id, "data-status": a.status },
        h("div", { class: "row" }, h("strong", { class: "mono" }, a.action_type), h("span", { class: "mono" }, a.parameters.service_id), riskPill(a.risk_level), pill(a.status.replace(/_/g, " "), STATUS_CLASS[a.status]),
          a.result ? pill(a.result.mode === "dry_run" ? "DRY RUN - nothing changed" : (a.result.effects_applied ? "applied" : "no change made"), a.result.mode === "dry_run" ? "predicted" : "") : null),
        h("div", { class: "small" }, a.reason),
        h("div", { class: "muted small" }, `requested by ${a.requested_by} at ${fmtTime(a.requested_at)}`, a.approved_by ? `; approved by ${a.approved_by}` : "", a.rejected_by ? `; rejected by ${a.rejected_by}: ${a.rejection_reason}` : "",
          a.executed_by ? `; run by ${a.executed_by}` : ""),
        open ? h("div", { class: "muted small" }, `Expires ${fmtTime(a.expires_at)} (`, h("span", { class: "act-remain", "data-expires": a.expires_at }, fmtSeconds((new Date(a.expires_at).getTime() - now) / 1000)), " left). After that it can never run.") : null,
        a.result ? h("div", { class: "small" }, a.result.summary, a.result.error ? h("div", { class: "callout bad" }, "Error: " + a.result.error) : null,
          h("div", { class: "muted small" }, "An action result is NOT recovery. Recovery needs objective verification evidence.")) : null,
        h("div", { class: "row" },
          a.status === "PENDING_APPROVAL" && canApprove ? [h("button", { class: "btn small primary", type: "button", "data-approve": a.action_id, disabled: self, title: self ? "You requested this; a different admin must approve." : null,
            onclick: () => act(() => api.approveAction(a.action_id), "Action approved") }, "Approve"),
            h("button", { class: "btn small danger", type: "button", "data-reject": a.action_id, onclick: async () => { const v = await modal("Reject action", [{ name: "reason", label: "Reason", type: "textarea", required: true }], "Reject"); if (v) act(() => api.rejectAction(a.action_id, { reason: v.reason }), "Action rejected"); } }, "Reject")] : null,
          a.status === "PENDING_APPROVAL" && !canApprove ? h("span", { class: "muted small" }, "Waiting for an admin (other than the requester) to approve.") : null,
          a.status === "APPROVED" && canRun ? h("button", { class: "btn small primary", type: "button", "data-execute": a.action_id, onclick: () => act(() => api.executeAction(a.action_id), "Action executed - see the result") }, catalog.execution_mode === "dry_run" ? "Execute (dry run)" : "Execute") : null));
    })) : empty("No actions requested for this incident.");
    const type = h("select", { id: "act-type", "aria-label": "Action type" }, catalog.actions.map((c) => h("option", { value: c.action_type }, `${c.action_type} - ${c.title}`)));
    const target = h("select", { id: "act-target", "aria-label": "Target service" });
    const grace = h("input", { id: "act-grace", type: "number", "aria-label": "Grace seconds" });
    const reason = h("input", { id: "act-reason", placeholder: "Why is this needed? (required)", maxlength: 500, "aria-label": "Reason" });
    const info = h("div", { class: "muted small", id: "act-info" });
    const graceWrap = h("label", { class: "small" }, "grace seconds ", grace);
    function sync() {
      const c = catalog.actions.find((x) => x.action_type === type.value), keep = target.value;
      clear(target); for (const t of c.targets) target.append(h("option", { value: t }, t)); if (c.targets.includes(keep)) target.value = keep;
      const gp = c.parameters_schema.properties.grace_seconds;
      graceWrap.hidden = !gp; if (gp) { grace.min = gp.minimum; grace.max = gp.maximum; if (!grace.value || +grace.value > gp.maximum) grace.value = gp.default; }
      clear(info); info.append(`${c.description} Risk: ${c.risk_level}. Approval: ${c.approval}. Reversible: ${c.reversible ? "yes" : "no - " + c.reversal}. Times out after ${c.execution_timeout_seconds}s; the request expires after ${Math.round(c.approval_ttl_seconds / 60)} min.`);
    }
    type.addEventListener("change", sync); sync();
    const form = h("form", { id: "action-form", class: "row", onsubmit: (e) => { e.preventDefault(); if (!reason.value.trim()) return;
      const params = { service_id: target.value }; if (!graceWrap.hidden) params.grace_seconds = Number(grace.value);
      act(() => api.requestAction(incidentId, { action_type: type.value, parameters: params, reason: reason.value.trim() }), "Action requested"); } },
      type, target, graceWrap, reason, h("button", { class: "btn primary", type: "submit", disabled: !canAsk, title: canAsk ? null : "Your role cannot request actions." }, "Request action"));
    return card("Actions", actions.length,
      h("div", { class: "callout", id: "actions-mode" }, catalog.execution_mode === "dry_run"
        ? "Execution mode: DRY RUN. Approved mutating actions are recorded but NOT run; nothing on the system is changed."
        : "Execution mode: LIVE. Approved actions run against the real environment."),
      list, canAsk || canApprove ? [h("h3", {}, "Request an allowlisted action"), form, info] : h("div", { class: "muted small" }, "Read-only role: you can follow actions but not request them."));
  }

  function auditCard() {
    const { audit } = st.data;
    return card("Audit trail", audit.length, h("div", { class: "scroll table-wrap" }, audit.length ? h("table", { id: "audit" }, h("thead", {}, h("tr", {}, ["Time", "Actor", "Action", "Result", "Details"].map((c) => h("th", { scope: "col" }, c)))),
      h("tbody", {}, audit.map((a) => h("tr", {}, h("td", { class: "small" }, fmtTime(a.created_at)), h("td", {}, a.actor), h("td", { class: "mono small" }, a.action), h("td", {}, pill(a.result, a.result === "OK" ? "ok" : "bad")),
        h("td", { class: "small" }, a.details ? h("details", {}, h("summary", {}, "details"), h("pre", { class: "code" }, pretty(a.details))) : "-"))))) : empty("No audit rows.")));
  }

  // A live update redraws the page; it must NOT destroy what the user is typing, the focused field, open <details> or scroll positions.
  function captureUi() {
    const fields = {}; for (const f of root.querySelectorAll("input[id], textarea[id], select[id]")) fields[f.id] = { v: f.value, s: f.selectionStart, e: f.selectionEnd };
    const act = document.activeElement && root.contains(document.activeElement) ? document.activeElement.id : null;
    const open = [...root.querySelectorAll("details")].map((d) => d.open);
    const scroll = [...root.querySelectorAll(".scroll")].map((d) => d.scrollTop);
    return { fields, act, open, scroll, y: window.scrollY };
  }
  function restoreUi(u) {
    for (const [id, f] of Object.entries(u.fields)) { const el = document.getElementById(id); if (el && f.v) { el.value = f.v; if (el.tagName === "SELECT" && el.id === "act-type") el.dispatchEvent(new Event("change")); try { el.setSelectionRange(f.s, f.e); } catch (e) { /* not a text field */ } } }
    [...root.querySelectorAll("details")].forEach((d, i) => { if (u.open[i]) d.open = true; });
    [...root.querySelectorAll(".scroll")].forEach((d, i) => { if (u.scroll[i]) d.scrollTop = u.scroll[i]; });
    if (u.act) { const el = document.getElementById(u.act); if (el) el.focus(); }
    window.scrollTo(0, u.y);
  }
  function draw() {
    const ui = captureUi();
    clear(root);
    root.append(h("p", {}, h("a", { href: "#/incidents" }, "← All incidents")), header(), h("div", { class: "grid" }, summary(),
      h("div", { class: "grid cols-2" }, priorityCard(), impactCard()),
      h("div", { class: "grid cols-2" }, hypothesesCard(), graphCard()),
      h("div", { class: "grid cols-2" }, evidenceCard(), timelineCard()),
      h("div", { class: "grid cols-2" }, tasksCard(), commentsCard()),
      h("div", { class: "grid cols-2" }, runbookCard(), actionsCard()),
      h("div", { class: "grid cols-2" }, recoveryCard(), contextCard()),
      similarCard(), aiCard(), replayP.card(), pmP.card(), auditCard()));
    for (const s of root.querySelectorAll(".bar > span[data-w]")) s.style.width = s.getAttribute("data-w") + "%";   // CSSOM (CSP forbids inline style attributes)
    restoreUi(ui);
    tickCountdown(); setLive(st.liveState || "connecting");
    document.title = `${st.data.inc.priority} - ${st.data.inc.title} - Incident Room`;
  }

  await refresh();
  st.live = connectLive({ path: "/ws/incidents/" + encodeURIComponent(incidentId), getCursor: () => st.lastSeq,
    onEvent: (e) => { scheduleRefresh(); }, onState: setLive,
    onResync: async () => { await fetchAll(); draw(); return st.lastSeq; } });
  st.ticker = setInterval(tickCountdown, 1000);
  st.poller = setInterval(poll, 5000);
  return () => { st.alive = false; replayP.stop(); clearInterval(st.ticker); clearInterval(st.poller); clearTimeout(refreshTimer); if (st.live) st.live.close(); };
}
