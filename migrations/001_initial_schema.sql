CREATE TABLE IF NOT EXISTS onboarding_applications (
    id                  BIGSERIAL PRIMARY KEY,
    applicant_name      TEXT NOT NULL,
    legal_entity_name   TEXT NOT NULL,
    registration_number TEXT NOT NULL,
    country_code        CHAR(2) NOT NULL,
    website_domain      TEXT,
    requested_limit_usd NUMERIC(14,2) NOT NULL CHECK (requested_limit_usd >= 0),
    document_url        TEXT,
    status              TEXT NOT NULL DEFAULT 'pending',
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_onboarding_applications_status
    ON onboarding_applications (status);

CREATE INDEX IF NOT EXISTS idx_onboarding_applications_country
    ON onboarding_applications (country_code);