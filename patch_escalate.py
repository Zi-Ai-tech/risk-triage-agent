from pathlib import Path

path = Path("app/agent/orchestrator.py")
text = path.read_text(encoding="utf-8")

start = text.find("def escalate_on_system_failure(")
end = text.find("\n\n# ==============", start)
assert start != -1 and end != -1, "escalate_on_system_failure markers not found"

new_fn = '''def escalate_on_system_failure(
    db_session: Session, application_id: str, failure_code: str, error_detail: str
) -> None:
    """
    Fail-safe handler: ensures an application never remains stuck in 'in_progress'
    if the LLM loops, times out, or an external registry goes down.

    Race-safety: the guarded UPDATE runs first. Only if it actually transitioned
    a row (i.e. status was 'in_progress' at UPDATE time) do we insert the audit
    row. If a concurrent worker already finalized the application, the UPDATE
    matches 0 rows and we skip the INSERT — preventing duplicate audit rows.
    """
    db_session.rollback()
    try:
        # Phase 1: claim the escalation. This must succeed before we insert
        # the audit row, otherwise a concurrent finalize_case_decision could
        # have already written its own row.
        escalated = db_session.execute(
            text(
                """
                UPDATE onboarding_applications
                SET status = 'escalated_to_human',
                    locked_by_worker = NULL,
                    locked_at = NULL,
                    updated_at = NOW()
                WHERE id = :app_id
                  AND status = 'in_progress'
                RETURNING id
                """
            ),
            {"app_id": application_id},
        ).fetchone()

        if escalated is None:
            # Someone else (worker finalize or a prior escalation) already
            # transitioned this application. Skip the audit insert to avoid
            # a duplicate/contradictory record.
            db_session.commit()
            logger.info(
                "Escalation for %s skipped — already handled (code=%s)",
                application_id,
                failure_code,
            )
            return

        # Phase 2: only now record the fallback audit row.
        db_session.execute(
            text(
                """
                INSERT INTO agent_case_reviews (
                    application_id,
                    risk_score,
                    confidence_score,
                    extracted_facts,
                    policy_violations,
                    case_memo,
                    recommended_action,
                    model_version
                ) VALUES (
                    :app_id,
                    'high',
                    0.00,
                    CAST('{}' AS jsonb),
                    CAST(:violations AS jsonb),
                    :memo,
                    'escalated_to_human',
                    'system-fallback'
                )
                """
            ),
            {
                "app_id": application_id,
                "violations": json.dumps([failure_code]),
                "memo": (
                    f"**Automated Triage Incomplete ({failure_code})**\\n\\n"
                    f"The agent encountered a runtime failure and could not complete verification: "
                    f"`{error_detail[:300]}`. Manual review is required."
                ),
            },
        )
        db_session.commit()
        logger.warning(f"Escalated {application_id} due to {failure_code}")
    except Exception:
        db_session.rollback()
        logger.exception(f"Critical DB error during fallback escalation for {application_id}")
'''

text = text[:start] + new_fn + text[end:]
path.write_text(text, encoding="utf-8")
print(f"Patched. File size: {path.stat().st_size} bytes")
print(f"'RETURNING id' occurrences: {text.count('RETURNING id')}")
print(f"'escalated is None' occurrences: {text.count('escalated is None')}")
print(f"'already handled' occurrences: {text.count('already handled')}")