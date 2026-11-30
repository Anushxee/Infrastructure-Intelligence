'use strict';

const crypto = require('crypto');
const path = require('path');
const { Worker } = require('worker_threads');

const MIN_DURATION_SECONDS = 5;
const MAX_DURATION_SECONDS = 60;
const MAX_DELAY_MS = 2000;
const MAX_ERROR_RATE = 1.0;

function createHttpFaults(serviceId, env = process.env) {
  const enabled = env.II_HTTP_FAULTS_ENABLED === '1';
  const token = env.II_HTTP_FAULT_TOKEN || '';
  if (enabled && token.length < 24) {
    throw new Error('II_HTTP_FAULT_TOKEN must contain at least 24 characters when HTTP fault injection is enabled');
  }
  let active = null;

  function authorized(req) {
    const supplied = String(req.headers.authorization || '').replace(/^Bearer\s+/i, '');
    const left = Buffer.from(supplied);
    const right = Buffer.from(token);
    return enabled && token.length >= 24 && left.length === right.length && crypto.timingSafeEqual(left, right);
  }

  async function stopActive(reason = 'operator') {
    const state = active;
    if (!state) return false;
    active = null;
    if (state.timer) clearTimeout(state.timer);
    if (state.worker) await state.worker.terminate().catch(() => {});
    console.warn(JSON.stringify({ event: 'controlled_real_fault_stopped', service: serviceId, mode: state.mode, reason }));
    return true;
  }

  function current() {
    if (active && Date.now() >= active.expiresAt) stopActive('expired');
    return active;
  }

  function control(req, res, next) {
    if (!enabled) return res.status(404).json({ error: 'HTTP fault injection is disabled' });
    if (!authorized(req)) return res.status(403).json({ error: 'forbidden' });
    return next();
  }

  function register(app) {
    app.post('/__faults/activate', control, (req, res) => {
      const body = req.body || {};
      const mode = body.mode;
      const duration = body.duration_seconds;
      const delay = body.delay_ms === undefined ? 750 : body.delay_ms;
      const rate = body.error_rate === undefined ? 0.25 : body.error_rate;
      if (!['latency', 'http_5xx', 'connection_error', 'cpu_stress'].includes(mode)) {
        return res.status(400).json({ error: 'mode must be latency, http_5xx, connection_error or cpu_stress' });
      }
      if (!Number.isInteger(duration) || duration < MIN_DURATION_SECONDS || duration > MAX_DURATION_SECONDS) {
        return res.status(400).json({ error: `duration_seconds must be ${MIN_DURATION_SECONDS}-${MAX_DURATION_SECONDS}` });
      }
      if (mode === 'latency' && (!Number.isInteger(delay) || delay < 100 || delay > MAX_DELAY_MS)) {
        return res.status(400).json({ error: `delay_ms must be 100-${MAX_DELAY_MS}` });
      }
      if (['http_5xx', 'connection_error'].includes(mode) && (typeof rate !== 'number' || !Number.isFinite(rate) || rate <= 0 || rate > MAX_ERROR_RATE)) {
        return res.status(400).json({ error: `error_rate must be greater than 0 and at most ${MAX_ERROR_RATE}` });
      }
      if (current()) return res.status(409).json({ error: 'a fault is already active on this service' });

      const expiresAt = Date.now() + duration * 1000;
      const state = { mode, delayMs: delay, errorRate: rate, expiresAt, worker: null, timer: null };
      if (mode === 'cpu_stress') {
        state.worker = new Worker(path.join(__dirname, 'faultCpuWorker.js'));
        state.worker.unref();
        state.worker.on('error', () => stopActive('cpu_worker_error'));
      }
      active = state;
      state.timer = setTimeout(() => stopActive('expired'), duration * 1000);
      state.timer.unref();
      console.warn(JSON.stringify({ event: 'controlled_real_fault_started', service: serviceId, mode, duration_seconds: duration }));
      return res.json({ ok: true, service: serviceId, mode, duration_seconds: duration,
        expires_at: new Date(expiresAt).toISOString(), execution_mode: 'physical_local_container' });
    });
    app.post('/__faults/deactivate', control, async (_req, res) => {
      const wasActive = await stopActive('operator');
      return res.json({ ok: true, service: serviceId, was_active: wasActive });
    });
    app.get('/__faults/status', control, (_req, res) => {
      const state = current();
      return res.json({ enabled, active: Boolean(state), mode: state ? state.mode : null,
        expires_at: state ? new Date(state.expiresAt).toISOString() : null });
    });
  }

  const middleware = async (req, res, next) => {
    if (req.path === '/health' || req.path === '/metrics' || req.path.startsWith('/__faults/')) return next();
    const state = current();
    if (!state) return next();
    if (state.mode === 'latency') {
      await new Promise(resolve => setTimeout(resolve, state.delayMs));
    } else if (state.mode === 'http_5xx' && Math.random() < state.errorRate) {
      return res.status(503).json({ error: 'controlled real fault injection', service: serviceId });
    } else if (state.mode === 'connection_error' && Math.random() < state.errorRate) {
      if (req.socket && typeof req.socket.destroy === 'function') req.socket.destroy();
      return;
    }
    // cpu_stress is generated by a bounded worker thread, independently of request traffic.
    return next();
  };

  return { middleware, register, status: () => ({ enabled, active: Boolean(current()), mode: current()?.mode || null }) };
}

module.exports = { createHttpFaults };
