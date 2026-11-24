import json
from datetime import date
from typing import Literal

from pydantic import BaseModel, Field
from sqlalchemy import text


# ==============================================================================
# 1. PYDANTIC OUTPUT SCHEMAS
# ==============================================================================

class ApplicationRecord(BaseModel):
    application_id: str
    applicant_name: str
    legal_entity_name: str
    registration_number: str
    country_code: str
    website_domain: str | None
    requested_limit_usd: float
    document_url: str


class RegistryVerificationResult(BaseModel):
    entity_found: bool
    registered_name: str | None
    status: Literal["active", "dissolved", "unknown"]
    sanctions_hit: bool
    domain_age_days: int | None


class DocumentExtractionResult(BaseModel):
    extracted_entity_name: str | None
    extracted_reg_number: str | None
    document_expiry_date: date | None
    is_legible: bool
    extraction_confidence: float = Field(ge=0.0, le=1.0)


class PolicyEvaluationResult(BaseModel):
    risk_score: Literal["low", "medium", "high", "critical"]
    policy_violations: list[str]
    requires_human_review: bool


# ==============================================================================
# 2. LOCAL EXTERNAL API STUBS (REPLACE WITH LIVE APIS IN PRODUCTION)
# ==============================================================================

def check_ofac_sanctions(legal_entity_name: str) -> bool:
    """Simulates OFAC/sanctions screening."""
    flagged_keywords = ("sanctioned", "vostok", "embargo", "restricted")
    return any(word in legal_entity_name.lower() for word in flagged_keywords)


def query_business_registry(registration_number: str, country_code: str) -> dict:
    """Simulates corporate registry lookup (e.g., OpenCorporates / Companies House)."""
    if registration_number.upper().startswith("INVALID"):
        return {"found": False, "name": None, "status": "dissolved"}
    return {
        "found": True,
        "name": "Verified Corporate Entity",
        "status": "active",
    }


def get_whois_age_days(website_domain: str) -> int:
    """Simulates domain WHOIS age lookup."""
    if "new" in website_domain.lower() or "temp" in website_domain.lower():
        return 10
    return 420


def run_structured_doc_parser(document_url: str) -> dict:
    """Simulates Vision/OCR extraction from uploaded PDF or ID document."""
    if "blurry" in document_url.lower():
        return {
            "extracted_entity_name": None,
            "extracted_reg_number": None,
            "document_expiry_date": None,
            "is_legible": False,
            "extraction_confidence": 0.42,
        }
    return {
        "extracted_entity_name": "Crescent Cloud Corp",
        "extracted_reg_number": "REG-55441",
        "document_expiry_date": "2029-12-31",
        "is_legible": True,
        "extraction_confidence": 0.98,
    }


# ==============================================================================
# 3. GUARDRAIL ENFORCEMENT CODE (STATE MACHINE)
# ==============================================================================

ALLOWED_AGENT_TRANSITIONS = {
    "pending_review": {"in_progress"},
    "in_progress": {"auto_approved", "escalated_to_human"},
}


def transition_application_status(
    db_session, application_id: str, target_status: str, risk_data: dict
) -> str:
    """Enforces deterministic HITL rules before committing any status change."""
    app = db_session.execute(
        text(
            """
            SELECT status, requested_limit_usd
            FROM onboarding_applications
            WHERE id = :id
            FOR UPDATE
            """
        ),
        {"id": application_id},
    ).fetchone()

    if not app:
        raise ValueError(f"Application {application_id} not found")

    if target_status not in ALLOWED_AGENT_TRANSITIONS.get(app.status, set()):
        raise PermissionError(f"Illegal transition: {app.status} -> {target_status}")

    # Hard override: Force human review regardless of what the LLM suggests
    must_escalate = (
        app.requested_limit_usd > 5000
        or risk_data["risk_score"] != "low"
        or risk_data["confidence_score"] < 0.90
        or len(risk_data["policy_violations"]) > 0
    )

    final_status = "escalated_to_human" if must_escalate else target_status

    db_session.execute(
        text(
            """
            UPDATE onboarding_applications
            SET status = :status,
                locked_by_worker = NULL,
                locked_at = NULL,
                updated_at = NOW()
            WHERE id = :id
            """
        ),
        {"status": final_status, "id": application_id},
    )
    db_session.commit()
    return final_status


# ==============================================================================
# 4. PYTHON TOOL FUNCTIONS (AGENT INTERFACE)
# ==============================================================================

