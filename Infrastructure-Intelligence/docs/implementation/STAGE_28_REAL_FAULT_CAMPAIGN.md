# Stage 28 — real six-service HTTP fault campaign

## Objective

Provide one repeatable, bounded command that exercises the Stage 25 HTTP fault controls against the six real Nimbus Store and TaskFlow application services, then verifies that each fault is reflected in application metrics and persisted by the Stage 27 telemetry pipeline.

## What the campaign does

`scripts/demo/fault_campaign.py` performs the following sequence:

1. Loads simple key/value settings from the project `.env` file without executing shell code. Existing process environment variables take precedence.
2. Selects all six services by default, or a subset with repeated `--target` arguments.
3. Activates a 100% HTTP 503 fault for at most 20 seconds on each selected service. Each service requires the opt-in `II_HTTP_FAULTS_ENABLED=1` setting and the shared `II_HTTP_FAULT_TOKEN` (minimum 24 characters).
4. Sends three harmless `GET /` requests to each service. The fault middleware executes before route matching, so the campaign can validate the HTTP failure path without creating or modifying business records.
5. Deactivates every activated fault in reverse order in a `finally` block. The fault controller also has its own 20-second expiry as a second safety bound.
6. Reads each service's `/metrics` endpoint and requires a non-zero `ii_app_error_rate_ratio`.
7. Polls the Incident Platform's authenticated telemetry API until it finds a post-campaign `http_5xx_rate` sample for every service, or exits with a clear failure after the configured timeout.

The script does not restart or stop containers, mutate databases, create incidents, or perform remediation. The campaign proves physical HTTP fault injection and telemetry persistence; automatic anomaly-to-incident behaviour is the next implementation stage.

## Configure and run

Start with the unified local stack:

```bash
cp .env.example .env
```

Edit `.env` and set:

```dotenv
II_HTTP_FAULTS_ENABLED=1
II_HTTP_FAULT_TOKEN=<random-secret-at-least-24-characters>
II_OTEL_SCRAPE_INTERVAL=5
```

Keep `II_OTEL_TOKEN` matched to the service-role token in `II_API_TOKENS`. Ensure `II_API_TOKENS` contains a viewer or admin token (the example file already does). Recreate the app containers so their opt-in fault settings take effect:

```bash
make stack-up
make stack-status
```

Run all six services:

```bash
make fault-campaign
```

Run one service only:

```bash
python3 scripts/demo/fault_campaign.py --target ii-product-service
```

The runner reads the project `.env` automatically. `II_VIEWER_TOKEN` may be set explicitly; otherwise it selects the first viewer/admin token from `II_API_TOKENS`. The command prints per-service HTTP statuses, local metric values, and the persisted telemetry sample. A non-zero exit indicates at least one part of the physical fault-to-telemetry chain did not pass.

Stop the stack only when finished:

```bash
make stack-down
```

## Validation

The no-Docker tests use a deterministic fake HTTP client to validate orchestration, all-six-service coverage, guaranteed cleanup, token safety, metrics parsing and persistence checks. They do not claim that a live Docker stack was exercised. Run:

```bash
make test-stage28
```

## Safety and limitations

- Fault injection remains disabled by default. Never enable it on a shared or production environment.
- The campaign only targets loopback host ports and only emits `GET /` requests.
- The HTTP faults automatically expire after no more than 20 seconds and are explicitly deactivated even when a request fails.
- A host process interruption can prevent the script's cleanup block from running; the service-side expiry remains the fallback.
- The telemetry verification depends on the bridge scrape interval and platform API availability. The timeout is configurable with `--telemetry-timeout`.
- This stage does not yet connect persisted telemetry samples to the live anomaly detector or incident creator.
