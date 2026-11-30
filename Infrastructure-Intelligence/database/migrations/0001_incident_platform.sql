-- Infrastructure Intelligence: incident platform schema (PostgreSQL = durable source of truth; Redis never is).
-- Based on shared-schema section 18. Deviations/additions are marked "-- ADD" / "-- DEVIATION" and explained in docs/architecture/DECISIONS.md.

CREATE TABLE incidents (
    id                       UUID PRIMARY KEY,
    title                    TEXT NOT NULL CHECK (length(title) > 0),
    status                   VARCHAR(30) NOT NULL CHECK (status IN
        ('DETECTED','ACKNOWLEDGED','TRIAGED','INVESTIGATING','MITIGATING','RECOVERY_VERIFY','RESOLVED','FALSE_POSITIVE','REOPENED')),
    priority                 VARCHAR(20) NOT NULL CHECK (priority IN ('HIGH','MEDIUM','LOW')),
    created_at               TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at               TIMESTAMPTZ NOT NULL DEFAULT now(),
    resolved_at              TIMESTAMPTZ,
    version                  INTEGER NOT NULL DEFAULT 1 CHECK (version >= 1),
    -- ADD: response-target tracking (targets, not repair predictions)
    detected_at              TIMESTAMPTZ NOT NULL,
    response_target_minutes  INTEGER NOT NULL CHECK (response_target_minutes IN (10, 30, 120)),
    response_deadline        TIMESTAMPTZ NOT NULL,
    priority_source          VARCHAR(40) NOT NULL CHECK (priority_source IN ('provisional_anomaly_severity','impact_analysis','manual')),
    priority_rationale       JSONB NOT NULL DEFAULT '[]'::jsonb,
    -- ADD: intelligence summary (filled by RCA/impact events; NULL = unknown, never guessed)
    affected_services        TEXT[] NOT NULL DEFAULT '{}',
    primary_suspect          TEXT,
    confidence               DOUBLE PRECISION CHECK (confidence IS NULL OR (confidence >= 0 AND confidence <= 1)),
    correlation_key          TEXT,
    -- DEVIATION: per-incident gapless event counter (BIGSERIAL would be global and gapped; catch-up needs per-incident order)
    last_sequence            BIGINT NOT NULL DEFAULT 0 CHECK (last_sequence >= 0),
    -- Integrity: RESOLVED <=> resolved_at is set
    CONSTRAINT resolved_at_iff_resolved CHECK ((status = 'RESOLVED') = (resolved_at IS NOT NULL))
);
CREATE INDEX idx_incidents_status_priority ON incidents(status, priority, created_at);
-- At most ONE open incident per correlation key: concurrent deliveries cannot create duplicates; the loser attaches.
CREATE UNIQUE INDEX uq_incidents_open_correlation ON incidents(correlation_key)
    WHERE correlation_key IS NOT NULL AND status NOT IN ('RESOLVED','FALSE_POSITIVE');

-- ADD: durable inbox. Every EventEnvelope is persisted here FIRST (idempotency anchor = event_id), before any processing.
CREATE TABLE raw_events (
    event_id        UUID PRIMARY KEY,
    event_type      VARCHAR(80) NOT NULL,
    producer        TEXT NOT NULL,
    schema_version  INTEGER NOT NULL,
    correlation_id  UUID NOT NULL,
    occurred_at     TIMESTAMPTZ NOT NULL,
    envelope        JSONB NOT NULL,
    received_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    status          VARCHAR(20) NOT NULL CHECK (status IN ('RECEIVED','PROCESSED','REJECTED')),
    error           TEXT,
    incident_id     UUID REFERENCES incidents(id) ON DELETE SET NULL
);

