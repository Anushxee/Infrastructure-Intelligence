-- Explicit, auditable healthy training windows. No telemetry is assumed healthy by default.
CREATE TABLE ml_healthy_baselines (
    baseline_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    series_identity TEXT NOT NULL CHECK (series_identity ~ '^[a-f0-9]{64}$'),
    service_id TEXT NOT NULL,
    metric TEXT NOT NULL,
    unit TEXT NOT NULL DEFAULT '',
    labels JSONB NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(labels)='object'),
    source TEXT NOT NULL DEFAULT '',
    healthy_from TIMESTAMPTZ NOT NULL,
    healthy_until TIMESTAMPTZ NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('APPROVED','REVOKED')),
    rationale TEXT NOT NULL CHECK (length(trim(rationale)) >= 12),
    approved_by TEXT NOT NULL,
    approved_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    revoked_by TEXT,
    revoked_at TIMESTAMPTZ,
    provenance JSONB NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(provenance)='object'),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (healthy_until > healthy_from),
    CHECK ((status='REVOKED') = (revoked_at IS NOT NULL))
);
CREATE INDEX idx_ml_healthy_baselines_series_window ON ml_healthy_baselines(series_identity, healthy_from, healthy_until) WHERE status='APPROVED';
CREATE INDEX idx_ml_healthy_baselines_status ON ml_healthy_baselines(status, approved_at DESC);
