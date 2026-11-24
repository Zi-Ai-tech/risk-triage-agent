"""Human-facing dashboard for the risk triage system.

Auth: bearer-token-equivalent via an HttpOnly cookie. The login form takes
the same token that would go in `Authorization: Bearer <token>` for the JSON
API; validates it against REVIEWER_API_KEYS; sets a cookie containing the
token; every subsequent request re-validates the token against the same map.
Invalidating a reviewer = remove their token from .env (they get logged out
on next request).
"""

import os
from pathlib import Path
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.database import get_db

router = APIRouter(prefix="/dashboard", tags=["Dashboard"])

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

COOKIE_NAME = "rt_dashboard_token"
COOKIE_MAX_AGE = 7 * 24 * 60 * 60  # 7 days

APPROVAL_CODES = [
    ("FALSE_POSITIVE_NAME_MATCH", "False positive name match"),
    ("VERIFIED_MANUAL_DOCUMENT", "Verified by manual document review"),
    ("ACCEPTABLE_DOMAIN_AGE_EXCEPTION", "Acceptable domain age exception"),
    ("HIGH_LIMIT_MANUALLY_UNDERWRITTEN", "High limit manually underwritten"),
]
REJECTION_CODES = [
    ("CONFIRMED_POLICY_VIOLATION", "Confirmed policy violation"),
    ("FRAUD_OR_SANCTIONS_CONFIRMED", "Fraud or sanctions confirmed"),
    ("UNREADABLE_DOCUMENT_REJECTED", "Unreadable document"),
]


# ── Auth ────────────────────────────────────────────────────────────────────

class NotLoggedIn(Exception):
    """Raised when cookie is missing or invalid — handled in main.py."""
    def __init__(self, next_path: str = "/dashboard/"):
        self.next_path = next_path


def _load_api_keys() -> dict[str, str]:
    raw = os.environ.get("REVIEWER_API_KEYS", "")
    parsed: dict[str, str] = {}
    for entry in raw.split(","):
        entry = entry.strip()
        if not entry or ":" not in entry:
            continue
        token, rid = entry.split(":", 1)
        parsed[token.strip()] = rid.strip()
    return parsed


def _reviewer_or_raise(request: Request) -> str:
    token = request.cookies.get(COOKIE_NAME)
    if not token:
        raise NotLoggedIn(request.url.path)
    rid = _load_api_keys().get(token)
    if not rid:
        raise NotLoggedIn(request.url.path)
    return rid


# ── Login / logout ──────────────────────────────────────────────────────────

@router.get("/login", response_class=HTMLResponse)
def login_form(request: Request, next: str = "/dashboard/") -> HTMLResponse:
    return templates.TemplateResponse(
        request,
        "login.html",
        {"request": request, "error": None, "next_path": next},
    )


@router.post("/login")
def login_submit(
    request: Request,
    token: Annotated[str, Form()],
    next: Annotated[str, Form()] = "/dashboard/",
) -> RedirectResponse:
    rid = _load_api_keys().get(token.strip())
    if not rid:
        return templates.TemplateResponse(
            request,
            "login.html",
            {"request": request, "error": "Invalid token.", "next_path": next},
            status_code=401,
        )
    target = next if next.startswith("/dashboard/") else "/dashboard/"
    response = RedirectResponse(url=target, status_code=303)
    response.set_cookie(
        key=COOKIE_NAME,
        value=token.strip(),
        max_age=COOKIE_MAX_AGE,
        httponly=True,
        samesite="lax",
        # secure=True is required for HTTPS in production:
        secure=False,
        path="/",
    )
    return response


@router.get("/logout")
def logout() -> RedirectResponse:
    response = RedirectResponse(url="/dashboard/login", status_code=303)
    response.delete_cookie(COOKIE_NAME, path="/")
    return response


# ── Queue ───────────────────────────────────────────────────────────────────

@router.get("/", response_class=HTMLResponse)
def queue_view(
    request: Request,
    risk: str | None = None,
    db: Session = Depends(get_db),
) -> HTMLResponse:
    reviewer = _reviewer_or_raise(request)

    risk_filter = risk if risk in {"critical", "high", "medium", "low"} else None

    rows = db.execute(
        text(
            """
            WITH ranked AS (
                SELECT DISTINCT ON (app.id)
                    app.id::text AS application_id,
                    app.legal_entity_name,
                    app.country_code,
                    CAST(app.requested_limit_usd AS float) AS requested_limit_usd,
                    rev.risk_score,
                    CAST(rev.confidence_score AS float) AS confidence_score,
                    COALESCE(rev.policy_violations, CAST('[]' AS jsonb)) AS policy_violations,
                    app.updated_at
                FROM onboarding_applications app
                LEFT JOIN agent_case_reviews rev
                    ON rev.application_id = app.id
                WHERE app.status = 'escalated_to_human'
                  AND (CAST(:risk_filter AS text) IS NULL
                       OR CAST(rev.risk_score AS text) = CAST(:risk_filter AS text))
                ORDER BY app.id, rev.created_at DESC
            )
            SELECT * FROM ranked
            ORDER BY
                CASE risk_score
                    WHEN 'critical' THEN 1
                    WHEN 'high' THEN 2
                    WHEN 'medium' THEN 3
                    WHEN 'low' THEN 4
                    ELSE 5
                END ASC,
                updated_at ASC
            LIMIT 100
            """
        ),
        {"risk_filter": risk_filter},
    ).mappings().all()

    return templates.TemplateResponse(
        request,
        "queue.html",
        {
            "request": request,
            "reviewer_id": reviewer,
            "cases": [dict(r) for r in rows],
            "risk_filter": risk_filter,
        },
    )


