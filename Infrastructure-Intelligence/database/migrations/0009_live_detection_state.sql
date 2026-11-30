-- Stage 29: durable per-series detector episode state.
-- The state is operational metadata; raw observations remain in telemetry_samples.
CREATE TABLE live_detection_state (
    series_hash          TEXT PRIMARY KEY CHECK (series_hash ~ '^[a-f0-9]{64}$'),
    service_id           TEXT NOT NULL,
    metric               TEXT NOT NULL,
    labels               JSONB NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(labels) = 'object'),
    source               TEXT NOT NULL,
    active               BOOLEAN NOT NULL DEFAULT false,
    baseline             JSONB,
    active_anomaly_id    UUID,
    episode_start        TIMESTAMPTZ,
    last_evaluated_at    TIMESTAMPTZ,
    last_status          TEXT NOT NULL DEFAULT 'NOT_EVALUATED'
                         CHECK (last_status IN ('NOT_EVALUATED','NO_DATA','INSUFFICIENT_BASELINE','NORMAL','ANOMALY','ONGOING','RECOVERED')),
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK ((active = true) = (baseline IS NOT NULL AND active_anomaly_id IS NOT NULL AND episode_start IS NOT NULL))
);
CREATE INDEX idx_live_detection_state_service ON live_detection_state(service_id, metric, active);
