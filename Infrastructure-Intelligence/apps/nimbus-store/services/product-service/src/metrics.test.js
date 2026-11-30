'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { EventEmitter } = require('node:events');
const { createMetrics } = require('./metrics');

function response(statusCode) {
  const res = new EventEmitter();
  res.statusCode = statusCode;
  res.writableFinished = false;
  return res;
}

test('metrics distinguish HTTP 5xx from reset connections and report aggregate failures', () => {
  const metrics = createMetrics('test-service');
  const completed = response(503);
  metrics.middleware({ path: '/business' }, completed, () => {
    completed.writableFinished = true;
    completed.emit('finish');
  });
  const reset = response(200);
  metrics.middleware({ path: '/business' }, reset, () => {
    reset.writableFinished = false;
    reset.emit('close');
  });
  const output = metrics.render();
  assert.match(output, /ii_app_error_rate_ratio\{service_id="test-service"\} 0\.5/);
  assert.match(output, /ii_app_request_failure_rate_ratio\{service_id="test-service"\} 1/);
  assert.match(output, /ii_app_connection_error_rate_ratio\{service_id="test-service"\} 0\.5/);
});

test('metrics endpoint and private fault-control endpoints are excluded from request windows', () => {
  const metrics = createMetrics('test-service');
  let called = false;
  metrics.middleware({ path: '/metrics' }, response(200), () => { called = true; });
  metrics.middleware({ path: '/__faults/status' }, response(200), () => { called = true; });
  assert.equal(called, true);
  assert.match(metrics.render(), /ii_app_requests_total\{service_id="test-service"\} 0/);
});
