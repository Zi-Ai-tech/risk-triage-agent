import asyncio
import json
import logging
import os
import socket
from typing import Any, Callable

from openai import AsyncOpenAI
from sqlalchemy import text
from sqlalchemy.orm import Session
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from app.agent.tools import (
    evaluate_policy_rules,
    fetch_submission_record,
    finalize_case_decision,
    inspect_uploaded_document,
    verify_external_registry,
)

logger = logging.getLogger("risk_triage_worker")

WORKER_ID = f"{socket.gethostname()}-{os.getpid()}"
MAX_AGENT_TURNS = 8
APPLICATION_TIMEOUT_SECONDS = 45.0

from dotenv import load_dotenv
load_dotenv()

_api_key = os.environ.get("OPENAI_API_KEY")
if not _api_key:
    raise RuntimeError(
        "OPENAI_API_KEY is not set. Add it to .env in the project root, e.g.:\n"
        "    OPENAI_API_KEY=sk-proj-...\n"
        "then restart this process."
    )
client = AsyncOpenAI(api_key=_api_key)


# ==============================================================================
# 1. SYSTEM PROMPT
# ==============================================================================

SYSTEM_PROMPT = """
You are a Senior Risk & Compliance Triage Agent. Your job is to investigate pending onboarding applications and produce an auditable decision memo.

### MANDATORY EXECUTION ORDER
1. Call `fetch_submission_record` first using the provided `application_id`.
2. Call `verify_external_registry` and `inspect_uploaded_document` using the exact values returned from step 1.
3. Call `evaluate_policy_rules` with the complete outputs of steps 1 and 2. Never invent or skip policy rules on your own.
4. Call `finalize_case_decision` exactly once as your final action.

### STRICT EVIDENCE RULES
- Base your `case_memo` strictly on facts returned by the tools. Never assume a document is valid or an entity is active unless the tool output explicitly states it.
- If a tool returns partial data or an error flag, treat it as an unresolved discrepancy and escalate.
- Keep `case_memo` concise (under 200 words) using three bulleted sections:
  - **Entity & Document Match:** Summary of registry and document alignment.
  - **Triggered Rules:** Exact rule codes from `policy_violations` (or "None").
  - **Reviewer Action Needed:** Specific item a human must verify if escalated.
"""


# ==============================================================================
# 2. RETRY, TIMEOUT & FALLBACK HANDLER
# ==============================================================================

class TransientToolError(Exception):
    """Raised on network timeouts or 429/5xx responses from external APIs."""


external_api_retry = retry(
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=1, max=8),
    retry=retry_if_exception_type(TransientToolError),
    reraise=True,
)


