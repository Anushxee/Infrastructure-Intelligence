-- Record when the injected fault is physically deactivated, separately from
-- ended_at, which records completion of recovery verification.
-- Historical runs are intentionally left NULL: their true deactivation time
-- cannot be reconstructed reliably from ended_at.
ALTER TABLE fault_injection_runs
    ADD COLUMN IF NOT EXISTS fault_ended_at TIMESTAMPTZ;

CREATE INDEX IF NOT EXISTS idx_fault_runs_verified_fault_interval
ON fault_injection_runs(target_id, started_at, fault_ended_at)
WHERE status='RECOVERY_VERIFIED' AND fault_ended_at IS NOT NULL;
