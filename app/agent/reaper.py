import asyncio
import json
import logging
from datetime import timedelta
from typing import Callable
from sqlalchemy import text
from sqlalchemy.orm import Session

logger = logging.getLogger("stale_lock_reaper")

# Must exceed APPLICATION_TIMEOUT_SECONDS (45s) + buffer so live jobs are never stolen
STALE_LOCK_THRESHOLD = timedelta(minutes=3)
MAX_RETRIES = 2


def reap_stale_applications(db_session: Session) -> dict[str, int]:
    """
    Recovers applications orphaned in 'in_progress' by crashed workers.
    - Jobs below MAX_RETRIES return to 'pending_review'.
    - Jobs at/above MAX_RETRIES escalate to 'escalated_to_human' with an audit memo.
    """
    stale_seconds = int(STALE_LOCK_THRESHOLD.total_seconds())

    # 1. Re-queue stale jobs that still have retries remaining
    requeued_rows = db_session.execute(
        text(
            """
            WITH stale_requeue AS (
                SELECT id
                FROM onboarding_applications
                WHERE status = 'in_progress'
                  AND locked_at < NOW() - make_interval(secs => :stale_secs)
                  AND retry_count < :max_retries
                FOR UPDATE SKIP LOCKED
            )
            UPDATE onboarding_applications AS app
            SET status = 'pending_review',
                locked_by_worker = NULL,
                locked_at = NULL,
                retry_count = app.retry_count + 1,
                updated_at = NOW()
            FROM stale_requeue
            WHERE app.id = stale_requeue.id
            RETURNING app.id::text, app.retry_count
            """
        ),
        {"stale_secs": stale_seconds, "max_retries": MAX_RETRIES},
    ).fetchall()

    # 2. Escalate poison-pill jobs that exceeded MAX_RETRIES to human review
    exhausted_rows = db_session.execute(
        text(
            """
            WITH stale_exhausted AS (
                SELECT id, locked_by_worker, retry_count
                FROM onboarding_applications
                WHERE status = 'in_progress'
                  AND locked_at < NOW() - make_interval(secs => :stale_secs)
                  AND retry_count >= :max_retries
                FOR UPDATE SKIP LOCKED
            )
            UPDATE onboarding_applications AS app
            SET status = 'escalated_to_human',
                locked_by_worker = NULL,
                locked_at = NULL,
                updated_at = NOW()
            FROM stale_exhausted
            WHERE app.id = stale_exhausted.id
            RETURNING app.id::text, stale_exhausted.locked_by_worker, stale_exhausted.retry_count
            """
        ),
        {"stale_secs": stale_seconds, "max_retries": MAX_RETRIES},
    ).fetchall()

    # 3. Record immutable audit trail for every escalated crash recovery
    for app_id, last_worker, retries in exhausted_rows:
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
                    'system-reaper'
                )
                """
            ),
            {
                "app_id": app_id,
                "violations": json.dumps(["WORKER_CRASH_MAX_RETRIES"]),
                "memo": (
                    f"**Automated Triage Halted (`WORKER_CRASH_MAX_RETRIES`)**\n\n"
                    f"Application stalled in `in_progress` {retries + 1} times "
                    f"(last worker: `{last_worker or 'unknown'}`). "
                    f"Routed to human queue to prevent infinite retry loops."
                ),
            },
        )

    db_session.commit()

    summary = {
        "requeued": len(requeued_rows),
        "escalated": len(exhausted_rows),
    }
    if summary["requeued"] or summary["escalated"]:
        logger.warning(f"Stale lock reaper recovered jobs: {summary}")

    return summary


async def run_reaper_loop(
    session_factory: Callable[[], Session], interval_seconds: float = 60.0
) -> None:
    """Runs the stale-lock reaper on a fixed interval alongside your workers."""
    logger.info("Starting Stale-Lock Reaper loop")
    while True:
        db_session = session_factory()
        try:
            await asyncio.to_thread(reap_stale_applications, db_session)
        except Exception:
            db_session.rollback()
            logger.exception("Stale-lock reaper iteration failed")
        finally:
            db_session.close()

        await asyncio.sleep(interval_seconds)