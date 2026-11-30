-- Ground-truth control windows are separate from healthy training baselines.
-- Fault labels are derived from durable, recovery-verified Fault Lab runs.
CREATE TABLE ml_ground_truth_controls (
    control_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    service_id TEXT NOT NULL,
    healthy_from TIMESTAMPTZ NOT NULL,
    healthy_until TIMESTAMPTZ NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('APPROVED','REVOKED')),
    rationale TEXT NOT NULL CHECK (length(trim(rationale)) >= 20),
    approved_by TEXT NOT NULL,
    approved_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    evidence JSONB NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(evidence)='object'),
    CHECK (healthy_until > healthy_from)
);
CREATE INDEX idx_ml_gt_controls_service_window
ON ml_ground_truth_controls(service_id, healthy_from, healthy_until)
WHERE status='APPROVED';

CREATE TABLE ml_ground_truth_evaluations (
    evaluation_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    model_version TEXT NOT NULL,
    evaluation_method TEXT NOT NULL,
    sample_count INTEGER NOT NULL,
    positive_count INTEGER NOT NULL,
    negative_count INTEGER NOT NULL,
    metrics JSONB NOT NULL CHECK (jsonb_typeof(metrics)='object'),
    confusion_matrix JSONB NOT NULL CHECK (jsonb_typeof(confusion_matrix)='object'),
    provenance JSONB NOT NULL CHECK (jsonb_typeof(provenance)='object'),
    evaluated_by TEXT NOT NULL,
    evaluated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX idx_ml_gt_eval_version_time
ON ml_ground_truth_evaluations(model_version, evaluated_at DESC);
