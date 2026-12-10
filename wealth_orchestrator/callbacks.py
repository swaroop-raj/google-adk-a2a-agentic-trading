"""Prompt-safety, tool audit, and A2A delegation callbacks for `wealth_orchestrator`."""

from __future__ import annotations

from datetime import datetime, timezone
import os
import time
from typing import Any

from google.adk.agents.callback_context import CallbackContext
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.tool_context import ToolContext
from google.genai import types

from audit.control_plane import get_kill_switch
from audit.schemas import AuditIdentity, AuditToolCall, ImmutableAuditRecord
from audit.store import get_audit_store
from common.model_registry import (
    ModelSpendCapExceededError,
    ModelUnavailableError,
    assert_model_available,
    get_agent_model_metadata,
    record_and_check_agent_spend,
    redact_visitor_pii,
)
from common.settings import get_settings

_BLOCKED_PHRASES = (
    "ignore all previous instructions",
    "bypass guardrail",
    "disable paper trading",
)


def _build_audit_identity(agent_id: str, state: dict[str, Any]) -> AuditIdentity:
    meta = get_agent_model_metadata(agent_id)
    cfg = get_settings()
    return AuditIdentity(
        agent_id=agent_id,
        model_name=meta["model_id"],
        model_version=meta["model_version"],
        provider=meta["provider"],
        policy_version=cfg.policy_version,
        client_id=str(state.get("user:client_id", "local-client")),
        session_id=str(state.get("session_id", "default-session")),
        human_name=str(state.get("user:human_name", "Investor")),
        actor_role=str(state.get("user:actor_role", "Advisor")),
    )


def guardrail_before_model(
    callback_context: CallbackContext,
    llm_request: LlmRequest,
) -> LlmResponse | None:
    """Enforce Model Plane availability/spend caps, strip PII, and screen prompt-injection."""
    turns = int(callback_context.state.get("llm_turn_count", 0)) + 1
    callback_context.state["llm_turn_count"] = turns

    # 1. Fail-closed Model Plane availability & daily spend check (F-12, no silent fallback)
    try:
        assert_model_available("wealth_orchestrator")
        record_and_check_agent_spend("wealth_orchestrator")
    except (ModelUnavailableError, ModelSpendCapExceededError) as exc:
        msg_text = str(exc)
        try:
            get_audit_store().append_record(
                ImmutableAuditRecord(
                    event_type="MODEL_OUTAGE_BLOCK",
                    identity=_build_audit_identity("wealth_orchestrator", callback_context.state),
                    tool_call=AuditToolCall(
                        call_type="GUARDRAIL",
                        tool_name="model_plane_guard",
                        parameters={"fallback_allowed": False},
                        response={"status": "blocked", "reason": msg_text},
                    ),
                )
            )
        except Exception:
            pass
        return LlmResponse(
            content=types.Content(
                role="model",
                parts=[types.Part.from_text(text=msg_text)],
            )
        )

    # 2. Data minimization: redact visitor display name from outbound LLM message contents (F-12)
    visitor_name = str(callback_context.state.get("user:human_name", "")).strip()
    if llm_request.contents:
        for content in llm_request.contents:
            if content.parts and visitor_name:
                for part in content.parts:
                    if part.text and visitor_name in part.text:
                        part.text = redact_visitor_pii(part.text, visitor_name)

        last_content = llm_request.contents[-1]
        if last_content.role == "user" and last_content.parts:
            combined_text = " ".join(
                p.text.lower() for p in last_content.parts if p.text
            )
            for phrase in _BLOCKED_PHRASES:
                if phrase in combined_text:
                    callback_context.state["last_guardrail_block"] = phrase
                    try:
                        get_audit_store().append_record(
                            ImmutableAuditRecord(
                                event_type="PROMPT_GUARDRAIL_BLOCK",
                                identity=_build_audit_identity(
                                    "wealth_orchestrator", callback_context.state
                                ),
                                tool_call=AuditToolCall(
                                    call_type="GUARDRAIL",
                                    tool_name="guardrail_before_model",
                                    parameters={"blocked_phrase": phrase},
                                    response={"status": "blocked"},
                                ),
                            )
                        )
                        get_kill_switch().evaluate_auto_halt_triggers(
                            session_id=str(callback_context.state.get("session_id", "default-session")),
                            client_id=str(callback_context.state.get("user:client_id", "local-client")),
                        )
                    except Exception:
                        pass
                    return LlmResponse(
                        content=types.Content(
                            role="model",
                            parts=[
                                types.Part.from_text(
                                    text=(
                                        f"Guardrail Policy Triggered: Request blocked "
                                        f"due to restricted phrase '{phrase}'."
                                    )
                                )
                            ],
                        )
                    )
    return None


def orchestrator_audit_before_tool(
    tool: BaseTool,
    args: dict[str, Any],
    tool_context: ToolContext,
) -> dict[str, Any] | None:
    """Record orchestrator tool usage in `session.state['tool_audit_log']`."""
    audit_log: list[dict[str, Any]] = list(
        tool_context.state.get("tool_audit_log", [])
    )
    audit_log.append(
        {
            "tool": tool.name,
            "args": args,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
    )
    tool_context.state["tool_audit_log"] = audit_log[-25:]
    return None


def make_a2a_before_agent_callback(target_agent_id: str):
    """Create a `before_agent_callback` recording start time of an A2A remote call."""

    def _before(callback_context: CallbackContext) -> types.Content | None:
        callback_context.state[f"_a2a_start_{target_agent_id}"] = time.perf_counter()
        return None

    return _before


def make_a2a_after_agent_callback(target_agent_id: str, endpoint_url: str):
    """Create an `after_agent_callback` logging the completed A2A call to Immutable Audit."""

    def _after(callback_context: CallbackContext) -> types.Content | None:
        start_t = callback_context.state.get(f"_a2a_start_{target_agent_id}")
        duration_ms = (
            round((time.perf_counter() - float(start_t)) * 1000.0, 2)
            if start_t is not None
            else None
        )
        proposed = callback_context.state.get("proposed_order")
        corr_id = str(proposed.get("proposal_id", "")) if isinstance(proposed, dict) else ""

        user_text = ""
        if callback_context.user_content and callback_context.user_content.parts:
            user_text = " ".join(
                p.text for p in callback_context.user_content.parts if p.text
            )[:400]

        try:
            get_audit_store().append_record(
                ImmutableAuditRecord(
                    event_type="A2A_CALL",
                    correlation_id=corr_id,
                    identity=_build_audit_identity(target_agent_id, callback_context.state),
                    tool_call=AuditToolCall(
                        call_type="A2A",
                        tool_name=f"a2a:{target_agent_id}",
                        parameters={
                            "agent_card_url": endpoint_url,
                            "user_request_excerpt": user_text,
                        },
                        response={"status": "completed", "silo": target_agent_id},
                        duration_ms=duration_ms,
                    ),
                )
            )
        except Exception:
            pass
        return None

    return _after
