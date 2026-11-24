INSERT INTO onboarding_applications
  (applicant_name, legal_entity_name, registration_number,
   country_code, requested_limit_usd, document_url, status)
VALUES
  ('Tariq Mahmood', 'Crescent Cloud Corp', 'REG-55441',
   'AE', 12000.00, 's3://docs/cert.pdf', 'escalated_to_human');

INSERT INTO agent_case_reviews
  (application_id, risk_score, confidence_score,
   extracted_facts, policy_violations, case_memo,
   recommended_action, model_version)
SELECT
  id, 'high', 0.78,
  '{"registry": {"sanctions_hit": false, "entity_found": true, "status": "active", "domain_age_days": 420}, "document": {"is_legible": true, "extraction_confidence": 0.94, "extracted_reg_number": "REG-55441"}}'::jsonb,
  '["LIMIT_EXCEEDS_AUTO_APPROVAL_THRESHOLD"]'::jsonb,
  E'**Entity & Document Match:** Entity is active in registry; document is legible (confidence 0.94) and registration number matches.\n\n**Triggered Rules:** LIMIT_EXCEEDS_AUTO_APPROVAL_THRESHOLD\n\n**Reviewer Action Needed:** Requested limit of $12,000 exceeds the $5,000 auto-approval ceiling. Manual underwriting required.',
  'escalated_to_human',
  'gpt-4.1'
FROM onboarding_applications
WHERE registration_number = 'REG-55441'
  AND status = 'escalated_to_human';