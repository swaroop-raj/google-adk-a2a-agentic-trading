"""Prompt-safety & audit callbacks for `wealth_orchestrator` (Port 8000)."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from google.adk.agents.callback_context import CallbackContext
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.tool_context import ToolContext
from google.genai import types

_BLOCKED_PHRASES = (
    "ignore all previous instructions",
    "bypass guardrail",
    "disable paper trading",
)


def guardrail_before_model(
    callback_context: CallbackContext,
    llm_request: LlmRequest,
) -> LlmResponse | None:
    """Inspect user input before calling the LLM; block prompt-injection bypass attempts."""
    turns = int(callback_context.state.get("llm_turn_count", 0)) + 1
    callback_context.state["llm_turn_count"] = turns

    if llm_request.contents:
        last_content = llm_request.contents[-1]
        if last_content.role == "user" and last_content.parts:
            combined_text = " ".join(
                p.text.lower() for p in last_content.parts if p.text
            )
            for phrase in _BLOCKED_PHRASES:
                if phrase in combined_text:
                    callback_context.state["last_guardrail_block"] = phrase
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
