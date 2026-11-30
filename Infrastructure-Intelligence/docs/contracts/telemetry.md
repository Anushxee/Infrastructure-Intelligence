# Telemetry (Stage 2)

Contract: `shared/contracts/telemetry/metric.schema.json`. Registry/limits: `shared/constants/metrics.json`.

## Sources (all produce the same Metric)
| Source | `source` value | Provenance | Status |
|---|---|---|---|
| HTTP `/health` probe (`sources/probe.py`) | `probe` | observed | Metrics: `probe_success`, `probe_latency_ms`, `probe_http_status`, `probe_db_ok`. Series labels are `endpoint` only (D-16). Verified against a stub server and the real Nimbus frontend process |
| Nimbus request log (`sources/nimbus_logs.py`) | `application` | observed | Verified against the real api-gateway process output |
| Prometheus scrape → OTLP/JSON bridge (`scripts/otel/prometheus_bridge.py`) | `application` | observed | Scrapes all six Nimbus/TaskFlow services and sends OTLP/JSON to the authenticated platform endpoint; samples are normalized and persisted in PostgreSQL (Stage 27) |
| Scenario/simulation (Stage 14) | `simulation` | **simulated** | Controlled scenario runs emit explicitly simulated observations; never confused with application-originated metrics |

## Ingest semantics
ACCEPTED / DUPLICATE (idempotent) / CONFLICT (first write kept) / REJECTED (+ code). Arrival order never matters
(stored by timestamp). Warnings: `LATE_ARRIVAL`, `FUTURE_TIMESTAMP`, `UNREGISTERED_METRIC`.
Rejection codes: MISSING_FIELD, UNKNOWN_SERVICE, INVALID_METRIC_NAME, INVALID_VALUE, UNIT_MISMATCH, VALUE_OUT_OF_RANGE,
INVALID_TIMESTAMP, INVALID_LABELS, INVALID_SOURCE, TOO_OLD.

## Observed / simulated / missing
* No data in a window => `quality: MISSING` (never "normal", never zero).
* `Freshness` per series: FRESH / STALE / MISSING, each with a generated `missing_evidence` sentence for RCA.
* A failing probe is an observation; a silent prober is staleness.

## What becomes evidence (handoff to Member 2 / Stage 7)
`metric_to_evidence(metric)` -> schema-valid Evidence: `source_ref = metric_id`, templated summary built only from the
metric's own fields, `provenance` from the source. Anomalies (Stage 3) cite these evidence ids in `evidence_refs`.
Missing telemetry is **not** evidence; it is listed under `missing_evidence`.

## Stage 27: live application scrape and durable ingestion

The root Compose project starts `otel-bridge`. It scrapes the `/metrics` endpoints on these six services every 15 seconds:

- Nimbus: `ii-product-service`, `ii-order-service`, `ii-api-gateway`
- TaskFlow: `taskflow-auth-service`, `taskflow-task-service`, `taskflow-api-gateway`

The bridge maps the bounded `ii_app_*` Prometheus exposition into canonical registry names, wraps samples in OTLP/JSON with a stable `service.name`, and posts them to `POST /v1/metrics`. The endpoint requires a `service` or `admin` API principal, validates service IDs, metric names, units, values, timestamps and labels using the canonical telemetry normalizer, and writes idempotently to `telemetry_samples` (migration 0008). Duplicate samples are harmless; conflicting samples at the same series timestamp are rejected without replacing the first observation. Read access is available at `GET /api/telemetry/metrics` to viewer/responder/admin roles.

Configure `II_OTEL_TOKEN` to exactly match a token configured with role `service` in `II_API_TOKENS`. The example values are fake local-only credentials. `II_OTEL_SCRAPE_INTERVAL` defaults to 15 seconds. If `II_REQUIRE_SIGNED_ROLES=service` is enabled, set `II_OTEL_SIGNING_KEY_ID` and `II_OTEL_SIGNING_SECRET` and add the same key to that service principal; the bridge signs each POST with the platform HMAC-SHA256 request format.

## Not claimed

Controlled local environment only; not production observability. The bridge currently forwards application request latency, 5xx ratio, rolling request count, and cgroup CPU/memory percentages when the runtime exposes those cgroup files. Database connection metrics, queue depth, distributed traces and logs are not collected by this bridge. The bridge is a small standard-library Prometheus-to-OTLP/JSON adapter, not the upstream OpenTelemetry Collector distribution. This stage does not itself create incidents.

## Stage 29: observed telemetry to durable anomaly and incident

The Incident Platform starts the live Z-score detector worker by default (`II_LIVE_DETECTION_ENABLED=true`). It evaluates persisted samples for `http_5xx_rate`, `error_rate`, `cpu_percent`, `memory_percent`, and `request_latency_ms` from observed sources only (`application`, `infrastructure`, `probe`, `derived`). Samples marked `simulation` are deliberately excluded. The worker reuses `shared/constants/anomaly.json` for its reference/evaluation windows, minimum baseline count, breach threshold and clear confirmations.

A confirmed anomaly is converted to the existing `ANOMALY_DETECTED` EventEnvelope and passed through `ingest_event`; the existing transaction creates or attaches the incident, records the anomaly and appends its timeline event. The worker then attaches the exact metric samples cited by the anomaly and a derived anomaly evidence item via `EVIDENCE_ADDED`. Active episodes and their frozen baseline are persisted in migration 0009. Missing data during an active episode does not count as recovery. Inspect the worker's persisted view with authenticated `GET /api/detection/status`.

This is a local, bounded polling worker, not a distributed streaming engine. It does not yet perform topology correlation, RCA, impact analysis or recovery execution from these live incidents; those remain subsequent integration work. The live Docker-to-incident path still requires end-to-end verification on the deployment host.
