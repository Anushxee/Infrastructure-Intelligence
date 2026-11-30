-- 0003: Stage 13 - allowlisted actions with approval + expiry, enforced in the database as well (defense in depth;
-- shared/constants/actions.json + ii_platform.actions remain the source of truth for WHAT may be requested).
--  * action_transitions mirrors the action lifecycle (a test fails if the service and this table drift)
--  * a BEFORE trigger makes the request itself (type, parameters, risk, requester, incident) immutable and rejects any non-allowed status edge,
--    and terminal states can never change again
--  * a DEFERRED constraint trigger makes it impossible to COMMIT an action state without its durable incident event
--    (ACTION_REQUESTED / ACTION_APPROVED / ACTION_REJECTED / ACTION_EXPIRED / ACTION_EXECUTED with the same status)
ALTER TABLE actions ADD COLUMN reason TEXT NOT NULL DEFAULT 'n/a';
ALTER TABLE actions ALTER COLUMN reason DROP DEFAULT;
ALTER TABLE actions ADD COLUMN approval_policy TEXT NOT NULL DEFAULT 'two-person-admin' CHECK (approval_policy IN ('two-person-admin','low-risk-auto'));
ALTER TABLE actions ALTER COLUMN approval_policy DROP DEFAULT;
ALTER TABLE actions ADD COLUMN rejected_by TEXT;
ALTER TABLE actions ADD COLUMN rejection_reason TEXT;
ALTER TABLE actions ADD COLUMN executed_by TEXT;
ALTER TABLE actions ADD COLUMN execution_started_at TIMESTAMPTZ;
ALTER TABLE actions ADD COLUMN updated_at TIMESTAMPTZ NOT NULL DEFAULT now();

ALTER TABLE actions ADD CONSTRAINT actions_reason_nonblank CHECK (length(btrim(reason)) > 0 AND length(reason) <= 500);
ALTER TABLE actions ADD CONSTRAINT actions_expiry_after_request CHECK (expires_at > requested_at);
ALTER TABLE actions ADD CONSTRAINT actions_approved_has_approver CHECK (status NOT IN ('APPROVED','EXECUTING','SUCCEEDED','FAILED') OR (approved_by IS NOT NULL AND approved_at IS NOT NULL));
ALTER TABLE actions ADD CONSTRAINT actions_low_auto_only CHECK ((approval_policy = 'low-risk-auto') = (risk_level = 'low'));
ALTER TABLE actions ADD CONSTRAINT actions_rejected_has_reason CHECK (status <> 'REJECTED' OR (rejected_by IS NOT NULL AND length(btrim(coalesce(rejection_reason,''))) > 0));
ALTER TABLE actions ADD CONSTRAINT actions_executed_has_executor CHECK (status NOT IN ('EXECUTING','SUCCEEDED','FAILED') OR (executed_by IS NOT NULL AND execution_started_at IS NOT NULL));
ALTER TABLE actions ADD CONSTRAINT actions_done_has_result CHECK (status NOT IN ('SUCCEEDED','FAILED') OR result IS NOT NULL);
ALTER TABLE actions ADD CONSTRAINT actions_executed_in_window CHECK (execution_started_at IS NULL OR execution_started_at <= expires_at);
CREATE INDEX idx_actions_incident ON actions(incident_id, requested_at);
CREATE INDEX idx_actions_open ON actions(expires_at) WHERE status IN ('PENDING_APPROVAL','APPROVED','EXECUTING');

CREATE TABLE action_transitions (
    from_status VARCHAR(30) NOT NULL,
    to_status   VARCHAR(30) NOT NULL,
    PRIMARY KEY (from_status, to_status)
);
INSERT INTO action_transitions(from_status,to_status) VALUES
  ('PENDING_APPROVAL','APPROVED'),
  ('PENDING_APPROVAL','REJECTED'),
  ('PENDING_APPROVAL','EXPIRED'),
  ('APPROVED','EXECUTING'),
  ('APPROVED','EXPIRED'),
  ('EXECUTING','SUCCEEDED'),
  ('EXECUTING','FAILED');

