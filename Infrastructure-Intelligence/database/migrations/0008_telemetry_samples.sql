-- Stage 27: durable, idempotent application telemetry samples.
-- Raw samples are retained as observations; they are not automatically treated as incidents.
CREATE TABLE telemetry_samples (
    metric_id   UUID PRIMARY KEY,
    service_id  TEXT NOT NULL CHECK (service_id ~ '^[a-z0-9][a-z0-9_.-]{0,62}$'),
    metric      TEXT NOT NULL CHECK (metric ~ '^[a-z][a-z0-9_]*$'),
    value       DOUBLE PRECISION NOT NULL,
    unit        TEXT NOT NULL,
    observed_at TIMESTAMPTZ NOT NULL,
    labels      JSONB NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(labels) = 'object'),
    source      TEXT NOT NULL CHECK (source IN ('application','infrastructure','probe','simulation','derived')),
    received_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_telemetry_samples_service_metric_time
    ON telemetry_samples(service_id, metric, observed_at DESC);
CREATE INDEX idx_telemetry_samples_received_at ON telemetry_samples(received_at DESC);
