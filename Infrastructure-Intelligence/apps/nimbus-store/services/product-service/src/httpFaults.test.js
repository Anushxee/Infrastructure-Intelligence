'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { createHttpFaults } = require('./httpFaults');

const TOKEN = 'test-token-that-is-long-enough-123456';
function fakeApp() {
  const routes = {};
  return { routes, post(path, ...handlers) { routes[`POST ${path}`] = handlers; }, get(path, ...handlers) { routes[`GET ${path}`] = handlers; } };
}
function response() {
  return { statusCode: 200, body: null, status(code) { this.statusCode = code; return this; }, json(body) { this.body = body; return this; } };
}
async function callRoute(handlers, req) {
  const res = response();
  let index = 0;
  const next = () => { index += 1; return handlers[index] ? handlers[index](req, res, next) : undefined; };
  await handlers[0](req, res, next);
  return res;
}

test('HTTP faults are hidden when disabled and middleware is inert', async () => {
  const faults = createHttpFaults('test', {});
  const app = fakeApp(); faults.register(app);
  const res = await callRoute(app.routes['POST /__faults/activate'], { headers: {}, body: { mode: 'latency', duration_seconds: 10 } });
  assert.equal(res.statusCode, 404);
  let nextCalled = false;
  await faults.middleware({ path: '/business' }, {}, () => { nextCalled = true; });
  assert.equal(nextCalled, true);
});

test('activation requires bearer token and enforces bounded duration', async () => {
  const faults = createHttpFaults('test', { II_HTTP_FAULTS_ENABLED: '1', II_HTTP_FAULT_TOKEN: TOKEN });
  const app = fakeApp(); faults.register(app);
  const route = app.routes['POST /__faults/activate'];
  let res = await callRoute(route, { headers: {}, body: { mode: 'latency', duration_seconds: 10 } });
  assert.equal(res.statusCode, 403);
  res = await callRoute(route, { headers: { authorization: `Bearer ${TOKEN}` }, body: { mode: 'latency', duration_seconds: 61, delay_ms: 500 } });
  assert.equal(res.statusCode, 400);
});

test('latency activation changes state and deactivate clears it', async () => {
  const faults = createHttpFaults('test', { II_HTTP_FAULTS_ENABLED: '1', II_HTTP_FAULT_TOKEN: TOKEN });
  const app = fakeApp(); faults.register(app);
  const req = { headers: { authorization: `Bearer ${TOKEN}` }, body: { mode: 'latency', duration_seconds: 10, delay_ms: 100 } };
  const res = await callRoute(app.routes['POST /__faults/activate'], req);
  assert.equal(res.statusCode, 200);
  assert.equal(faults.status().active, true);
  const stopped = await callRoute(app.routes['POST /__faults/deactivate'], { headers: req.headers, body: {} });
  assert.equal(stopped.body.was_active, true);
  assert.equal(faults.status().active, false);
});

test('short token is rejected at startup when enabled', () => {
  assert.throws(() => createHttpFaults('test', { II_HTTP_FAULTS_ENABLED: '1', II_HTTP_FAULT_TOKEN: 'short' }), /at least 24/);
});

test('HTTP 5xx mode returns a controlled 503 while health remains bypassed', async () => {
  const faults = createHttpFaults('test', { II_HTTP_FAULTS_ENABLED: '1', II_HTTP_FAULT_TOKEN: TOKEN });
  const app = fakeApp(); faults.register(app);
  await callRoute(app.routes['POST /__faults/activate'], {
    headers: { authorization: `Bearer ${TOKEN}` }, body: { mode: 'http_5xx', duration_seconds: 10, error_rate: 0.5 },
  });
  let nextCalled = false;
  const res = response();
  const originalRandom = Math.random; Math.random = () => 0;
  await faults.middleware({ path: '/business' }, res, () => { nextCalled = true; });
  Math.random = originalRandom;
  assert.equal(res.statusCode, 503);
  assert.equal(nextCalled, false);
  let healthNext = false;
  await faults.middleware({ path: '/health' }, response(), () => { healthNext = true; });
  assert.equal(healthNext, true);
});

test('latency mode delays the next business request', async () => {
  const { performance } = require('node:perf_hooks');
  const faults = createHttpFaults('test', { II_HTTP_FAULTS_ENABLED: '1', II_HTTP_FAULT_TOKEN: TOKEN });
  const app = fakeApp(); faults.register(app);
  const headers = { authorization: `Bearer ${TOKEN}` };
  await callRoute(app.routes['POST /__faults/activate'], {
    headers, body: { mode: 'latency', duration_seconds: 10, delay_ms: 120 },
  });
  const started = performance.now();
  let nextCalled = false;
  await faults.middleware({ path: '/business' }, {}, () => { nextCalled = true; });
  assert.equal(nextCalled, true);
  assert.ok(performance.now() - started >= 100);
});


test('connection_error mode resets a real request socket at the configured rate', async () => {
  const faults = createHttpFaults('test', { II_HTTP_FAULTS_ENABLED: '1', II_HTTP_FAULT_TOKEN: TOKEN });
  const app = fakeApp(); faults.register(app);
  await callRoute(app.routes['POST /__faults/activate'], {
    headers: { authorization: `Bearer ${TOKEN}` }, body: { mode: 'connection_error', duration_seconds: 10, error_rate: 0.5 },
  });
  let destroyed = false, nextCalled = false;
  const originalRandom = Math.random; Math.random = () => 0;
  await faults.middleware({ path: '/business', socket: { destroy() { destroyed = true; } } }, response(), () => { nextCalled = true; });
  Math.random = originalRandom;
  assert.equal(destroyed, true);
  assert.equal(nextCalled, false);
  await callRoute(app.routes['POST /__faults/deactivate'], { headers: { authorization: `Bearer ${TOKEN}` }, body: {} });
});

test('cpu stress uses one bounded worker and manual stop terminates it', async () => {
  const faults = createHttpFaults('test', { II_HTTP_FAULTS_ENABLED: '1', II_HTTP_FAULT_TOKEN: TOKEN });
  const app = fakeApp(); faults.register(app);
  const headers = { authorization: `Bearer ${TOKEN}` };
  const started = await callRoute(app.routes['POST /__faults/activate'], {
    headers, body: { mode: 'cpu_stress', duration_seconds: 10 },
  });
  assert.equal(started.statusCode, 200);
  assert.equal(faults.status().mode, 'cpu_stress');
  const stopped = await callRoute(app.routes['POST /__faults/deactivate'], { headers, body: {} });
  assert.equal(stopped.body.was_active, true);
  assert.equal(faults.status().active, false);
});

test('a second concurrent fault cannot replace the active fault', async () => {
  const faults = createHttpFaults('test', { II_HTTP_FAULTS_ENABLED: '1', II_HTTP_FAULT_TOKEN: TOKEN });
  const app = fakeApp(); faults.register(app);
  const headers = { authorization: `Bearer ${TOKEN}` };
  await callRoute(app.routes['POST /__faults/activate'], { headers, body: { mode: 'latency', duration_seconds: 10, delay_ms: 100 } });
  const second = await callRoute(app.routes['POST /__faults/activate'], { headers, body: { mode: 'cpu_stress', duration_seconds: 10 } });
  assert.equal(second.statusCode, 409);
  await callRoute(app.routes['POST /__faults/deactivate'], { headers, body: {} });
});
