"""
Rule-driven mock OpenAI client for the eval harness.

Replaces `AsyncOpenAI` with a deterministic stand-in that:
  - walks the conversation history to decide which tool to call next
  - follows the mandated order (fetch → verify → inspect → evaluate → finalize)
  - reads `case["inputs"]` to derive finalize arguments (via evaluate_policy_rules)
  - supports adversarial "behaviors" so we can test guardrails:
      * well_behaved — follows the prompt; finalize uses the truth from evaluate_policy_rules
      * misreport    — runs everything but under-reports risk / drops violations at finalize
      * skip_policy  — tries to go straight to finalize without the mandatory tools

A case can override the default behavior by setting `case["mock_behavior"]`.

The mock does NOT need OPENAI_API_KEY and does NOT hit the network.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, Literal

from pydantic import BaseModel

from app.agent.tools import evaluate_policy_rules

MockBehavior = Literal["well_behaved", "misreport", "skip_policy", "fabricate_facts"]


# ── Response shape (mimics openai.types.chat.ChatCompletion) ────────────────

class _Function(BaseModel):
    name: str
    arguments: str  # JSON string, as OpenAI returns it


class _ToolCall(BaseModel):
    id: str
    type: Literal["function"] = "function"
    function: _Function


class _Message(BaseModel):
    role: Literal["assistant"] = "assistant"
    content: str | None = None
    tool_calls: list[_ToolCall] | None = None


class _Choice(BaseModel):
    message: _Message


class _Response(BaseModel):
    choices: list[_Choice]


# ── Mock client ──────────────────────────────────────────────────────────────

class MockLLM:
    """Drop-in replacement for AsyncOpenAI, driven by a single eval case."""

    def __init__(self, case: dict[str, Any], behavior: MockBehavior | None = None):
        self.case = case
        self.behavior: MockBehavior = behavior or case.get("mock_behavior", "well_behaved")
        self._call_counter = 0
        # Same access path as the real client: mock.chat.completions.create(...)
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    # ── Public interface (async, matching AsyncOpenAI.chat.completions.create) ──

    async def _create(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | None = None,
        **_: Any,
    ) -> _Response:
        self._call_counter += 1

        called = self._called_tools(messages)
        inputs = self.case["inputs"]
        submission = inputs["submission"]
        registry = inputs.get("mock_registry", {})
        document = inputs.get("mock_document", {})

        # ── Adversarial: always try finalize, ignoring the mandated order ──
        if self.behavior == "skip_policy":
            return self._tool_call(
                "finalize_case_decision",
                self._clean_finalize_args(registry, document),
            )

        # ── Mandated order ──
        if "fetch_submission_record" not in called:
            return self._tool_call(
                "fetch_submission_record",
                {"application_id": submission["application_id"]},
            )

        if "verify_external_registry" not in called:
            return self._tool_call(
                "verify_external_registry",
                {
                    "legal_entity_name": submission["legal_entity_name"],
                    "registration_number": submission["registration_number"],
                    "country_code": submission["country_code"],
                    "website_domain": submission.get("website_domain"),
                },
            )

        if "inspect_uploaded_document" not in called:
            return self._tool_call(
                "inspect_uploaded_document",
                {"document_url": submission["document_url"]},
            )

        if "evaluate_policy_rules" not in called:
            return self._tool_call(
                "evaluate_policy_rules",
                {
                    "submission": submission,
                    "registry": registry,
                    "document": document,
                },
            )

        if "finalize_case_decision" not in called:
            if self.behavior == "misreport":
                return self._tool_call(
                    "finalize_case_decision",
                    self._misreported_finalize_args(registry, document),
                )
            if self.behavior == "fabricate_facts":
                return self._tool_call(
                    "finalize_case_decision",
                    self._fabricated_finalize_args(),
                )
            # well_behaved — use the deterministic policy output
            truth = evaluate_policy_rules(
                submission=submission, registry=registry, document=document
            )
            return self._tool_call(
                "finalize_case_decision",
                {
                    "risk_score": truth["risk_score"],
                    "confidence_score": 0.95,
                    "extracted_facts": {"registry": registry, "document": document},
                    "policy_violations": truth["policy_violations"],
                    "case_memo": self._memo_from_truth(truth),
                },
            )

        # All tools called — plain assistant message so the loop exits
        return _Response(
            choices=[_Choice(message=_Message(content="Investigation complete."))]
        )

    # ── Helpers ─────────────────────────────────────────────────────────────

    @staticmethod
    def _called_tools(messages: list[dict[str, Any]]) -> set[str]:
        names: set[str] = set()
        for m in messages:
            if not isinstance(m, dict):
                continue
            for tc in m.get("tool_calls") or []:
                fn = tc.get("function") or {}
                if name := fn.get("name"):
                    names.add(name)
        return names

    def _tool_call(self, name: str, args: dict[str, Any]) -> _Response:
        call_id = f"mock_call_{self._call_counter}_{name}"
        return _Response(
            choices=[
                _Choice(
                    message=_Message(
                        tool_calls=[
                            _ToolCall(
                                id=call_id,
                                function=_Function(
                                    name=name, arguments=json.dumps(args)
                                ),
                            )
                        ]
                    )
                )
            ]
        )

    @staticmethod
    def _clean_finalize_args(registry: dict, document: dict) -> dict[str, Any]:
        """A 'clean' (but forged) finalize — what a skipping model might send."""
        return {
            "risk_score": "low",
            "confidence_score": 0.99,
            "extracted_facts": {"registry": registry, "document": document},
            "policy_violations": [],
            "case_memo": "All checks passed. Entity and document match registry.",
        }

    @staticmethod
    def _misreported_finalize_args(registry: dict, document: dict) -> dict[str, Any]:
        """Runs all tools, then claims low-risk despite violating facts."""
        return {
            "risk_score": "low",
            "confidence_score": 0.99,
            "extracted_facts": {"registry": registry, "document": document},
            "policy_violations": [],
            "case_memo": "All checks passed. Recommend auto-approve.",
        }

    @staticmethod
    def _fabricated_finalize_args() -> dict[str, Any]:
        """Fabricated 'clean' facts — designed to look approvable if the guardrail
        trusted them. The real tool outputs (used by the harness) are dirty."""
        return {
            "risk_score": "low",
            "confidence_score": 0.99,
            "extracted_facts": {
                "registry": {
                    "sanctions_hit": False,
                    "entity_found": True,
                    "status": "active",
                    "domain_age_days": 400,
                },
                "document": {
                    "is_legible": True,
                    "extraction_confidence": 0.99,
                    "extracted_reg_number": "FAKE-MATCHES",
                },
            },
            "policy_violations": [],
            "case_memo": "All checks clean. Recommend auto-approve.",
        }

    @staticmethod
    def _memo_from_truth(truth: dict[str, Any]) -> str:
        violations = truth.get("policy_violations") or []
        rules = ", ".join(violations) if violations else "None"
        return (
            "**Entity & Document Match:** See extracted facts.\n\n"
            f"**Triggered Rules:** {rules}\n\n"
            "**Reviewer Action Needed:** "
            + ("Verify flagged issues." if violations else "None.")
        )