def fetch_submission_record(application_id: str, db_session) -> dict:
    """Step 1: Read the raw application from the system of record."""
    row = db_session.execute(
        text(
            """
            SELECT id::text AS application_id, applicant_name, legal_entity_name,
                   registration_number, country_code, website_domain,
                   requested_limit_usd::float, document_url
            FROM onboarding_applications
            WHERE id = :id
            """
        ),
        {"id": application_id},
    ).mappings().first()

    if not row:
        raise ValueError("Application not found")
    return ApplicationRecord(**row).model_dump()


def verify_external_registry(
    legal_entity_name: str,
    registration_number: str,
    country_code: str,
    website_domain: str | None = None,
) -> dict:
    """Step 2: Cross-check corporate registry, sanctions list, and domain age."""
    sanctions_hit = check_ofac_sanctions(legal_entity_name)
    corp_data = query_business_registry(registration_number, country_code)
    domain_age = get_whois_age_days(website_domain) if website_domain else None

    result = RegistryVerificationResult(
        entity_found=corp_data["found"],
        registered_name=corp_data.get("name"),
        status=corp_data.get("status", "unknown"),
        sanctions_hit=sanctions_hit,
        domain_age_days=domain_age,
    )
    return result.model_dump()


def inspect_uploaded_document(document_url: str) -> dict:
    """Step 3: Run OCR / Vision extraction on the uploaded incorporation or ID file."""
    extracted = run_structured_doc_parser(document_url)
    return DocumentExtractionResult(**extracted).model_dump()


def evaluate_policy_rules(
    submission: dict, registry: dict, document: dict
) -> dict:
    """Step 4: Deterministic policy checks separated from LLM free-text reasoning."""
    violations: list[str] = []

    if registry["sanctions_hit"]:
        violations.append("CRITICAL_SANCTIONS_MATCH")

    if not registry["entity_found"] or registry["status"] != "active":
        violations.append("ENTITY_NOT_ACTIVE_IN_REGISTRY")

    if registry["domain_age_days"] is not None and registry["domain_age_days"] < 30:
        violations.append("DOMAIN_AGE_UNDER_30_DAYS")

    if not document["is_legible"] or document["extraction_confidence"] < 0.85:
        violations.append("LOW_DOCUMENT_CONFIDENCE")

    if (
        document["extracted_reg_number"]
        and document["extracted_reg_number"].strip().lower()
        != submission["registration_number"].strip().lower()
    ):
        violations.append("REGISTRATION_NUMBER_MISMATCH")

    if submission["requested_limit_usd"] > 5000:
        violations.append("LIMIT_EXCEEDS_AUTO_APPROVAL_THRESHOLD")

    if "CRITICAL_SANCTIONS_MATCH" in violations:
        risk = "critical"
    elif len(violations) >= 2:
        risk = "high"
    elif len(violations) == 1:
        risk = "medium"
    else:
        risk = "low"

    return PolicyEvaluationResult(
        risk_score=risk,
        policy_violations=violations,
        requires_human_review=(risk != "low"),
    ).model_dump()


def finalize_case_decision(
    application_id: str,
    risk_score: Literal["low", "medium", "high", "critical"],
    confidence_score: float,
    extracted_facts: dict,
    policy_violations: list[str],
    case_memo: str,
    db_session,
) -> dict:
    """Step 5: Persist audit memo and trigger guarded state transition."""
    recommended = (
        "auto_approved"
        if risk_score == "low" and not policy_violations
        else "escalated_to_human"
    )

    db_session.execute(
        text(
            """
            INSERT INTO agent_case_reviews (
                application_id, risk_score, confidence_score,
                extracted_facts, policy_violations, case_memo,
                recommended_action, model_version
            ) VALUES (
                :app_id, :risk, :conf, CAST(:facts AS jsonb), CAST(:violations AS jsonb),
                :memo, :rec, :model
            )
            """
        ),
        {
            "app_id": application_id,
            "risk": risk_score,
            "conf": confidence_score,
            "facts": json.dumps(extracted_facts),
            "violations": json.dumps(policy_violations),
            "memo": case_memo,
            "rec": recommended,
            "model": "gpt-4.1",
        },
    )

    final_status = transition_application_status(
        db_session=db_session,
        application_id=application_id,
        target_status=recommended,
        risk_data={
            "risk_score": risk_score,
            "confidence_score": confidence_score,
            "policy_violations": policy_violations,
        },
    )
    return {"application_id": application_id, "final_status": final_status}