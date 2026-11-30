-- 0006: Stage 19 - incident memory. One row per incident holding a STRUCTURED signature (suspect, affected services, anomalous metrics, propagation chain,
-- dependency edges) and the recorded outcome. It is a derived projection of durable data (rebuildable from incidents/events/anomalies), refreshed whenever the
-- incident's last_sequence moved past source_sequence. Never free text, never model output.
CREATE TABLE incident_memory (
    incident_id     UUID PRIMARY KEY REFERENCES incidents(id) ON DELETE CASCADE,
    signature       JSONB NOT NULL,
    outcome         JSONB NOT NULL,
    source_sequence INTEGER NOT NULL CHECK (source_sequence >= 0),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT signature_is_object CHECK (jsonb_typeof(signature) = 'object'),
    CONSTRAINT outcome_is_object CHECK (jsonb_typeof(outcome) = 'object')
);
