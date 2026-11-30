# Real controlled fault injection

## Scope and safety boundary

This feature performs **real faults inside the three local Nimbus Store application containers**. It is not a scenario signal simulation. The allowlist is fixed to `ii-product-service`, `ii-order-service`, and `ii-api-gateway`; the API never accepts a URL, container ID, shell command, or arbitrary Docker operation from the browser. It does not target PostgreSQL, Redis, TaskFlow, or the Incident Platform itself.

The feature is opt-in and blocked when `II_FAULT_INJECTION_ENV=production`. It requires an explicit admin permission, an explicit browser acknowledgement, a separate 32+ character controller secret, a healthy target, and a bounded 10–60 second duration. Only one fault may be active per target. Only one experiment may be active across the allowlist at a time. Each service expires the fault itself and terminates CPU workers on expiry or manual stop. The API also offers an explicit stop control. The generated exercise traffic consists only of read-only GET requests (`/products`, `/orders`, or `/api/products`) at approximately two requests per second; it does not create orders, change stock, or write business data.

These controls are intended for an isolated development or staging environment. They do not make fault injection safe for production traffic. Do not enable this feature against production systems.

## Fault modes

- `latency`: adds a bounded delay (100–2,000 ms) to business requests.
- `http_5xx`: returns controlled HTTP 503 responses for a bounded fraction (up to 50%) of business requests.
- `connection_error`: deliberately closes a bounded fraction (up to 50%) of business request sockets before a response completes.
- `cpu_stress`: starts one CPU-bound worker thread in the selected container; the worker is forcibly terminated at the deadline or on manual stop.

Health, metrics, and private control endpoints bypass the fault middleware so that the service can still be observed and recovered.

## Telemetry and response pipeline

The Prometheus bridge scrapes the actual Nimbus container metrics every five seconds. It records request latency, aggregate error rate, HTTP 5xx rate, connection-error rate, cgroup CPU utilization, and cgroup memory utilization as `application` telemetry. The existing live detector consumes observed telemetry and may create an incident after its configured baseline and consecutive-breach rules are satisfied. The live RCA worker then correlates observed anomalies and emits evidence-grounded RCA. Isolation Forest is a separate unsupervised analysis path: train it before the experiment, then run inference after new observed telemetry has arrived. No simulated scenario telemetry is added to its training data.

Incident creation is conditional on real telemetry crossing the configured live detector thresholds and confirmation rules. A fault run is not itself proof that an anomaly or incident was detected. The UI must show pending/no-detection states honestly.

## Enable on a local development stack

1. Back up and update `.env` with the opt-in helper:
   `python3 scripts/setup/configure_fault_injection.py`
2. Rebuild/restart the stack with `make stack-up` (no volume removal or database reset).
3. Open `/ui/#/faults`, confirm the three target controllers report available, and run a short controlled experiment.
4. Observe telemetry in Monitoring, run Isolation Forest inference in ML Detection, and inspect any incident/RCA in Incidents.

## API

- `GET /api/fault-injection/status` — authenticated status for allowlisted targets.
- `POST /api/fault-injection/start` — admin-only; fixed target/mode schema, duration 10–60s, explicit impact acknowledgement and reason.
- `POST /api/fault-injection/stop` — admin-only; stops the selected target's active fault.

The controller endpoints on Nimbus services require the separate `II_HTTP_FAULT_TOKEN` bearer secret. The default Compose ports bind to loopback; the endpoints are not exposed as browser-facing control actions. Do not publish these service ports to an untrusted network.
