# Stage 29 — Live anomaly detection and incident creation

## What runs

The Incident Platform starts a bounded background detector by default (`II_LIVE_DETECTION_ENABLED=true`). It polls persisted `telemetry_samples` every 15 seconds (`II_LIVE_DETECTION_INTERVAL_S`) and evaluates only the observed sources `application`, `infrastructure`, `probe`, and `derived`. Simulation samples are excluded.

The first detector scope is deliberately limited to `http_5xx_rate`, `error_rate`, `cpu_percent`, `memory_percent`, and `request_latency_ms`. It uses the existing Z-score detector configuration in `shared/constants/anomaly.json`: a 10-minute reference window, 60-second evaluation window, at least 10 baseline samples, and two consecutive breaches. Missing or stale samples are not called normal.

## Durable episode behaviour

Migration `0009_live_detection_state.sql` stores per-series detector state and the frozen baseline for active episodes. A transaction-scoped PostgreSQL advisory lock prevents multiple API replicas from running the same detection pass concurrently. The anomaly event is sent through the existing `ingest_event` path, which persists the raw event, creates/attaches the incident, stores the anomaly and appends the incident timeline event in its transaction. The exact metric samples cited by the anomaly, plus an anomaly evidence record, are attached to the incident through the existing evidence ingestion contract.

The worker keeps an episode active until the configured clear-confirmation rule is met against the frozen baseline. No-data during an active episode is not treated as recovery. Detector state survives API restarts through PostgreSQL.

## Inspection

Authenticated endpoint:

```http
GET /api/detection/status
```

It reports worker configuration, observed series processed, and active detector episodes. It does not claim the Docker services are healthy; use the Stage 15/26 stack diagnostics for deployment health.

## Controls

```dotenv
II_LIVE_DETECTION_ENABLED=true
II_LIVE_DETECTION_INTERVAL_S=15
```

Set `II_LIVE_DETECTION_ENABLED=false` to disable the worker. The interval is clamped to at least five seconds. This is a bounded local-lab detector, not a high-throughput stream-processing service. The detector parameters are starting values and are not independently calibrated by this stage.

## Validation boundary

The pure detector decision path and worker contracts are covered by automated tests. PostgreSQL migration execution, live API background-worker execution, six-service fault campaign and real incident creation require the user's Docker/PostgreSQL environment; those are not claimed as executed in the development container.
