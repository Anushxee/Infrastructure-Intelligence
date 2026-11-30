# Stage 27 — Live application telemetry pipeline

## Objective

Connect the real `/metrics` endpoints exposed by Nimbus Store and TaskFlow to durable, queryable telemetry in the Incident Platform. Keep observed telemetry separate from scenario-simulated data and do not create incidents merely because a metric was ingested.

## Data flow

```text
Nimbus Store (3 services) ─┐
                           ├─ Prometheus exposition scrape ─> OTLP/JSON bridge
TaskFlow (3 services) ─────┘                                  │
                                                              ▼
                                          POST /v1/metrics (service-role auth)
                                                              │
                                      OTLP adapter + canonical normalizer
                                                              │
                                                              ▼
                                         PostgreSQL telemetry_samples
                                                              │
                                       GET /api/telemetry/metrics (read RBAC)
```

## Included services and stable identifiers

| Application | Container | Canonical `service_id` |
|---|---|---|
| Nimbus product | `ii-product-service` | `ii-product-service` |
| Nimbus order | `ii-order-service` | `ii-order-service` |
| Nimbus gateway | `ii-api-gateway` | `ii-api-gateway` |
| TaskFlow auth | `pm-auth-service` | `taskflow-auth-service` |
| TaskFlow task | `pm-task-service` | `taskflow-task-service` |
| TaskFlow gateway | `pm-api-gateway` | `taskflow-api-gateway` |

## Metric mapping

| Prometheus sample | Canonical metric | Unit |
|---|---|---|
| `ii_app_request_latency_ms` | `request_latency_ms` | ms |
| `ii_app_error_rate_ratio` | `http_5xx_rate` | ratio |
| `ii_app_requests_total` | `request_count` | count |
| `ii_app_cpu_percent` | `cpu_percent` | percent |
| `ii_app_memory_percent` | `memory_percent` | percent |

CPU and memory samples are omitted by the application exporter when cgroup counters/limits are unavailable; absence is not converted to zero.

## Authentication and validation

- The bridge sends a bearer token in the HTTP Authorization header. Configure `II_OTEL_TOKEN` to match a token whose `II_API_TOKENS` role is `service`. If service-role request signing is required, set `II_OTEL_SIGNING_KEY_ID` and `II_OTEL_SIGNING_SECRET`; the bridge emits the same `II-HMAC-SHA256-V1` signature headers as other machine callers.
- `POST /v1/metrics` uses the existing `event:ingest` permission, which is granted to `service` and `admin`.
- Service IDs are allow-listed to the six demo services. Metric names, units, values, timestamps and labels pass through the canonical telemetry normalizer and metric registry.
- A deterministic metric UUID makes repeated identical observations idempotent. If the same series/timestamp is resent with a different value, the first write is retained and the conflict is counted as rejected.
- `GET /api/telemetry/metrics` uses `incident:read`; filters are optional and `limit` is bounded to 1–1000.

## Storage

Migration `0008_telemetry_samples.sql` creates an append-only observation table with a primary key on `metric_id` and indexes for `(service_id, metric, observed_at DESC)` and receive time. It stores source/provenance and the original scalar labels. This stage does not yet feed the stored samples into the live anomaly detector; that integration is a later stage.

## Run and inspect

The root Compose project starts `otel-bridge` after the API health check. `scripts/demo/stack.sh up` then starts Nimbus and TaskFlow; the bridge retries target scrapes until those services become reachable.

```bash
make stack-up
make stack-status
curl -s -H "Authorization: Bearer $II_VIEWER_TOKEN" \
  "http://127.0.0.1:8000/api/telemetry/metrics?limit=50"
```

`II_VIEWER_TOKEN` is a shell convenience variable only; set it to the viewer token value from your own `.env` `II_API_TOKENS` JSON. Stop with `make stack-down`; named database volumes are preserved.

## Validation boundary

The automated no-Docker gate covers Prometheus parsing, canonical metric mapping, OTLP JSON structure, the OTLP adapter round-trip, all six target IDs, and Compose wiring. Database migration/API integration requires PostgreSQL and `psycopg`. Docker builds and live six-service scraping/export have not been executed in this authoring environment.

The bridge is a small standard-library Prometheus-to-OTLP/JSON adapter. It is not the upstream OpenTelemetry Collector distribution. This stage does not collect traces, logs, host-level metrics, database internals, or queue depth, and it does not automatically create incidents.
