-- 0005: Stage 14 - scenario runs are durable, bounded, audited and honest about HOW they were executed.
--  * every run records who asked (requested_by), why, and the validated parameters
--  * status follows a declared lifecycle enforced by a BEFORE UPDATE trigger (scenario_run_transitions mirrors ii_platform.scenarios; a test fails on drift)
--  * execution_mode may only be 'simulated': this build has no physical injector, so the database refuses to record a run as physical
--  * a run is never verified without having been recovered, nor recovered without having been injected; every run has an expiry (auto-expiry of the injection)
--  * the request (scenario, who, parameters, expiry) is immutable; a finished run is immutable
--  * one evaluation record per run
ALTER TABLE scenario_runs ADD COLUMN requested_by TEXT NOT NULL DEFAULT 'unknown';
ALTER TABLE scenario_runs ALTER COLUMN requested_by DROP DEFAULT;
ALTER TABLE scenario_runs ADD COLUMN reason TEXT;
ALTER TABLE scenario_runs ADD COLUMN parameters JSONB NOT NULL DEFAULT '{}'::jsonb;
ALTER TABLE scenario_runs ADD COLUMN updated_at TIMESTAMPTZ NOT NULL DEFAULT now();

ALTER TABLE scenario_runs ADD CONSTRAINT scenario_runs_status_known CHECK (status IN ('PENDING','INJECTING','ACTIVE','RECOVERING','COMPLETED','FAILED','EXPIRED'));
ALTER TABLE scenario_runs ADD CONSTRAINT scenario_runs_simulated_only CHECK (execution_mode = 'simulated');
ALTER TABLE scenario_runs ADD CONSTRAINT scenario_runs_expiry_required CHECK (expires_at IS NOT NULL AND expires_at > started_at);
ALTER TABLE scenario_runs ADD CONSTRAINT scenario_runs_verified_needs_recovered CHECK (NOT verified OR recovered);
ALTER TABLE scenario_runs ADD CONSTRAINT scenario_runs_recovered_needs_injected CHECK (NOT recovered OR injected);
ALTER TABLE scenario_runs ADD CONSTRAINT scenario_runs_completed_is_recovered CHECK (status <> 'COMPLETED' OR (recovered AND ended_at IS NOT NULL));
ALTER TABLE scenario_runs ADD CONSTRAINT scenario_runs_finished_has_end CHECK (status NOT IN ('FAILED','EXPIRED') OR ended_at IS NOT NULL);
ALTER TABLE scenario_runs ADD CONSTRAINT scenario_runs_active_is_injected CHECK (status NOT IN ('ACTIVE','RECOVERING','COMPLETED') OR injected);
CREATE INDEX idx_scenario_runs_status ON scenario_runs(status, expires_at);
CREATE INDEX idx_scenario_runs_incident ON scenario_runs(incident_id) WHERE incident_id IS NOT NULL;
CREATE UNIQUE INDEX uq_evaluations_one_per_run ON evaluations(scenario_run_id);

CREATE TABLE scenario_run_transitions (
    from_status VARCHAR(30) NOT NULL,
    to_status   VARCHAR(30) NOT NULL,
    PRIMARY KEY (from_status, to_status)
);
INSERT INTO scenario_run_transitions(from_status, to_status) VALUES
  ('PENDING','INJECTING'), ('PENDING','EXPIRED'), ('PENDING','FAILED'),
  ('INJECTING','ACTIVE'), ('INJECTING','FAILED'),
  ('ACTIVE','RECOVERING'), ('ACTIVE','EXPIRED'), ('ACTIVE','FAILED'),
  ('RECOVERING','COMPLETED'), ('RECOVERING','FAILED');

CREATE FUNCTION scenario_runs_guard_update() RETURNS trigger AS $$
BEGIN
    IF NEW.scenario_id IS DISTINCT FROM OLD.scenario_id OR NEW.requested_by IS DISTINCT FROM OLD.requested_by OR NEW.parameters IS DISTINCT FROM OLD.parameters
       OR NEW.started_at IS DISTINCT FROM OLD.started_at OR NEW.expires_at IS DISTINCT FROM OLD.expires_at OR NEW.reason IS DISTINCT FROM OLD.reason
       OR NEW.execution_mode IS DISTINCT FROM OLD.execution_mode THEN
        RAISE EXCEPTION 'a scenario run request is immutable once created (scenario, requester, parameters, start, expiry, mode)' USING ERRCODE = 'check_violation';
    END IF;
    IF OLD.status IN ('COMPLETED','FAILED','EXPIRED') THEN
        RAISE EXCEPTION 'a finished scenario run is immutable' USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.status IS DISTINCT FROM OLD.status AND NOT EXISTS (SELECT 1 FROM scenario_run_transitions WHERE from_status = OLD.status AND to_status = NEW.status) THEN
        RAISE EXCEPTION 'scenario run status change % -> % is not an allowed transition', OLD.status, NEW.status USING ERRCODE = 'check_violation';
    END IF;
    IF OLD.injected AND NOT NEW.injected THEN RAISE EXCEPTION 'injected cannot be un-set' USING ERRCODE = 'check_violation'; END IF;
    IF OLD.recovered AND NOT NEW.recovered THEN RAISE EXCEPTION 'recovered cannot be un-set' USING ERRCODE = 'check_violation'; END IF;
    NEW.updated_at := now();
    RETURN NEW;
END $$ LANGUAGE plpgsql;
CREATE TRIGGER trg_scenario_runs_guard BEFORE UPDATE ON scenario_runs FOR EACH ROW EXECUTE FUNCTION scenario_runs_guard_update();
