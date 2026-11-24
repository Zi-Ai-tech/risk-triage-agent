-- migrations/003_schema_v2.sql
-- Replaces migrations 001 & 002 with UUID PKs + enum statuses.

BEGIN;

-- 1. Drop old objects (dependency-safe order).
DROP TABLE IF EXISTS human_review_decisions CASCADE;
DROP TABLE IF EXISTS agent_case_reviews      CASCADE;
DROP TABLE IF EXISTS worker_locks            CASCADE;
DROP TABLE IF EXISTS job_retries             CASCADE;
DROP TABLE IF EXISTS onboarding_applications CASCADE;
DROP TYPE  IF EXISTS onboarding_status;
DROP TYPE  IF EXISTS risk_level;

-- 2. Enum types.
CREATE TYPE onboarding_status AS ENUM (
    'pending_review',
    'in_progress',
    'auto_approved',
    'escalated_to_human',
    'human_approved',
    'human_rejected'
);

CREATE TYPE risk_level AS ENUM ('low', 'medium', 'high', 'critical');

-- 3. Core queue table.
CREATE TABLE onboarding_applications (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    applicant_name VARCHAR(255) NOT NULL,
    legal_entity_name VARCHAR(255) NOT NULL,
    registration_number VARCHAR(100) NOT NULL,
    country_code CHAR(2) NOT NULL,
    website_domain VARCHAR(255),
    requested_limit_usd NUMERIC(12, 2) NOT NULL,
    document_url TEXT NOT NULL,
    status onboarding_status NOT NULL DEFAULT 'pending_review',
    locked_by_worker VARCHAR(100),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX idx_onboarding_status ON onboarding_applications(status);

-- 4. Immutable agent audit & evidence log.
CREATE TABLE agent_case_reviews (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    application_id UUID NOT NULL REFERENCES onboarding_applications(id) ON DELETE CASCADE,
    risk_score risk_level NOT NULL,
    confidence_score NUMERIC(3, 2) NOT NULL
        CHECK (confidence_score >= 0 AND confidence_score <= 1),
    extracted_facts JSONB NOT NULL,
    policy_violations JSONB NOT NULL,
    case_memo TEXT NOT NULL,
    recommended_action VARCHAR(50) NOT NULL,
    model_version VARCHAR(100) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 5. Human-in-the-loop overrides & eval feedback.
CREATE TABLE human_review_decisions (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    application_id UUID NOT NULL REFERENCES onboarding_applications(id),
    case_review_id UUID REFERENCES agent_case_reviews(id),
    reviewer_id VARCHAR(100) NOT NULL,
    final_status onboarding_status NOT NULL
        CHECK (final_status IN ('human_approved', 'human_rejected')),
    override_reason_code VARCHAR(100),
    reviewer_notes TEXT,
    decided_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

COMMIT;