# ── Case detail ─────────────────────────────────────────────────────────────

@router.get("/case/{app_id}", response_class=HTMLResponse)
def case_view(
    request: Request,
    app_id: UUID,
    error: str | None = None,
    db: Session = Depends(get_db),
) -> HTMLResponse:
    reviewer = _reviewer_or_raise(request)

    app_row = db.execute(
        text(
            """
            SELECT
                id::text AS application_id,
                applicant_name,
                legal_entity_name,
                registration_number,
                country_code,
                website_domain,
                CAST(requested_limit_usd AS float) AS requested_limit_usd,
                document_url,
                status::text AS status,
                created_at,
                updated_at
            FROM onboarding_applications
            WHERE id = :app_id
            """
        ),
        {"app_id": str(app_id)},
    ).mappings().first()

    if not app_row:
        raise NotLoggedIn("/dashboard/")  # fallback — will redirect

    review_row = db.execute(
        text(
            """
            SELECT
                risk_score::text AS risk_score,
                CAST(confidence_score AS float) AS confidence_score,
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
        {"app_id": str(app_id)},
    ).mappings().first()

    history_rows = db.execute(
        text(
            """
            SELECT reviewer_id, final_status::text AS final_status,
                   override_reason_code, reviewer_notes, decided_at
            FROM human_review_decisions
            WHERE application_id = :app_id
            ORDER BY decided_at DESC
            """
        ),
        {"app_id": str(app_id)},
    ).mappings().all()

    return templates.TemplateResponse(
        request,
        "case.html",
        {
            "request": request,
            "reviewer_id": reviewer,
            "case": dict(app_row),
            "review": dict(review_row) if review_row else None,
            "prior_decisions": [dict(r) for r in history_rows],
            "approval_codes": APPROVAL_CODES,
            "rejection_codes": REJECTION_CODES,
            "error": error,
        },
    )


# ── Decision submission ─────────────────────────────────────────────────────

@router.post("/case/{app_id}/decide")
def case_decide(
    request: Request,
    app_id: UUID,
    decision: Annotated[str, Form()],
    reason_code: Annotated[str, Form()],
    notes: Annotated[str, Form()],
    db: Session = Depends(get_db),
) -> RedirectResponse:
    reviewer = _reviewer_or_raise(request)

    approval_codes = {c for c, _ in APPROVAL_CODES}
    rejection_codes = {c for c, _ in REJECTION_CODES}

    if decision not in {"human_approved", "human_rejected"}:
        return RedirectResponse(url=f"/dashboard/case/{app_id}?error=Invalid+decision", status_code=303)
    if decision == "human_approved" and reason_code not in approval_codes:
        return RedirectResponse(
            url=f"/dashboard/case/{app_id}?error=Reason+code+must+be+an+approval+reason",
            status_code=303,
        )
    if decision == "human_rejected" and reason_code not in rejection_codes:
        return RedirectResponse(
            url=f"/dashboard/case/{app_id}?error=Reason+code+must+be+a+rejection+reason",
            status_code=303,
        )
    if len(notes.strip()) < 10:
        return RedirectResponse(
            url=f"/dashboard/case/{app_id}?error=Notes+must+be+at+least+10+characters",
            status_code=303,
        )

    try:
        # Row lock prevents two reviewers submitting concurrently
        app_row = db.execute(
            text("SELECT status::text AS status FROM onboarding_applications WHERE id = :id FOR UPDATE"),
            {"id": str(app_id)},
        ).mappings().first()

        if not app_row or app_row["status"] != "escalated_to_human":
            db.rollback()
            return RedirectResponse(url=f"/dashboard/case/{app_id}", status_code=303)

        latest_review = db.execute(
            text("SELECT id FROM agent_case_reviews WHERE application_id = :id ORDER BY created_at DESC LIMIT 1"),
            {"id": str(app_id)},
        ).first()

        db.execute(
            text(
                """
                INSERT INTO human_review_decisions
                    (application_id, case_review_id, reviewer_id,
                     final_status, override_reason_code, reviewer_notes)
                VALUES
                    (:app_id, :review_id, :reviewer_id,
                     :final_status, :reason_code, :notes)
                """
            ),
            {
                "app_id": str(app_id),
                "review_id": str(latest_review[0]) if latest_review else None,
                "reviewer_id": reviewer,
                "final_status": decision,
                "reason_code": reason_code,
                "notes": notes.strip(),
            },
        )

        db.execute(
            text(
                """
                UPDATE onboarding_applications
                SET status = :final_status, updated_at = NOW()
                WHERE id = :id
                """
            ),
            {"final_status": decision, "id": str(app_id)},
        )
        db.commit()
    except Exception:
        db.rollback()
        raise

    return RedirectResponse(url="/dashboard/", status_code=303)