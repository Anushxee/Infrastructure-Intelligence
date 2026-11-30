// Thin client for the Incident Platform API. Auth = bearer token from Settings (sessionStorage by default; localStorage only if the user opts in).
import { uuid } from "./util.js";
const TOKEN_KEY = "ii.token";

export class ApiError extends Error {
  constructor(status, code, message, details) { super(message); this.status = status; this.code = code; this.details = details; }
}
export function getToken() {
  try { return sessionStorage.getItem(TOKEN_KEY) || localStorage.getItem(TOKEN_KEY) || ""; } catch (e) { return ""; }
}
export function setToken(token, remember) {
  try {
    sessionStorage.removeItem(TOKEN_KEY); localStorage.removeItem(TOKEN_KEY);
    if (token) (remember ? localStorage : sessionStorage).setItem(TOKEN_KEY, token);
  } catch (e) { /* blocked storage: token only lives for this page */ memoryToken = token; }
}
let memoryToken = "";

async function request(method, path, body, opts = {}) {
  const headers = { Accept: "application/json" };
  const token = getToken() || memoryToken;
  if (token) headers.Authorization = "Bearer " + token;
  if (body !== undefined) headers["Content-Type"] = "application/json";
  if (opts.idempotent) headers["Idempotency-Key"] = opts.key || uuid();
  let res;
  try { res = await fetch(path, { method, headers, body: body === undefined ? undefined : JSON.stringify(body) }); }
  catch (e) { throw new ApiError(0, "NETWORK", "Cannot reach the platform API (" + e.message + ")"); }
  let data = null;
  try { data = await res.json(); } catch (e) { /* non-JSON error body */ }
  if (!res.ok) {
    const err = (data && data.error) || {};
    throw new ApiError(res.status, err.code || "HTTP_" + res.status, err.message || res.statusText, err.details);
  }
  return data;
}
export const get = (p) => request("GET", p);
export const post = (p, b, key) => request("POST", p, b, { idempotent: true, key });
export const patch = (p, b) => request("PATCH", p, b, { idempotent: true });

const inc = (id) => "/api/incidents/" + encodeURIComponent(id);
export const api = {
  health: () => get("/health"),
  machine: () => get("/api/meta/state-machine"),
  me: () => get("/api/meta/me"),
  actionCatalog: () => get("/api/actions/catalog"),
  scenarios: () => get("/api/scenarios"),
  scenario: (sid) => get("/api/scenarios/" + encodeURIComponent(sid)),
  runs: (q = {}) => get("/api/scenario-runs?" + new URLSearchParams(Object.entries(q).filter(([, v]) => v)).toString()),
  run: (rid) => get("/api/scenario-runs/" + encodeURIComponent(rid)),
  // The browser sends a scenario id + bounded numeric overrides + a reason. There is no command field anywhere.
  startRun: (sid, body) => post("/api/scenarios/" + encodeURIComponent(sid) + "/runs", body),
  recoverRun: (rid) => post("/api/scenario-runs/" + encodeURIComponent(rid) + "/recover"),
  topology: () => get("/api/topology"),
  dashboard: () => get("/api/dashboard"),
  telemetry: (q = {}) => get("/api/telemetry/metrics?" + new URLSearchParams(Object.entries(q).filter(([, v]) => v !== undefined && v !== null && v !== "")).toString()),
  detectionStatus: () => get("/api/detection/status"),
  mlStatus: () => get("/api/ml/isolation-forest/status"),
  mlTrain: () => post("/api/ml/isolation-forest/train", {}),
  mlDetect: () => post("/api/ml/isolation-forest/detect", {}),
  mlAnalyze: () => post("/api/ml/isolation-forest/analyze", {}),
  mlBaselines: () => get("/api/ml/baselines"),
  mlApproveBaseline: (body) => post("/api/ml/baselines", body),
  mlRevokeBaseline: (id) => post("/api/ml/baselines/" + encodeURIComponent(id) + "/revoke"),
  mlGroundTruth: () => get("/api/ml/ground-truth"),
  mlApproveControl: (body) => post("/api/ml/ground-truth/controls", body),
  mlEvaluateGroundTruth: () => post("/api/ml/ground-truth/evaluate", {}),
  faultStatus: () => get("/api/fault-injection/status"),
  faultStart: (body) => post("/api/fault-injection/start", body),
  faultStop: (body) => post("/api/fault-injection/stop", body),
  scenarioRuns: (incidentId) => get("/api/scenario-runs?incident_id=" + encodeURIComponent(incidentId)),
  list: (q = {}) => get("/api/incidents?" + new URLSearchParams(Object.entries(q).filter(([, v]) => v)).toString()),
  incident: (id) => get(inc(id)),
  timeline: (id, after = 0) => get(inc(id) + "/timeline?limit=1000&after_sequence=" + after),
  evidence: (id) => get(inc(id) + "/evidence"),
  hypotheses: (id) => get(inc(id) + "/hypotheses"),
  impact: (id) => get(inc(id) + "/impact"),
  recovery: (id) => get(inc(id) + "/recovery"),
  replay: (id) => get(inc(id) + "/replay"),
  similar: (id) => get(inc(id) + "/similar"),
  investigatorQuestions: () => get("/api/investigator/questions"),
  investigate: (id, question) => post(inc(id) + "/investigate", { question }),
  postmortem: (id) => get(inc(id) + "/postmortem"),
  evalSummary: () => get("/api/evaluations/summary"),
  evalList: () => get("/api/evaluations"),
  handoff: (hours) => get("/api/handoff?window_hours=" + (hours || 12)),
  anomalies: (id) => get(inc(id) + "/anomalies"),
  tasks: (id) => get(inc(id) + "/tasks"),
  comments: (id) => get(inc(id) + "/comments"),
  audit: (id) => get(inc(id) + "/audit"),
  changeStatus: (id, body) => patch(inc(id) + "/status", body),
  addTask: (id, body) => post(inc(id) + "/tasks", body),
  updateTask: (taskId, body) => patch("/api/tasks/" + encodeURIComponent(taskId), body),
  addComment: (id, body) => post(inc(id) + "/comments", body),
  actions: (id) => get(inc(id) + "/actions"),
  runbook: (id) => get(inc(id) + "/runbook"),
  // The browser sends an allowlisted action_type + parameters + reason. There is no command field anywhere; approve/execute carry no body.
  requestAction: (id, body) => post(inc(id) + "/actions", body),
  approveAction: (aid) => post("/api/actions/" + encodeURIComponent(aid) + "/approve"),
  rejectAction: (aid, body) => post("/api/actions/" + encodeURIComponent(aid) + "/reject", body),
  executeAction: (aid) => post("/api/actions/" + encodeURIComponent(aid) + "/execute"),
};
