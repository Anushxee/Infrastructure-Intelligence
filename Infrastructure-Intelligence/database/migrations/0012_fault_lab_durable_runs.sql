-- Durable source of truth for real, bounded Fault Lab experiments.
CREATE TABLE fault_injection_runs (
    run_id UUID PRIMARY KEY,
    target_id TEXT NOT NULL CHECK (target_id IN ('ii-product-service','ii-order-service','ii-api-gateway')),
    mode TEXT NOT NULL CHECK (mode IN ('latency','http_5xx','connection_error','cpu_stress')),
    status TEXT NOT NULL CHECK (status IN ('ACTIVE','STOPPED','EXPIRED_OR_STOPPED','FAILED','RECOVERY_VERIFYING','RECOVERY_VERIFIED','RECOVERY_UNVERIFIED')),
    requested_by TEXT NOT NULL,
    reason TEXT NOT NULL,
    duration_seconds INTEGER NOT NULL CHECK (duration_seconds BETWEEN 10 AND 60),
    details JSONB NOT NULL DEFAULT '{}'::jsonb,
    controller_result JSONB NOT NULL DEFAULT '{}'::jsonb,
    traffic_sent BIGINT NOT NULL DEFAULT 0 CHECK (traffic_sent >= 0),
    traffic_succeeded BIGINT NOT NULL DEFAULT 0 CHECK (traffic_succeeded >= 0),
    traffic_failed BIGINT NOT NULL DEFAULT 0 CHECK (traffic_failed >= 0),
    recovery_verification JSONB NOT NULL DEFAULT '{}'::jsonb,
    started_at TIMESTAMPTZ NOT NULL,
    expires_at TIMESTAMPTZ,
    ended_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (traffic_succeeded + traffic_failed <= traffic_sent)
);
CREATE INDEX idx_fault_runs_target_started ON fault_injection_runs(target_id, started_at DESC);
CREATE INDEX idx_fault_runs_status_expiry ON fault_injection_runs(status, expires_at);
CREATE UNIQUE INDEX uq_fault_runs_one_active ON fault_injection_runs((true)) WHERE status='ACTIVE';