CREATE FUNCTION actions_guard_update() RETURNS trigger AS $$
BEGIN
    IF NEW.incident_id IS DISTINCT FROM OLD.incident_id OR NEW.action_type IS DISTINCT FROM OLD.action_type OR NEW.parameters IS DISTINCT FROM OLD.parameters
       OR NEW.risk_level IS DISTINCT FROM OLD.risk_level OR NEW.requested_by IS DISTINCT FROM OLD.requested_by OR NEW.requested_at IS DISTINCT FROM OLD.requested_at
       OR NEW.reason IS DISTINCT FROM OLD.reason OR NEW.expires_at IS DISTINCT FROM OLD.expires_at OR NEW.approval_policy IS DISTINCT FROM OLD.approval_policy THEN
        RAISE EXCEPTION 'an action request is immutable once created (type, parameters, risk, requester, reason, expiry)' USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.status IS DISTINCT FROM OLD.status AND NOT EXISTS (SELECT 1 FROM action_transitions WHERE from_status = OLD.status AND to_status = NEW.status) THEN
        RAISE EXCEPTION 'action status change % -> % is not an allowed transition', OLD.status, NEW.status USING ERRCODE = 'check_violation';
    END IF;
    IF OLD.status IN ('SUCCEEDED','FAILED','REJECTED','EXPIRED') AND (NEW.approved_by IS DISTINCT FROM OLD.approved_by OR NEW.result IS DISTINCT FROM OLD.result OR NEW.executed_by IS DISTINCT FROM OLD.executed_by) THEN
        RAISE EXCEPTION 'a finished action is immutable' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END $$ LANGUAGE plpgsql;
CREATE TRIGGER trg_actions_guard BEFORE UPDATE ON actions FOR EACH ROW EXECUTE FUNCTION actions_guard_update();

CREATE FUNCTION actions_require_event() RETURNS trigger AS $$
DECLARE need TEXT[];
BEGIN
    IF TG_OP = 'INSERT' THEN
        need := ARRAY['ACTION_REQUESTED'] || CASE WHEN NEW.status = 'APPROVED' THEN ARRAY['ACTION_APPROVED'] ELSE ARRAY[]::TEXT[] END;
    ELSIF NEW.status = 'APPROVED' THEN need := ARRAY['ACTION_APPROVED'];
    ELSIF NEW.status = 'REJECTED' THEN need := ARRAY['ACTION_REJECTED'];
    ELSIF NEW.status = 'EXPIRED' THEN need := ARRAY['ACTION_EXPIRED'];
    ELSIF NEW.status IN ('SUCCEEDED','FAILED') THEN need := ARRAY['ACTION_EXECUTED'];
    ELSE RETURN NULL;                                            -- EXECUTING: audited (ACTION_EXECUTION_STARTED), its outcome event comes with the result
    END IF;
    IF (SELECT count(*) FROM unnest(need) t WHERE EXISTS (
            SELECT 1 FROM incident_events e WHERE e.incident_id = NEW.incident_id AND e.event_type = t AND e.payload->>'action_id' = NEW.id::text
               AND (t <> 'ACTION_EXECUTED' OR e.payload->>'status' = NEW.status))) <> cardinality(need) THEN
        RAISE EXCEPTION 'action % in status % has no matching durable incident event (%)', NEW.id, NEW.status, array_to_string(need, ',') USING ERRCODE = 'check_violation';
    END IF;
    RETURN NULL;
END $$ LANGUAGE plpgsql;
CREATE CONSTRAINT TRIGGER trg_actions_event_ins AFTER INSERT ON actions
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION actions_require_event();
CREATE CONSTRAINT TRIGGER trg_actions_event_upd AFTER UPDATE OF status ON actions
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN (OLD.status IS DISTINCT FROM NEW.status) EXECUTE FUNCTION actions_require_event();