CREATE TABLE incident_events (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    incident_id     UUID NOT NULL REFERENCES incidents(id) ON DELETE CASCADE,
    event_id        UUID NOT NULL UNIQUE,
    event_type      VARCHAR(80) NOT NULL,
    sequence        BIGINT NOT NULL CHECK (sequence >= 1),          -- DEVIATION: per-incident, gapless (see incidents.last_sequence)
    occurred_at     TIMESTAMPTZ NOT NULL,
    payload         JSONB NOT NULL,
    producer        TEXT NOT NULL,                                   -- ADD
    actor           TEXT,                                            -- ADD
    schema_version  INTEGER NOT NULL DEFAULT 1,                      -- ADD
    correlation_id  UUID NOT NULL,                                   -- ADD
    recorded_at     TIMESTAMPTZ NOT NULL DEFAULT now(),              -- ADD
    CONSTRAINT uq_incident_sequence UNIQUE (incident_id, sequence)
);
CREATE INDEX idx_incident_events_incident_sequence ON incident_events(incident_id, sequence);
-- The event log is append-only: replay integrity depends on it.
CREATE FUNCTION incident_events_immutable() RETURNS trigger AS $$
BEGIN RAISE EXCEPTION 'incident_events is append-only (UPDATE not allowed)'; END; $$ LANGUAGE plpgsql;
CREATE TRIGGER trg_incident_events_no_update BEFORE UPDATE ON incident_events FOR EACH ROW EXECUTE FUNCTION incident_events_immutable();

CREATE TABLE anomalies (
    id              UUID PRIMARY KEY,                                -- = anomaly_id from the event
    incident_id     UUID REFERENCES incidents(id) ON DELETE SET NULL,
    service_id      TEXT NOT NULL,
    metric          TEXT NOT NULL,
    observed_value  DOUBLE PRECISION NOT NULL,
    expected_value  DOUBLE PRECISION,
    deviation       DOUBLE PRECISION,
    severity        VARCHAR(20) NOT NULL CHECK (severity IN ('low','medium','high','critical')),
    confidence      DOUBLE PRECISION NOT NULL CHECK (confidence >= 0 AND confidence <= 1),
    observed_at     TIMESTAMPTZ NOT NULL,
    payload         JSONB NOT NULL,
    source_event_id UUID                                             -- ADD
);
CREATE INDEX idx_anomalies_incident ON anomalies(incident_id);

CREATE TABLE evidence (
    id              UUID PRIMARY KEY,
    incident_id     UUID NOT NULL REFERENCES incidents(id) ON DELETE CASCADE,
    evidence_type   VARCHAR(40) NOT NULL,
    source_ref      TEXT NOT NULL,
    weight          DOUBLE PRECISION,
    payload         JSONB NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    provenance      VARCHAR(20) NOT NULL DEFAULT 'observed' CHECK (provenance IN ('observed','simulated','predicted'))   -- ADD
);
CREATE INDEX idx_evidence_incident ON evidence(incident_id);

CREATE TABLE hypotheses (
    id              UUID PRIMARY KEY,
    incident_id     UUID NOT NULL REFERENCES incidents(id) ON DELETE CASCADE,
    entity_id       TEXT NOT NULL,
    score           DOUBLE PRECISION NOT NULL,
    confidence      DOUBLE PRECISION NOT NULL CHECK (confidence >= 0 AND confidence <= 1),
    reasons         JSONB NOT NULL,
    rank            INTEGER NOT NULL CHECK (rank >= 1),
    evidence_refs   JSONB NOT NULL DEFAULT '[]'::jsonb               -- ADD: every hypothesis must cite evidence
);
CREATE INDEX idx_hypotheses_incident_score ON hypotheses(incident_id, score DESC);

CREATE TABLE tasks (
    id              UUID PRIMARY KEY,
    incident_id     UUID NOT NULL REFERENCES incidents(id) ON DELETE CASCADE,
    title           TEXT NOT NULL CHECK (length(title) > 0),
    status          VARCHAR(30) NOT NULL CHECK (status IN ('OPEN','ASSIGNED','IN_PROGRESS','BLOCKED','DONE')),
    assignee        TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    completed_at    TIMESTAMPTZ,
    version         INTEGER NOT NULL DEFAULT 1,                      -- ADD: optimistic concurrency
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),              -- ADD
    CONSTRAINT completed_iff_done CHECK ((status = 'DONE') = (completed_at IS NOT NULL)),
    CONSTRAINT open_iff_unassigned CHECK ((status = 'OPEN') = (assignee IS NULL))
);

