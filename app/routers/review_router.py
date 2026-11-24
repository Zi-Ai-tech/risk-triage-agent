import os
from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, status
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.database import get_db


# ==============================================================================
# 1. PYDANTIC REQUEST & RESPONSE MODELS
# ==============================================================================

class EscalatedQueueItem(BaseModel):
    application_id: UUID
    legal_entity_name: str
    country_code: str
    requested_limit_usd: float
    risk_score: Literal["low", "medium", "high", "critical"] | None
    confidence_score: float | None
    policy_violations: list[str]
    created_at: datetime
    updated_at: datetime


class AgentReviewDetail(BaseModel):
    case_review_id: UUID
    risk_score: Literal["low", "medium", "high", "critical"]
    confidence_score: float
    extracted_facts: dict[str, Any]
    policy_violations: list[str]
    case_memo: str
    recommended_action: str
    model_version: str
    created_at: datetime


class CaseInspectionResponse(BaseModel):
    application_id: UUID
    applicant_name: str
    legal_entity_name: str
    registration_number: str
    country_code: str
    website_domain: str | None
    requested_limit_usd: float
    document_url: str
    status: str
    created_at: datetime
    latest_agent_review: AgentReviewDetail | None
    previous_human_decisions: list[dict[str, Any]]


class HumanDecisionRequest(BaseModel):
    decision: Literal["human_approved", "human_rejected"]
    override_reason_code: Literal[
        "FALSE_POSITIVE_NAME_MATCH",
        "VERIFIED_MANUAL_DOCUMENT",
        "ACCEPTABLE_DOMAIN_AGE_EXCEPTION",
        "HIGH_LIMIT_MANUALLY_UNDERWRITTEN",
        "CONFIRMED_POLICY_VIOLATION",
        "FRAUD_OR_SANCTIONS_CONFIRMED",
        "UNREADABLE_DOCUMENT_REJECTED",
    ]
    reviewer_notes: str = Field(min_length=10, max_length=2000)

    @model_validator(mode="after")
    def validate_reason_alignment(self) -> "HumanDecisionRequest":
        approval_codes = {
            "FALSE_POSITIVE_NAME_MATCH",
            "VERIFIED_MANUAL_DOCUMENT",
            "ACCEPTABLE_DOMAIN_AGE_EXCEPTION",
            "HIGH_LIMIT_MANUALLY_UNDERWRITTEN",
        }
        if self.decision == "human_approved" and self.override_reason_code not in approval_codes:
            raise ValueError(
                f"Reason code '{self.override_reason_code}' is invalid for 'human_approved'."
            )
        if self.decision == "human_rejected" and self.override_reason_code in approval_codes:
            raise ValueError(
                f"Reason code '{self.override_reason_code}' is invalid for 'human_rejected'."
            )
        return self


class HumanDecisionResponse(BaseModel):
    application_id: UUID
    decision_id: UUID
    final_status: Literal["human_approved", "human_rejected"]
    reviewer_id: str
    decided_at: datetime


# ==============================================================================
# 2. FASTAPI ROUTER & ENDPOINTS
# ==============================================================================

router = APIRouter(prefix="/api/v1/reviews", tags=["Human Review & HITL"])


_API_KEY_CACHE: dict[str, str] | None = None


def _load_api_keys() -> dict[str, str]:
    """Parse REVIEWER_API_KEYS='token1:alice,token2:bob' into {token: reviewer_id}."""
    raw = os.environ.get("REVIEWER_API_KEYS", "")
    parsed: dict[str, str] = {}
    for entry in raw.split(","):
        entry = entry.strip()
        if not entry:
            continue
        if ":" not in entry:
            raise RuntimeError(
                f"REVIEWER_API_KEYS entry malformed: {entry!r}. "
                "Expected 'token:reviewer_id' pairs separated by commas."
            )
        token, reviewer_id = entry.split(":", 1)
        token, reviewer_id = token.strip(), reviewer_id.strip()
        if not token or not reviewer_id:
            raise RuntimeError(
                f"REVIEWER_API_KEYS entry has empty token or reviewer_id: {entry!r}"
            )
        parsed[token] = reviewer_id
    return parsed


def get_current_reviewer(
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
) -> str:
    """
    Validates `Authorization: Bearer <token>` against REVIEWER_API_KEYS.
    Returns the reviewer_id associated with the token — this is what gets
    recorded in human_review_decisions.reviewer_id, so it's an authoritative
    identity, not a client-supplied header value.
    """
    global _API_KEY_CACHE
    if _API_KEY_CACHE is None:
        _API_KEY_CACHE = _load_api_keys()
        if not _API_KEY_CACHE:
            raise RuntimeError(
                "REVIEWER_API_KEYS is empty. Add it to .env, e.g. "
                "REVIEWER_API_KEYS='devtoken:alice'"
            )

    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or malformed Authorization header. Expected 'Bearer <token>'.",
        )

    token = authorization[len("Bearer "):].strip()
    reviewer_id = _API_KEY_CACHE.get(token)
    if reviewer_id is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid API token.",
        )
    return reviewer_id


