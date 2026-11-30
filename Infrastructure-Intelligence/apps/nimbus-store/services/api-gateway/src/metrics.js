'use strict';
const fs = require('fs');
const os = require('os');

function escapeLabel(value) {
  return String(value).replace(/\\/g, '\\\\').replace(/\n/g, '\\n').replace(/"/g, '\\"');
}
function readNumber(path) {
  try {
    const value = fs.readFileSync(path, 'utf8').trim();
    if (value === 'max') return null;
    const parsed = Number(value);
    return Number.isFinite(parsed) ? parsed : null;
  } catch (_) { return null; }
}
function createMetrics(serviceId, windowSize = 100) {
  const recent = [];
  let previousCpuUsage = null;
  let previousCpuTime = null;
  const cgroupRoot = process.env.II_CGROUP_ROOT || '/sys/fs/cgroup';
  const containerCpuPercent = () => {
    try {
      const stat = fs.readFileSync(`${cgroupRoot}/cpu.stat`, 'utf8');
      const usageLine = stat.split(/\r?\n/).find(line => line.startsWith('usage_usec '));
      const usage = usageLine ? Number(usageLine.split(/\s+/)[1]) : NaN;
      const [quotaText, periodText] = fs.readFileSync(`${cgroupRoot}/cpu.max`, 'utf8').trim().split(/\s+/);
      const period = Number(periodText);
      const capacity = quotaText === 'max' ? (os.cpus().length || 1) : Number(quotaText) / period;
      const now = process.hrtime.bigint();
      if (!Number.isFinite(usage) || !Number.isFinite(capacity) || capacity <= 0 || !period) return null;
      if (previousCpuUsage === null || previousCpuTime === null) { previousCpuUsage = usage; previousCpuTime = now; return null; }
      const wallUsec = Number(now - previousCpuTime) / 1000;
      const deltaUsec = Math.max(0, usage - previousCpuUsage);
      previousCpuUsage = usage; previousCpuTime = now;
      if (wallUsec <= 0) return null;
      return Math.max(0, Math.min(100, (deltaUsec / wallUsec / capacity) * 100));
    } catch (_) { return null; }
  };
  const containerMemoryPercent = () => {
    const current = readNumber(`${cgroupRoot}/memory.current`);
    const limit = readNumber(`${cgroupRoot}/memory.max`);
    if (current === null || limit === null || limit <= 0) return null;
    return Math.max(0, Math.min(100, current / limit * 100));
  };
  const middleware = (req, res, next) => {
    if (req.path === '/metrics' || req.path.startsWith('/__faults/')) return next();
    const started = process.hrtime.bigint();
    let recorded = false;
    const record = (statusCode, connectionError = false) => {
      if (recorded) return;
      recorded = true;
      const durationMs = Number(process.hrtime.bigint() - started) / 1e6;
      recent.push({ durationMs, statusCode, failed: connectionError || statusCode >= 500, connectionError });
      if (recent.length > windowSize) recent.shift();
    };
    res.once('finish', () => record(res.statusCode, false));
    res.once('close', () => { if (!res.writableFinished) record(res.statusCode || 0, true); });
    next();
  };
  const render = () => {
    const count = recent.length;
    const average = count ? recent.reduce((sum, item) => sum + item.durationMs, 0) / count : 0;
    const failures = recent.reduce((sum, item) => sum + (item.failed ? 1 : 0), 0);
    const fivexx = recent.reduce((sum, item) => sum + (item.statusCode >= 500 ? 1 : 0), 0);
    const connectionErrors = recent.reduce((sum, item) => sum + (item.connectionError ? 1 : 0), 0);
    const label = `service_id="${escapeLabel(serviceId)}"`;
    const lines = [
      '# HELP ii_app_request_latency_ms Mean HTTP response latency over the most recent 100 completed/failed requests.',
      '# TYPE ii_app_request_latency_ms gauge',
      `ii_app_request_latency_ms{${label}} ${average}`,
      '# HELP ii_app_error_rate_ratio Fraction of recent completed requests returning HTTP 5xx.',
      '# TYPE ii_app_error_rate_ratio gauge',
      `ii_app_error_rate_ratio{${label}} ${count ? fivexx / count : 0}`,
      '# HELP ii_app_request_failure_rate_ratio Fraction of recent requests ending in 5xx or a dropped connection.',
      '# TYPE ii_app_request_failure_rate_ratio gauge',
      `ii_app_request_failure_rate_ratio{${label}} ${count ? failures / count : 0}`,
      '# HELP ii_app_connection_error_rate_ratio Fraction of recent requests terminated before an HTTP response completed.',
      '# TYPE ii_app_connection_error_rate_ratio gauge',
      `ii_app_connection_error_rate_ratio{${label}} ${count ? connectionErrors / count : 0}`,
      '# HELP ii_app_requests_total Number of recent requests in the rolling window.',
      '# TYPE ii_app_requests_total gauge',
      `ii_app_requests_total{${label}} ${count}`,
    ];
    const cpu = containerCpuPercent();
    const memory = containerMemoryPercent();
    if (cpu !== null) { lines.push('# HELP ii_app_cpu_percent Container CPU utilization relative to its cgroup CPU quota.'); lines.push('# TYPE ii_app_cpu_percent gauge'); lines.push(`ii_app_cpu_percent{${label}} ${cpu}`); }
    if (memory !== null) { lines.push('# HELP ii_app_memory_percent Container memory usage relative to its cgroup memory limit.'); lines.push('# TYPE ii_app_memory_percent gauge'); lines.push(`ii_app_memory_percent{${label}} ${memory}`); }
    lines.push('');
    return lines.join('\n');
  };
  return { middleware, render };
}
module.exports = { createMetrics };