CREATE TABLE comments (
    id              UUID PRIMARY KEY,
    incident_id     UUID NOT NULL REFERENCES incidents(id) ON DELETE CASCADE,
    author          TEXT NOT NULL,
    body            TEXT NOT NULL CHECK (length(body) > 0),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE audit_log (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    incident_id     UUID REFERENCES incidents(id) ON DELETE SET NULL,
    actor           TEXT NOT NULL,
    action          VARCHAR(80) NOT NULL,
    target          TEXT,
    result          VARCHAR(30) NOT NULL,
    details         JSONB,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_audit_incident ON audit_log(incident_id, created_at);

-- ADD: privileged/allowlisted actions with approval + expiry (Stage 13 fills the behaviour; the table is durable from day 1)
CREATE TABLE actions (
    id              UUID PRIMARY KEY,
    incident_id     UUID NOT NULL REFERENCES incidents(id) ON DELETE CASCADE,
    action_type     TEXT NOT NULL,
    parameters      JSONB NOT NULL DEFAULT '{}'::jsonb,
    risk_level      VARCHAR(10) NOT NULL CHECK (risk_level IN ('low','medium','high')),
    status          VARCHAR(30) NOT NULL CHECK (status IN ('PENDING_APPROVAL','APPROVED','EXECUTING','SUCCEEDED','FAILED','REJECTED','EXPIRED')),
    requested_by    TEXT NOT NULL,
    approved_by     TEXT,
    requested_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    approved_at     TIMESTAMPTZ,
    executed_at     TIMESTAMPTZ,
    expires_at      TIMESTAMPTZ NOT NULL,
    result          JSONB,
    CONSTRAINT approver_differs CHECK (approved_by IS NULL OR approved_by <> requested_by OR risk_level = 'low')
);

CREATE TABLE idempotency_keys (
    key             TEXT PRIMARY KEY,
    request_hash    TEXT NOT NULL,
    response_status INTEGER NOT NULL,
    response_body   JSONB NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE scenarios (
    id              TEXT PRIMARY KEY,
    name            TEXT NOT NULL,
    category        TEXT NOT NULL,
    description     TEXT NOT NULL,
    risk_level      TEXT NOT NULL,
    injector_type   TEXT NOT NULL,
    parameters      JSONB NOT NULL,
    enabled         BOOLEAN NOT NULL DEFAULT true,
    contract        JSONB                                            -- ADD: full scenario contract (Stage 14)
);

CREATE TABLE scenario_runs (
    id              UUID PRIMARY KEY,
    scenario_id     TEXT NOT NULL REFERENCES scenarios(id),
    started_at      TIMESTAMPTZ NOT NULL,
    ended_at        TIMESTAMPTZ,
    status          VARCHAR(30) NOT NULL,
    injected        BOOLEAN NOT NULL DEFAULT false,
    recovered       BOOLEAN NOT NULL DEFAULT false,
    verified        BOOLEAN NOT NULL DEFAULT false,
    incident_id     UUID REFERENCES incidents(id),
    result          JSONB,
    expires_at      TIMESTAMPTZ,                                     -- ADD: every injection auto-expires
    execution_mode  VARCHAR(20) NOT NULL DEFAULT 'simulated' CHECK (execution_mode IN ('physical','simulated'))   -- ADD
);

CREATE TABLE evaluations (
    id                   UUID PRIMARY KEY,
    scenario_run_id      UUID NOT NULL REFERENCES scenario_runs(id),
    detection_seconds    DOUBLE PRECISION,
    correlation_seconds  DOUBLE PRECISION,
    rca_seconds          DOUBLE PRECISION,
    recovery_seconds     DOUBLE PRECISION,
    rca_correct          BOOLEAN,
    recovery_verified    BOOLEAN,
    false_positive       BOOLEAN,
    notes                TEXT,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now(),
    metrics              JSONB                                       -- ADD: full per-run metric record (Stage 20)
);