@router.get("/escalated", response_model=list[EscalatedQueueItem])
def list_escalated_cases(
    db: Session = Depends(get_db),
    reviewer_id: str = Depends(get_current_reviewer),
    risk_filter: Literal["low", "medium", "high", "critical"] | None = Query(default=None),
    limit: int = Query(default=25, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
):
    """
    Lists applications awaiting human sign-off, ordered by highest risk severity
    and longest wait time.
    """
    query = """
        SELECT DISTINCT ON (app.id)
            app.id AS application_id,
            app.legal_entity_name,
            app.country_code,
            CAST(app.requested_limit_usd AS float) AS requested_limit_usd,
            rev.risk_score,
            CAST(rev.confidence_score AS float) AS confidence_score,
            COALESCE(rev.policy_violations, CAST('[]' AS jsonb)) AS policy_violations,
            app.created_at,
            app.updated_at
        FROM onboarding_applications app
        LEFT JOIN agent_case_reviews rev
            ON rev.application_id = app.id
        WHERE app.status = 'escalated_to_human'
          AND (
                CAST(:risk_filter AS text) IS NULL
                OR CAST(rev.risk_score AS text) = CAST(:risk_filter AS text))
                ORDER BY app.id, rev.created_at DESC
    """

    wrapped_query = f"""
        SELECT * FROM ({query}) sub
        ORDER BY
            CASE risk_score
                WHEN 'critical' THEN 1
                WHEN 'high' THEN 2
                WHEN 'medium' THEN 3
                WHEN 'low' THEN 4
                ELSE 5
            END ASC,
            updated_at ASC
        LIMIT :limit OFFSET :offset
    """

    rows = db.execute(
        text(wrapped_query),
        {"risk_filter": risk_filter, "limit": limit, "offset": offset},
    ).mappings().all()

    return [EscalatedQueueItem(**row) for row in rows]


@router.get("/{application_id}", response_model=CaseInspectionResponse)
def inspect_case_details(
    application_id: UUID,
    db: Session = Depends(get_db),
    reviewer_id: str = Depends(get_current_reviewer),
):
    """
    Fetches complete application details, the latest agent case review memo,
    extracted JSON facts, and any prior human review history.
    """
    app_row = db.execute(
        text(
            """
            SELECT
                id AS application_id,
                applicant_name,
                legal_entity_name,
                registration_number,
                country_code,
                website_domain,
                requested_limit_usd::float AS requested_limit_usd,
                document_url,
                status,
                created_at
            FROM onboarding_applications
            WHERE id = :app_id
            """
        ),
        {"app_id": str(application_id)},
    ).mappings().first()

    if not app_row:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Application {application_id} not found.",
        )

    review_row = db.execute(
        text(
            """
            SELECT
                id AS case_review_id,
                risk_score,
                confidence_score::float AS confidence_score,
                extracted_facts,
                policy_violations,
                case_memo,
                recommended_action,
                model_version,
                created_at
            FROM agent_case_reviews
            WHERE application_id = :app_id
            ORDER BY created_at DESC
            LIMIT 1
            """
        ),
        {"app_id": str(application_id)},
    ).mappings().first()

    history_rows = db.execute(
        text(
            """
            SELECT
                id AS decision_id,
                reviewer_id,
                final_status,
                override_reason_code,
                reviewer_notes,
                decided_at
            FROM human_review_decisions
            WHERE application_id = :app_id
            ORDER BY decided_at DESC
            """
        ),
        {"app_id": str(application_id)},
    ).mappings().all()

    return CaseInspectionResponse(
        **app_row,
        latest_agent_review=AgentReviewDetail(**review_row) if review_row else None,
        previous_human_decisions=[dict(r) for r in history_rows],
    )


@router.post("/{application_id}/decision", response_model=HumanDecisionResponse)
def submit_human_decision(
    application_id: UUID,
    payload: HumanDecisionRequest,
    db: Session = Depends(get_db),
    reviewer_id: str = Depends(get_current_reviewer),
):
    """
    Atomically records a human reviewer's approve/reject override and updates
    the application status. Prevents double-decisions via row-level locking.
    """
    try:
        # 1. Lock the application row to prevent two reviewers submitting simultaneously
        app_row = db.execute(
            text(
                """
                SELECT id, status
                FROM onboarding_applications
                WHERE id = :app_id
                FOR UPDATE
                """
            ),
            {"app_id": str(application_id)},
        ).mappings().first()

        if not app_row:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Application {application_id} not found.",
            )

        if app_row["status"] != "escalated_to_human":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"Application is currently '{app_row['status']}' and cannot be decided. "
                    "Only 'escalated_to_human' cases can receive a human decision."
                ),
            )

        # 2. Fetch the latest agent review ID to link the override feedback
        latest_review = db.execute(
            text(
                """
                SELECT id
                FROM agent_case_reviews
                WHERE application_id = :app_id
                ORDER BY created_at DESC
                LIMIT 1
                """
            ),
            {"app_id": str(application_id)},
        ).fetchone()

        case_review_id = str(latest_review[0]) if latest_review else None

        # 3. Insert immutable human decision record
        decision_row = db.execute(
            text(
                """
                INSERT INTO human_review_decisions (
                    application_id,
                    case_review_id,
                    reviewer_id,
                    final_status,
                    override_reason_code,
                    reviewer_notes
                ) VALUES (
                    :app_id,
                    :review_id,
                    :reviewer_id,
                    :final_status,
                    :reason_code,
                    :notes
                )
                RETURNING id AS decision_id, decided_at
                """
            ),
            {
                "app_id": str(application_id),
                "review_id": case_review_id,
                "reviewer_id": reviewer_id,
                "final_status": payload.decision,
                "reason_code": payload.override_reason_code,
                "notes": payload.reviewer_notes,
            },
        ).mappings().first()

        # 4. Transition system-of-record status
        db.execute(
            text(
                """
                UPDATE onboarding_applications
                SET status = :final_status,
                    updated_at = NOW()
                WHERE id = :app_id
                """
            ),
            {
                "final_status": payload.decision,
                "app_id": str(application_id),
            },
        )

        db.commit()

        return HumanDecisionResponse(
            application_id=application_id,
            decision_id=decision_row["decision_id"],
            final_status=payload.decision,
            reviewer_id=reviewer_id,
            decided_at=decision_row["decided_at"],
        )

    except HTTPException:
        db.rollback()
        raise
    except Exception as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to record review decision: {str(exc)}",
        )