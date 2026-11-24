from pathlib import Path

path = Path("app/agent/orchestrator.py")
text = path.read_text(encoding="utf-8")

# ── 1. Replace build_bound_tools ────────────────────────────────────────────
start = text.find("def build_bound_tools(")
end = text.find("\n\nasync def execute_agent_for_application(", start)
assert start != -1 and end != -1, "build_bound_tools markers not found"

new_bbt = '''def build_bound_tools(
    application_id: str, session_factory: Callable[[], Session]
) -> dict[str, Callable[..., Any]]:
    """
    Binds a session *factory* and target application_id in a closure so the LLM
    cannot alter target IDs. Each DB-touching tool call opens its own short-lived
    Session — required for asyncio.to_thread because SQLAlchemy Sessions are not
    thread-safe when shared across the event-loop thread and worker threads.
    """
    state = {
        "fetched": False,
        "registry": False,
        "doc": False,
        "evaluated": False,
    }

    @external_api_retry
    def _verify_registry(**kwargs):
        result = verify_external_registry(**kwargs)
        state["registry"] = True
        return result

    @external_api_retry
    def _inspect_doc(**kwargs):
        result = inspect_uploaded_document(**kwargs)
        state["doc"] = True
        return result

    def _fetch(**kwargs):
        with session_factory() as s:
            result = fetch_submission_record(application_id, s)
        state["fetched"] = True
        return result

    def _evaluate(**kwargs):
        result = evaluate_policy_rules(**kwargs)
        state["evaluated"] = True
        return result

    def _finalize(**kwargs):
        missing = [k for k, done in state.items() if not done]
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
        with session_factory() as s:
            return finalize_case_decision(
                application_id=application_id,
                db_session=s,
                **kwargs,
            )

    return {
        "fetch_submission_record": _fetch,
        "verify_external_registry": _verify_registry,
        "inspect_uploaded_document": _inspect_doc,
        "evaluate_policy_rules": _evaluate,
        "finalize_case_decision": _finalize,
    }
'''

text = text[:start] + new_bbt + text[end:]

# ── 2. Replace execute_agent_for_application ────────────────────────────────
start = text.find("async def execute_agent_for_application(")
end = text.find("\n\nasync def process_single_job(", start)
assert start != -1 and end != -1, "execute_agent_for_application markers not found"

new_exec = '''async def execute_agent_for_application(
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
'''

text = text[:start] + new_exec + text[end:]

# ── 3. Replace process_single_job (and add _escalate_failure helper) ────────
start = text.find("async def process_single_job(")
end = text.find("\n\nasync def run_worker_loop(", start)
assert start != -1 and end != -1, "process_single_job markers not found"

new_psj = '''async def process_single_job(session_factory: Callable[[], Session]) -> bool:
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
'''

text = text[:start] + new_psj + text[end:]

# ── 4. Replace run_worker_loop (no more per-iteration session) ─────────────
start = text.find("async def run_worker_loop(")
assert start != -1, "run_worker_loop marker not found"

new_rwl = '''async def run_worker_loop(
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
'''

text = text[:start] + new_rwl

path.write_text(text, encoding="utf-8")
print(f"Patched. File size: {path.stat().st_size} bytes")
print(f"session_factory: {text.count('session_factory')} occurrences")
print(f"_escalate_failure: {text.count('_escalate_failure')} occurrences")
print(f"with session_factory(): {text.count('with session_factory()')} occurrences")