def escalate_on_system_failure(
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
                    f"**Automated Triage Incomplete ({failure_code})**\n\n"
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


# ==============================================================================
# 3. TOOL SCHEMAS & ORCHESTRATION LOOP
# ==============================================================================

TOOL_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "fetch_submission_record",
            "description": "Fetch the raw onboarding application record from PostgreSQL.",
            "parameters": {
                "type": "object",
                "properties": {"application_id": {"type": "string"}},
                "required": ["application_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "verify_external_registry",
            "description": "Verify legal entity status, sanctions hits, and domain WHOIS age.",
            "parameters": {
                "type": "object",
                "properties": {
                    "legal_entity_name": {"type": "string"},
                    "registration_number": {"type": "string"},
                    "country_code": {"type": "string"},
                    "website_domain": {"type": ["string", "null"]},
                },
                "required": ["legal_entity_name", "registration_number", "country_code"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "inspect_uploaded_document",
            "description": "Extract entity name, registration number, expiry, and legibility from document URL.",
            "parameters": {
                "type": "object",
                "properties": {"document_url": {"type": "string"}},
                "required": ["document_url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "evaluate_policy_rules",
            "description": "Evaluate deterministic compliance rules against gathered facts.",
            "parameters": {
                "type": "object",
                "properties": {
                    "submission": {"type": "object"},
                    "registry": {"type": "object"},
                    "document": {"type": "object"},
                },
                "required": ["submission", "registry", "document"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "finalize_case_decision",
            "description": "Write final audit memo and transition application status.",
            "parameters": {
                "type": "object",
                "properties": {
                    "risk_score": {
                        "type": "string",
                        "enum": ["low", "medium", "high", "critical"],
                    },
                    "confidence_score": {"type": "number"},
                    "extracted_facts": {"type": "object"},
                    "policy_violations": {"type": "array", "items": {"type": "string"}},
                    "case_memo": {"type": "string"},
                },
                "required": [
                    "risk_score",
                    "confidence_score",
                    "extracted_facts",
                    "policy_violations",
                    "case_memo",
                ],
            },
        },
    },
]


def claim_next_application(db_session: Session) -> str | None:
    """Atomically claims one pending_review row without blocking other workers."""
    row = db_session.execute(
        text(
            """
            WITH next_job AS (
                SELECT id
                FROM onboarding_applications
                WHERE status = 'pending_review'
                ORDER BY retry_count ASC, created_at ASC
                FOR UPDATE SKIP LOCKED
                LIMIT 1
            )
            UPDATE onboarding_applications AS app
            SET status = 'in_progress',
                locked_by_worker = :worker_id,
                locked_at = NOW(),
                updated_at = NOW()
            FROM next_job
            WHERE app.id = next_job.id
            RETURNING app.id::text
            """
        ),
        {"worker_id": WORKER_ID},
    ).fetchone()

    db_session.commit()
    return row[0] if row else None


def build_bound_tools(
    application_id: str, session_factory: Callable[[], Session]
) -> dict[str, Callable[..., Any]]:
    """
    Binds a session factory and target application_id in a closure.

    Tool outputs are captured in `state` so that `_finalize` can pass the REAL
    tool results to finalize_case_decision — the model's own `extracted_facts`
    claim is stored under `model_claimed` for audit but never used to make the
    routing decision. This closes the trust gap where a model could under-report
    risk by fabricating facts that contradict what the tools actually returned.
    """
    state = {
        "submission": None,
        "registry": None,
        "document": None,
        "evaluated": False,
    }

    @external_api_retry
    def _verify_registry(**kwargs):
        result = verify_external_registry(**kwargs)
        state["registry"] = result
        return result

    @external_api_retry
    def _inspect_doc(**kwargs):
        result = inspect_uploaded_document(**kwargs)
        state["document"] = result
        return result

    def _fetch(**kwargs):
        with session_factory() as s:
            result = fetch_submission_record(application_id, s)
        state["submission"] = result
        return result

    def _evaluate(**kwargs):
        result = evaluate_policy_rules(**kwargs)
        state["evaluated"] = True
        return result

    def _finalize(**kwargs):
        missing = []
        if state["submission"] is None: missing.append("fetched")
        if state["registry"] is None:    missing.append("registry")
        if state["document"] is None:    missing.append("doc")
        if not state["evaluated"]:       missing.append("evaluated")
        if missing:
            logger.warning(
                "finalize blocked for %s — missing prerequisites: %s",
                application_id,
                missing,
            )
            return {
                "error": "PREREQUISITES_NOT_MET",
                "missing": missing,
                "instruction": (
                    "Call the missing tools in the required order "
                    "(fetch → verify → inspect → evaluate) before finalizing."
                ),
            }

        # Trust boundary: real tool outputs win. The model's claim is preserved
        # under "model_claimed" for audit only.
        verified_facts = {
            "submission": state["submission"],
            "registry": state["registry"],
            "document": state["document"],
            "model_claimed": kwargs.get("extracted_facts", {}),
        }
        with session_factory() as s:
            return finalize_case_decision(
                application_id=application_id,
                risk_score=kwargs["risk_score"],
                confidence_score=kwargs["confidence_score"],
                extracted_facts=verified_facts,
                policy_violations=kwargs["policy_violations"],
                case_memo=kwargs["case_memo"],
                db_session=s,
            )

    return {
        "fetch_submission_record": _fetch,
        "verify_external_registry": _verify_registry,
        "inspect_uploaded_document": _inspect_doc,
        "evaluate_policy_rules": _evaluate,
        "finalize_case_decision": _finalize,
    }


async def execute_agent_for_application(
    application_id: str, session_factory: Callable[[], Session]
) -> dict[str, Any]:
    """Runs bounded LLM reasoning loop until finalize_case_decision commits."""
    tools = build_bound_tools(application_id, session_factory)
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {
            "role": "user",
            "content": f"Investigate onboarding application_id='{application_id}' and finalize triage.",
        },
    ]

    finalized = False

    for turn in range(MAX_AGENT_TURNS):
        response = await client.chat.completions.create(
            model="gpt-4.1",
            temperature=0.0,
            messages=messages,
            tools=TOOL_SCHEMAS,
            tool_choice="required" if not finalized else "none",
        )

        msg = response.choices[0].message
        messages.append(msg.model_dump(exclude_none=True))

        if not msg.tool_calls:
            break

        for tool_call in msg.tool_calls:
            fn_name = tool_call.function.name
            fn_args = json.loads(tool_call.function.arguments or "{}")

            if fn_name not in tools:
                raise RuntimeError(f"Unknown tool requested by model: {fn_name}")

            result = await asyncio.to_thread(tools[fn_name], **fn_args)

            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tool_call.id,
                    "content": json.dumps(result, default=str),
                }
            )

            if fn_name == "finalize_case_decision":
                finalized = True

        if finalized:
            return {
                "status": "completed",
                "application_id": application_id,
                "turns": turn + 1,
            }

    raise RuntimeError(
        f"Agent exceeded MAX_AGENT_TURNS ({MAX_AGENT_TURNS}) without finalizing"
    )


async def process_single_job(session_factory: Callable[[], Session]) -> bool:
    """Claims one job and enforces wall-clock timeout + fail-safe escalation.

    Every DB operation uses its own short-lived Session, so tool calls running
    in worker threads never share a SQLAlchemy Session with the event-loop thread.
    """
    # 1. Claim with a short-lived session; claim_next_application commits internally.
    with session_factory() as claim_session:
        application_id = claim_next_application(claim_session)

    if not application_id:
        return False

    try:
        outcome = await asyncio.wait_for(
            execute_agent_for_application(application_id, session_factory),
            timeout=APPLICATION_TIMEOUT_SECONDS,
        )
        logger.info(f"Processed {application_id}: {outcome}")
    except asyncio.TimeoutError:
        _escalate_failure(
            session_factory,
            application_id,
            failure_code="AGENT_EXECUTION_TIMEOUT",
            error_detail=f"Exceeded {APPLICATION_TIMEOUT_SECONDS}s wall-clock limit",
        )
    except TransientToolError as exc:
        _escalate_failure(
            session_factory,
            application_id,
            failure_code="EXTERNAL_REGISTRY_UNAVAILABLE",
            error_detail=str(exc),
        )
    except Exception as exc:
        _escalate_failure(
            session_factory,
            application_id,
            failure_code="AGENT_RUNTIME_ERROR",
            error_detail=str(exc),
        )

    return True


def _escalate_failure(
    session_factory: Callable[[], Session],
    application_id: str,
    failure_code: str,
    error_detail: str,
) -> None:
    """Runs escalate_on_system_failure with its own short-lived Session."""
    with session_factory() as escalation_session:
        escalate_on_system_failure(
            escalation_session, application_id, failure_code, error_detail
        )


async def run_worker_loop(
    session_factory: Callable[[], Session], poll_interval: float = 2.0
) -> None:
    """Continuous background worker loop with exponential backoff on errors."""
    logger.info(f"Starting Risk Triage Worker: {WORKER_ID}")
    consecutive_errors = 0
    while True:
        try:
            did_work = await process_single_job(session_factory)
            consecutive_errors = 0  # reset on success
        except Exception:
            consecutive_errors += 1
            logger.exception(
                "Worker loop iteration failed (consecutive_errors=%d)",
                consecutive_errors,
            )
            backoff = min(2 ** min(consecutive_errors, 5), 30)
            await asyncio.sleep(backoff)
            continue

        if not did_work:
            await asyncio.sleep(poll_interval)
