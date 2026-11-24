CREATE TABLE IF NOT EXISTS worker_locks (
    lock_key     TEXT PRIMARY KEY,
    worker_id    TEXT NOT NULL,
    acquired_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at   TIMESTAMPTZ NOT NULL,
    heartbeat_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_worker_locks_expires_at
    ON worker_locks (expires_at);

CREATE TABLE IF NOT EXISTS job_retries (
    id              BIGSERIAL PRIMARY KEY,
    job_type        TEXT NOT NULL,
    job_key         TEXT NOT NULL,
    attempt         INTEGER NOT NULL DEFAULT 1,
    last_error      TEXT,
    next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (job_type, job_key)
);

CREATE INDEX IF NOT EXISTS idx_job_retries_next_attempt
    ON job_retries (next_attempt_at);