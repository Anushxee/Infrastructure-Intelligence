-- Durable, idempotent Isolation Forest inference ledger.
-- One watermark per dimensional series and immutable predictions per observation/model.
CREATE TABLE ml_inference_watermarks (
    series_identity TEXT PRIMARY KEY CHECK (series_identity ~ '^[a-f0-9]{64}$'),
    last_observed_at TIMESTAMPTZ NOT NULL,
    last_metric_id UUID NOT NULL,
    model_version TEXT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE ml_prediction_history (
    series_identity TEXT NOT NULL CHECK (series_identity ~ '^[a-f0-9]{64}$'),
    metric_id UUID NOT NULL REFERENCES telemetry_samples(metric_id) ON DELETE CASCADE,
    observed_at TIMESTAMPTZ NOT NULL,
    model_version TEXT NOT NULL,
    classification TEXT NOT NULL CHECK (classification IN ('Anomaly','Normal')),
    anomaly_score DOUBLE PRECISION NOT NULL,
    dimensions JSONB NOT NULL CHECK (jsonb_typeof(dimensions) = 'object'),
    features JSONB NOT NULL CHECK (jsonb_typeof(features) = 'object'),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (series_identity, metric_id, model_version)
);
CREATE INDEX idx_ml_prediction_history_observed_at ON ml_prediction_history(observed_at DESC);
CREATE INDEX idx_ml_prediction_history_series_time ON ml_prediction_history(series_identity, observed_at DESC);
