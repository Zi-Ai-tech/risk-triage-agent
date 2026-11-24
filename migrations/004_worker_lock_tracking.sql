BEGIN;

ALTER TABLE onboarding_applications
    ADD COLUMN locked_at TIMESTAMPTZ,
    ADD COLUMN retry_count INTEGER NOT NULL DEFAULT 0 CHECK (retry_count >= 0);

-- Partial index keeps reaper scans near-instant since only active locks are indexed
CREATE INDEX idx_onboarding_stale_locks
    ON onboarding_applications (locked_at)
    WHERE status = 'in_progress';

COMMIT;