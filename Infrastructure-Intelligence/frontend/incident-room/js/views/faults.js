import { api } from "../api.js";
import { h, clear, card, empty, pill, fmtTime } from "../util.js";

const TARGET_LABELS = {
  "ii-product-service": "Nimbus Product Service",
  "ii-order-service": "Nimbus Order Service",
  "ii-api-gateway": "Nimbus API Gateway",
  "taskflow-api-gateway": "TaskFlow API Gateway",
  "taskflow-auth-service": "TaskFlow Auth Service",
  "taskflow-task-service": "TaskFlow Task Service",
};
const MODE_LABELS = {
  latency: "Request latency increase",
  http_5xx: "HTTP 5xx errors",
  connection_error: "Connection resets",
  cpu_stress: "CPU stress (one bounded worker)",
};

export default async function view(main) {
  main.append(h("div", { class: "page-heading" }, h("div", {},
    h("div", { class: "eyebrow" }, "CONTROLLED RESILIENCE TESTING"),
    h("h1", {}, "Real Fault Injection"),
    h("p", { class: "muted" }, "Apply a short, real fault inside an allowlisted Nimbus Store container, observe actual application telemetry, then inspect detection and incident response."))));

  const warning = h("div", { class: "callout warn" },
    "This affects a real running service. Use only an isolated local development/staging stack. The exercise sends bounded read-only GET traffic; requests may be delayed, rejected, or disconnected. PostgreSQL, Redis, TaskFlow and the Incident Platform are not injection targets.");
  const statusHost = h("div", {});
  const formHost = h("section", { class: "card" });
  const telemetryHost = h("div", {});
  const responseHost = h("div", {});
  main.append(warning,
    h("div", { class: "callout info" }, "Recommended demo order: train Isolation Forest first, inject a 45-second CPU or latency fault, wait for the five-second telemetry scrapes, then run inference. The live detector needs a historical baseline and consecutive breaches; incident creation and RCA are evidence-driven and are not guaranteed by the fault action alone."),
    statusHost, formHost, telemetryHost, responseHost);

  const target = h("select", { "aria-label": "Fault injection target service" });
  const telemetryService = h("select", { "aria-label": "Telemetry service to inspect" });
  const mode = h("select", { "aria-label": "Fault mode" },
    ...Object.entries(MODE_LABELS).map(([value, label]) => h("option", { value }, label)));
  const duration = h("select", { "aria-label": "Fault duration" },
    ...[30, 45, 60].map(v => h("option", { value: String(v), selected: v === 45 }, `${v} seconds`)));
  const delay = h("select", { "aria-label": "Added request latency" },
    ...[250, 500, 750, 1000, 1500, 2000].map(v => h("option", { value: String(v), selected: v === 750 }, `${v} ms`)));
  const errorRate = h("select", { "aria-label": "Affected request fraction" },
    ...[{v:0.1,l:"10%"},{v:0.25,l:"25%"},{v:0.5,l:"50%"}].map(x => h("option", { value: String(x.v), selected: x.v === 0.5 }, x.l)));
  const reason = h("textarea", { rows: "2", maxlength: "300", placeholder: "Example: Validate detection and incident response during a controlled API latency fault." });
  const acknowledge = h("input", { type: "checkbox" });
  const start = h("button", { class: "btn primary", type: "button", disabled: true }, "Inject real fault");
  const refresh = h("button", { class: "btn", type: "button" }, "Refresh status");
  const stop = h("button", { class: "btn danger", type: "button", disabled: true }, "Stop active fault");
  const trainModel = h("button", { class: "btn", type: "button", disabled: true }, "Train / retrain Isolation Forest");
  const runDetection = h("button", { class: "btn", type: "button", disabled: true }, "Run Isolation Forest detection");
  const statusLine = h("span", { class: "muted small" }, "Checking fault controllers…");
  const modeDetails = h("div", { class: "grid cols-2" });
  const targetLabel = h("label", {}, "Real service", target);
  const modeLabel = h("label", {}, "Fault type", mode);
  const durationLabel = h("label", {}, "Automatic expiry", duration);
  const delayLabel = h("label", {}, "Added latency", delay);
  const rateLabel = h("label", {}, "Affected request fraction", errorRate);
  const reasonLabel = h("label", {}, "Experiment reason", reason);
  const confirmLabel = h("label", { class: "inline-check" }, acknowledge, "I understand this will affect real requests to the selected service.");
  formHost.append(h("h2", {}, "Start a controlled experiment"),
    h("p", { class: "muted small" }, "Targets are fixed to the three Nimbus Store application containers. No arbitrary URL, command, container ID, or destructive database operation is accepted."),
    h("div", { class: "grid cols-2" }, targetLabel, modeLabel, durationLabel, modeDetails, reasonLabel),
    confirmLabel, h("div", { class: "toolbar" }, start, stop, refresh, runDetection, statusLine));

  let currentStatus = null;
  let currentMe = null;
  let latestTelemetry = [];
  let latestIncidents = [];
  let latestDetection = null;
  let latestMl = null;
  let message = "";
  let selectedTarget = "ii-product-service";
  let selectedTelemetryService = "ii-product-service";

  function renderModeDetails() {
    clear(modeDetails);
    if (mode.value === "latency") modeDetails.append(delayLabel);
    if (["http_5xx", "connection_error"].includes(mode.value)) modeDetails.append(rateLabel);
    if (mode.value === "cpu_stress") modeDetails.append(h("p", { class: "muted small" }, "Starts one CPU-bound worker thread in the target container. The container's configured CPU quota remains in force; the worker is forcibly terminated at expiry or stop."));
  }
  function selectedTargetStatus() {
    return currentStatus?.targets?.find(x => x.target_id === target.value) || null;
  }
  function renderStatus() {
    clear(statusHost);
    if (!currentStatus) { statusHost.append(h("div", { class: "callout info" }, "Loading target status…")); return; }
    if (!currentStatus.enabled) {
      statusHost.append(h("div", { class: "callout warn" }, "Real fault injection is disabled. Run scripts/setup/configure_fault_injection.py in the project root, then rebuild the stack. No service can be affected while this switch is off."));
    }
    const items = currentStatus.targets || [];
    statusHost.append(card("Allowlisted target services", `${items.filter(x => x.available).length} / ${items.length} controllers ready`,
      h("div", { class: "table-wrap" }, h("table", {},
        h("thead", {}, h("tr", {}, ["Service", "Container", "Controller", "Active fault", "Mode / expiry"].map(x => h("th", {}, x)))),
        h("tbody", {}, ...items.map(x => h("tr", {},
          h("td", {}, x.name || TARGET_LABELS[x.target_id] || x.target_id),
          h("td", { class: "mono small" }, x.container || "—"),
          h("td", {}, pill(x.available ? "Ready" : x.state || "Unavailable", x.available ? "ok" : "bad")),
          h("td", {}, pill(x.active ? "ACTIVE" : "Idle", x.active ? "warn" : "info")),
          h("td", { class: "small" }, x.mode ? `${MODE_LABELS[x.mode] || x.mode} · ${fmtTime(x.expires_at)}` : x.detail || "—"))))))));
  }
  function serviceLabel(serviceId) {
    return TARGET_LABELS[serviceId] || serviceId;
  }
  function metricValue(value) {
    const n = Number(value);
    return Number.isFinite(n) ? (Number.isInteger(n) ? String(n) : String(Number(n.toPrecision(7)))) : String(value ?? "—");
  }
  function renderTelemetry() {
    clear(telemetryHost);
    const serviceId = telemetryService.value || selectedTelemetryService;
    const historyRows = latestTelemetry.filter(x => x.service_id === serviceId)
      .sort((a, b) => new Date(b.observed_at) - new Date(a.observed_at));
    const latestByMetric = new Map();
    for (const sample of historyRows) {
      if (!latestByMetric.has(sample.metric)) latestByMetric.set(sample.metric, []);
      const group = latestByMetric.get(sample.metric);
      if (group.length < 2) group.push(sample);
    }
    const latestRows = [...latestByMetric.entries()].map(([metric, samples]) => {
      const current = samples[0];
      const previous = samples[1] || null;
      let trend = "No previous sample";
      if (previous) {
        const delta = Number(current.value) - Number(previous.value);
        const tolerance = Math.max(Math.abs(Number(previous.value)) * 0.01, 0.0001);
        if (Math.abs(delta) <= tolerance) trend = "→ Stable";
        else if (delta > 0) trend = "↑ Increasing";
        else trend = "↓ Decreasing";
      }
      return { metric, current, previous, trend };
    });
    const uniqueMetricCount = latestRows.length;
    const observationCount = historyRows.length;
    const run = selectedTargetStatus()?.latest_run;
    const trafficCard = run && target.value === serviceId ? card("Experiment traffic", null,
      h("div", { class: "tiles" },
        h("div", { class: "tile" }, h("div", { class: "tile-v" }, String(run.traffic_sent ?? 0)), h("div", { class: "tile-l" }, "Read-only requests sent")),
        h("div", { class: "tile" }, h("div", { class: "tile-v" }, String(run.traffic_succeeded ?? 0)), h("div", { class: "tile-l" }, "Successful responses")),
        h("div", { class: "tile" }, h("div", { class: "tile-v" }, String(run.traffic_failed ?? 0)), h("div", { class: "tile-l" }, "Failed / interrupted"))),
      h("p", { class: "muted small" }, `${run.mode} · ${run.duration_seconds}s · ${run.status} · started ${fmtTime(run.started_at)}`)) : null;

    const latestTable = latestRows.length ? h("div", { class: "table-wrap" }, h("table", {},
      h("thead", {}, h("tr", {}, ["Metric", "Latest value", "Previous value", "Trend", "Unit", "Source", "Observed at"].map(x => h("th", {}, x)))),
      h("tbody", {}, ...latestRows.map(row => h("tr", {},
        h("td", {}, row.metric),
        h("td", { class: "mono" }, metricValue(row.current.value)),
        h("td", { class: "mono" }, row.previous ? metricValue(row.previous.value) : "—"),
        h("td", {}, pill(row.trend, "info")),
        h("td", {}, row.current.unit || "—"),
        h("td", {}, pill(row.current.source || "unknown", row.current.source === "application" ? "ok" : "info")),
        h("td", { class: "small" }, fmtTime(row.current.observed_at))))))) : empty("No persisted telemetry for this service has been loaded yet. Wait for the metrics scrape and refresh.");

    const historySection = h("details", { class: "telemetry-history" },
      h("summary", {}, `Telemetry History · ${observationCount} observations · ${uniqueMetricCount} unique metrics (up to 10,000 most recent loaded)`),
      h("p", { class: "muted small" }, "Historical samples are retained in PostgreSQL and shown here without deleting or rewriting them. This view is read-only."),
      historyRows.length ? h("div", { class: "table-wrap" }, h("table", {},
        h("thead", {}, h("tr", {}, ["Metric", "Value", "Unit", "Source", "Observed at", "Received at"].map(x => h("th", {}, x)))),
        h("tbody", {}, ...historyRows.map(x => h("tr", {},
          h("td", {}, x.metric), h("td", { class: "mono" }, metricValue(x.value)), h("td", {}, x.unit || "—"),
          h("td", {}, pill(x.source || "unknown", x.source === "application" ? "ok" : "info")),
          h("td", { class: "small" }, fmtTime(x.observed_at)), h("td", { class: "small" }, fmtTime(x.received_at))))))) : empty("No historical samples are currently loaded for this service."));

    telemetryHost.append(card("Latest telemetry", null,
      h("div", { class: "toolbar telemetry-toolbar" },
        h("label", {}, "Service identity", telemetryService),
        pill(serviceLabel(serviceId), "info")),
      h("div", { class: "tiles" },
        h("div", { class: "tile" }, h("div", { class: "tile-v" }, String(observationCount)), h("div", { class: "tile-l" }, "Observations loaded")),
        h("div", { class: "tile" }, h("div", { class: "tile-v" }, String(uniqueMetricCount)), h("div", { class: "tile-l" }, "Unique metrics"))),
      trafficCard, latestTable,
      h("p", { class: "muted small" }, `Service ID: ${serviceId}. Latest and previous values are derived from persisted samples; trend compares the two newest observations (within 1% is treated as stable).`),
      historySection));
  }
  function renderResponse() {
    clear(responseHost);
    const targetId = target.value;
    const episodes = (latestDetection?.active_episodes || []).filter(x => x.service_id === targetId);
    const incidents = latestIncidents.filter(x => (x.affected_services || []).includes(targetId));
    responseHost.append(h("div", { class: "grid cols-2" },
      card("Live detector", pill(latestDetection?.enabled ? "Enabled" : "Unavailable", latestDetection?.enabled ? "ok" : "warn"),
        h("p", { class: "small" }, `${episodes.length} active detector episode(s) for this target.`),
        h("p", { class: "muted small" }, `Last evaluated: ${fmtTime(latestDetection?.last_evaluated_at)} · interval ${latestDetection?.interval_seconds ?? "—"}s · live RCA ${latestDetection?.rca_enabled ? "enabled" : "disabled"}`),
        h("p", { class: "small" }, h("a", { href: "#/monitoring" }, "Open Monitoring"), " · ", h("a", { href: "#/ml" }, "Open ML Detection"), " · ", h("a", { href: "#/incidents" }, "Open Incidents")),
        episodes.length ? h("ul", {}, ...episodes.map(x => h("li", {}, `${x.metric} · ${x.last_status} · ${fmtTime(x.last_evaluated_at)}`))) : empty("No confirmed live anomaly episode for this service yet. The detector requires baseline data and consecutive breaches.")),
      card("Incident and RCA", incidents.length,
        incidents.length ? h("div", {}, ...incidents.slice(0, 5).map(i => h("p", {}, h("a", { href: "#/incident/" + i.incident_id }, `${i.title} · ${i.status} · ${i.priority}`)))) : empty("No incident is currently recorded for this service. Incident creation is conditional on the live detector confirming an observed anomaly; RCA follows asynchronously.")),
      card("Isolation Forest", pill(latestMl?.model_trained ? "Trained" : "Not trained", latestMl?.model_trained ? "ok" : "warn"),
        h("p", { class: "small" }, `${latestMl?.observed_samples ?? 0} observed samples · ${latestMl?.minimum_samples ?? 12} minimum per service/metric series`),
        h("p", { class: "muted small" }, `Validation: ${latestMl?.validation_status || "not evaluated"} · model version ${latestMl?.version_id || "—"}`),
        h("p", { class: "muted small" }, "Train before injecting a fault, then run inference after new observed samples arrive. Anomaly scores are not causal explanations."))));
    if (message) responseHost.append(h("div", { class: "callout info" }, message));
  }
  function renderControls() {
    const item = selectedTargetStatus();
    const admin = currentMe?.role === "admin";
    const anotherFaultActive = (currentStatus?.targets || []).some(x => x.active && x.target_id !== target.value);
    start.disabled = !(currentStatus?.enabled && item?.available && !item?.active && !anotherFaultActive && admin && acknowledge.checked && reason.value.trim().length >= 12);
    stop.disabled = !(admin && item?.active);
    trainModel.disabled = !latestMl?.available;
    runDetection.disabled = !latestMl?.model_trained;
    if (!admin) statusLine.textContent = "Admin role required to inject or stop a real fault.";
    else if (!currentStatus?.enabled) statusLine.textContent = "Fault injection disabled";
    else if (!item?.available) statusLine.textContent = "Selected target controller unavailable";
    else if (anotherFaultActive) statusLine.textContent = "Another target has an active experiment; only one is allowed at a time.";
    else statusLine.textContent = item?.active ? "A real fault is active on this service" : "Ready · admin-only · bounded · auto-expiring";
  }
  async function load() {
    refresh.disabled = true;
    try {
      const [s, me, telemetry, detection, ml, incidents] = await Promise.all([
        api.faultStatus(), api.me(), api.telemetry({ limit: 10000 }), api.detectionStatus(), api.mlStatus(), api.list({ limit: 100 }),
      ]);
      currentStatus = s; currentMe = me; latestTelemetry = telemetry.items || [];
      latestDetection = detection; latestMl = ml; latestIncidents = incidents.items || [];
      if (!currentStatus.targets.some(x => x.target_id === selectedTarget)) selectedTarget = currentStatus.targets[0]?.target_id || "ii-product-service";
      const old = target.value;
      target.replaceChildren(...currentStatus.targets.map(x => h("option", { value: x.target_id }, `${x.name || TARGET_LABELS[x.target_id]} · ${x.available ? "ready" : x.state || "unavailable"}`)));
      target.value = currentStatus.targets.some(x => x.target_id === old) ? old : selectedTarget;
      selectedTarget = target.value;
      const availableTelemetryServices = [...new Set(latestTelemetry.map(x => x.service_id).filter(Boolean))].sort();
      if (!availableTelemetryServices.includes(selectedTelemetryService)) selectedTelemetryService = availableTelemetryServices.includes(target.value) ? target.value : (availableTelemetryServices[0] || target.value);
      const oldTelemetryService = telemetryService.value;
      telemetryService.replaceChildren(...availableTelemetryServices.map(id => h("option", { value: id }, `${serviceLabel(id)} · ${id}`)));
      telemetryService.value = availableTelemetryServices.includes(oldTelemetryService) ? oldTelemetryService : selectedTelemetryService;
      selectedTelemetryService = telemetryService.value;
      renderStatus(); renderTelemetry(); renderResponse(); renderControls();
    } catch (e) {
      clear(statusHost); statusHost.append(h("div", { class: "callout bad" }, `${e.code || "ERROR"}: ${e.message}`));
      statusLine.textContent = "Could not load fault-injection status";
    } finally { refresh.disabled = false; }
  }

  async function startFault() {
    start.disabled = true; start.textContent = "Applying real fault…"; message = "";
    const payload = {
      target_id: target.value, mode: mode.value, duration_seconds: Number(duration.value),
      reason: reason.value.trim(), acknowledge_real_impact: acknowledge.checked,
    };
    if (mode.value === "latency") payload.delay_ms = Number(delay.value);
    if (["http_5xx", "connection_error"].includes(mode.value)) payload.error_rate = Number(errorRate.value);
    try {
      const result = await api.faultStart(payload);
      message = `Real ${MODE_LABELS[payload.mode]} fault started on ${TARGET_LABELS[payload.target_id]}. It expires automatically at ${fmtTime(result.run.expires_at)}. The controller and traffic worker are now active.`;
      await load();
    } catch (e) { message = `Fault was not started: ${e.code || "ERROR"}: ${e.message}`; await load(); }
    finally { start.textContent = "Inject real fault"; renderControls(); }
  }
  async function stopFault() {
    stop.disabled = true;
    try { await api.faultStop({ target_id: target.value, reason: "Stopped from Fault Lab by operator" }); message = "Stop command sent. The target controller terminates the fault worker and clears the active fault."; }
    catch (e) { message = `Stop failed: ${e.code || "ERROR"}: ${e.message}`; }
    await load();
  }
  async function train() {
    trainModel.disabled = true; trainModel.textContent = "Training model…";
    try {
      const result = await api.mlTrain();
      message = result.status === "trained"
        ? `Isolation Forest model ${result.version || "versioned artifact"} trained on ${result.training_observations} observed telemetry observations. Run the experiment, then score new observations.`
        : (result.message || "Model training did not complete; inspect ML Detection for readiness details.");
    } catch (e) { message = `Model training failed: ${e.code || "ERROR"}: ${e.message}`; }
    await load(); trainModel.textContent = "Train / retrain Isolation Forest"; renderResponse(); renderControls();
  }

  async function detect() {
    runDetection.disabled = true; runDetection.textContent = "Scoring observed telemetry…";
    try {
      const result = await api.mlDetect();
      const rows = result.results || [];
      const targetRows = rows.filter(x => x.service_id === target.value);
      const anomalyCount = targetRows.filter(x => x.classification === "Anomaly").length;
      message = `Isolation Forest inference completed: ${targetRows.length} observations scored for ${target.value}; ${anomalyCount} classified as anomalous. This is an unsupervised score, not a causal explanation.`;
    } catch (e) { message = `Isolation Forest inference failed: ${e.code || "ERROR"}: ${e.message}`; }
    await load(); runDetection.textContent = "Run Isolation Forest detection"; renderResponse(); renderControls();
  }

  target.addEventListener("change", () => { selectedTarget = target.value; renderResponse(); renderControls(); });
  telemetryService.addEventListener("change", () => { selectedTelemetryService = telemetryService.value; renderTelemetry(); });
  mode.addEventListener("change", () => { renderModeDetails(); renderControls(); });
  acknowledge.addEventListener("change", renderControls);
  reason.addEventListener("input", renderControls);
  start.addEventListener("click", startFault);
  stop.addEventListener("click", stopFault);
  refresh.addEventListener("click", load);
  trainModel.addEventListener("click", train);
  runDetection.addEventListener("click", detect);
  renderModeDetails();
  await load();
  const timer = setInterval(load, 5000);
  return () => clearInterval(timer);
}
