-- 0002: D-27 enforcement in the database (defense in depth; the service layer + shared/constants/incident_state_machine.json remain the source of truth).
--  * status_transitions mirrors the state-machine config (a test fails if they drift; changing the machine = a new forward-only migration)
--  * a DEFERRED constraint trigger makes it impossible to COMMIT a status change that is not an allowed edge, has no matching
--    INCIDENT_STATUS_CHANGED event (same from/to/version), lacks a non-empty reason where required, or has no OK STATUS_CHANGE audit row.
--  * last_resolved_at / reopen_count keep resolution history that resolved_at (= "currently resolved") cannot.
ALTER TABLE incidents ADD COLUMN last_resolved_at TIMESTAMPTZ;
ALTER TABLE incidents ADD COLUMN reopen_count INTEGER NOT NULL DEFAULT 0 CHECK (reopen_count >= 0);
UPDATE incidents SET last_resolved_at = resolved_at WHERE resolved_at IS NOT NULL;

CREATE TABLE status_transitions (
    from_status     VARCHAR(30) NOT NULL,
    to_status       VARCHAR(30) NOT NULL,
    reason_required BOOLEAN NOT NULL,
    backward        BOOLEAN NOT NULL,
    PRIMARY KEY (from_status, to_status)
);
INSERT INTO status_transitions(from_status,to_status,reason_required,backward) VALUES
  ('DETECTED','ACKNOWLEDGED',false,false),
  ('DETECTED','FALSE_POSITIVE',false,false),
  ('ACKNOWLEDGED','TRIAGED',false,false),
  ('ACKNOWLEDGED','FALSE_POSITIVE',false,false),
  ('TRIAGED','INVESTIGATING',false,false),
  ('TRIAGED','FALSE_POSITIVE',false,false),
  ('INVESTIGATING','MITIGATING',false,false),
  ('INVESTIGATING','FALSE_POSITIVE',false,false),
  ('MITIGATING','RECOVERY_VERIFY',false,false),
  ('MITIGATING','INVESTIGATING',true,true),
  ('MITIGATING','FALSE_POSITIVE',false,false),
  ('RECOVERY_VERIFY','RESOLVED',false,false),
  ('RECOVERY_VERIFY','MITIGATING',true,true),
  ('RECOVERY_VERIFY','INVESTIGATING',true,true),
  ('RECOVERY_VERIFY','FALSE_POSITIVE',false,false),
  ('RESOLVED','REOPENED',true,false),
  ('REOPENED','INVESTIGATING',false,false),
  ('REOPENED','FALSE_POSITIVE',false,false);

CREATE FUNCTION incidents_check_status_change() RETURNS trigger AS $$
DECLARE
    t status_transitions%ROWTYPE;
    ev incident_events%ROWTYPE;
BEGIN
    SELECT * INTO t FROM status_transitions WHERE from_status = OLD.status AND to_status = NEW.status;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'status change % -> % is not an allowed transition', OLD.status, NEW.status USING ERRCODE = 'check_violation';
    END IF;
    SELECT * INTO ev FROM incident_events
     WHERE incident_id = NEW.id AND event_type = 'INCIDENT_STATUS_CHANGED'
       AND payload->>'from_status' = OLD.status AND payload->>'to_status' = NEW.status AND (payload->>'version')::int = NEW.version;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'status change % -> % (version %) has no INCIDENT_STATUS_CHANGED event', OLD.status, NEW.status, NEW.version USING ERRCODE = 'check_violation';
    END IF;
    IF t.reason_required AND length(btrim(coalesce(ev.payload->>'reason', ''))) = 0 THEN
        RAISE EXCEPTION 'status change % -> % requires a non-empty reason', OLD.status, NEW.status USING ERRCODE = 'check_violation';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM audit_log WHERE incident_id = NEW.id AND action = 'STATUS_CHANGE' AND result = 'OK'
                      AND details->>'from' = OLD.status AND details->>'to' = NEW.status AND (details->>'version')::int = NEW.version) THEN
        RAISE EXCEPTION 'status change % -> % (version %) has no audit record', OLD.status, NEW.status, NEW.version USING ERRCODE = 'check_violation';
    END IF;
    RETURN NULL;
END $$ LANGUAGE plpgsql;

CREATE CONSTRAINT TRIGGER trg_incidents_status_change AFTER UPDATE OF status ON incidents
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW WHEN (OLD.status IS DISTINCT FROM NEW.status)
    EXECUTE FUNCTION incidents_check_status_change();
