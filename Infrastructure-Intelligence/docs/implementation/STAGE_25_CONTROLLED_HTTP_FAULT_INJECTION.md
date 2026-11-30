# Stage 25 — controlled HTTP latency and error injection

## Scope

Added an opt-in application-layer fault injector to the three Nimbus Store services and the three TaskFlow services that already expose application request metrics. It complements (does not replace) the existing bounded CPU/memory container injector.

Supported modes:

- `latency`: add a fixed 100–2,000 ms delay to business requests.
- `http_5xx`: return controlled HTTP 503 responses at a configured probability (0 < rate <= 1).

Each activation lasts 5–20 seconds and expires automatically. `/health`, `/metrics`, and the control routes bypass injection so the operator can inspect and stop the fault. The control API is disabled by default, requires `II_HTTP_FAULTS_ENABLED=1` and a bearer token of at least 24 characters, and does not accept shell commands, paths, arbitrary status codes, or unbounded durations.

## Enable in a local demo environment

Set the same values in the shell before starting the two app Compose projects:

```bash
export II_HTTP_FAULTS_ENABLED=1
export II_HTTP_FAULT_TOKEN="replace-with-a-random-secret-of-at-least-24-characters"
```

Keep this token local. Do not commit it or paste it into issue reports. The default remains disabled when the variables are absent.

## Control examples

Nimbus Store gateway:

```bash
curl -sS -X POST http://127.0.0.1:8080/__faults/activate \
  -H "Authorization: Bearer $II_HTTP_FAULT_TOKEN" -H 'Content-Type: application/json' \
  -d '{"mode":"latency","duration_seconds":10,"delay_ms":700}'
curl -sS http://127.0.0.1:8080/__faults/status -H "Authorization: Bearer $II_HTTP_FAULT_TOKEN"
curl -sS -X POST http://127.0.0.1:8080/__faults/deactivate -H "Authorization: Bearer $II_HTTP_FAULT_TOKEN"
```

TaskFlow gateway (host port 8010):

```bash
curl -sS -X POST http://127.0.0.1:8010/__faults/activate \
  -H "Authorization: Bearer $II_HTTP_FAULT_TOKEN" -H 'Content-Type: application/json' \
  -d '{"mode":"http_5xx","duration_seconds":10,"error_rate":1.0}'
curl -sS http://127.0.0.1:8010/__faults/status -H "Authorization: Bearer $II_HTTP_FAULT_TOKEN"
curl -sS -X POST http://127.0.0.1:8010/__faults/deactivate -H "Authorization: Bearer $II_HTTP_FAULT_TOKEN"
```

The same control routes are available on each instrumented service's published port: Nimbus product `4001`, order `4002`; TaskFlow auth `8001`, task `8002`. The API gateways are Nimbus `8080` and TaskFlow `8010`.

## Operational notes

- Run this only against the isolated local demo stacks, not production or shared environments.
- Start with a 5-second fault and one service; send ordinary application requests during the window so rolling request metrics can observe the effect.
- A latency fault changes real request response time. An HTTP 503 fault changes real application response status. Existing request metrics record those outcomes.
- Deactivation is immediate for subsequent requests. An in-flight latency request is allowed to finish its bounded delay; the maximum is two seconds.
- If the operator does not deactivate, the fault automatically expires after its requested duration.
- The existing CPU/memory injector remains separately gated by `II_REAL_FAULTS_ENABLED` and `II_FAULT_TARGETS`.

## Validation boundary

Unit tests exercise disabled-by-default behavior, token checks, input bounds, activation/deactivation, health bypass and controlled 503 behavior. Docker Compose runtime behaviour, live metric ingestion and end-to-end incident creation still require the final target-machine verification stage. No physical network impairment (`tc netem`) is implemented by this stage.
