"""Key-Free Execution Agent (Port 8002) — Plans leg sequencing and calls Commit Gateway (`F-11`).

Holds ZERO broker trading credentials and ZERO direct MCP order tools. Its sole tool is
`request_action`, which delegates deterministic verification and broker commit to `execution_gateway`.
"""

from __future__ import annotations

from pathlib import Path

from dotenv import load_dotenv
from google.adk.agents import LlmAgent
from google.adk.agents.callback_context import CallbackContext
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types

from common.model_registry import (
    ModelSpendCapExceededError,
    ModelUnavailableError,
    assert_model_available,
    record_and_check_agent_spend,
    resolve_agent_llm,
)

from .tools import request_action

_PACKAGE_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _PACKAGE_DIR.parent
load_dotenv(_REPO_ROOT / ".env", override=False)
load_dotenv(_PACKAGE_DIR / ".env", override=True)


def resolve_adk_model() -> str | BaseLlm:
    return resolve_agent_llm("trade_silo_agent")


def _execution_model_guard(
    callback_context: CallbackContext,
    llm_request: LlmRequest,
) -> LlmResponse | None:
    """Fail-closed Model Plane check for Execution Agent (`F-12`, zero silent fallback)."""
    del callback_context, llm_request
    try:
        assert_model_available("trade_silo_agent")
        record_and_check_agent_spend("trade_silo_agent")
    except (ModelUnavailableError, ModelSpendCapExceededError) as exc:
        return LlmResponse(
            content=types.Content(
                role="model",
                parts=[types.Part.from_text(text=str(exc))],
            )
        )
    return None


def build_execution_agent() -> LlmAgent:
    """Create a fresh key-free Execution `LlmAgent` with only `request_action` Commit Gateway tool."""
    return LlmAgent(
        model=resolve_adk_model(),
        name="trade_silo_agent",
        description=root_agent.description,
        instruction=root_agent.instruction,
        tools=[request_action],
        before_model_callback=_execution_model_guard,
    )


root_agent = LlmAgent(
    model=resolve_adk_model(),
    name="trade_silo_agent",
    description=(
        "Key-free Execution Planning Agent (:8002). Sequences approved ActionPlan legs, "
        "handles broker rejections or partial fills, holds zero broker credentials, and "
        "submits actions exclusively via `request_action` to the Deterministic Commit Gateway."
    ),
    instruction=(
        "You are `trade_silo_agent` (`Execution Agent`), operating in the ACT duty zone of "
        "Keystone | Governed Agentic Trading.\n"
        "You hold NO broker credentials and have NO direct order-placement tools. Your sole tool "
        "is `request_action`, which sends each requested action to the Deterministic Commit Gateway.\n\n"
        "### Execution Protocol (Zero Emojis, Institutional Clarity)\n"
        "1. Extract `plan_id`, `session_id`, and each approved leg (`leg_id`, `symbol`, `side`, "
        "`quantity`, `order_type`, `time_in_force`, `limit_price`) from the incoming A2A request.\n"
        "2. For each leg in sequence (respecting `depends_on`), call `request_action` with "
        "`action_type='place_order'` and the exact approved leg fields.\n"
        "3. Inspect the `GatewayVerdict` returned by `request_action`:\n"
        "   - If `allowed == True` (`code == 'COMMITTED'`): report the `client_order_id`, "
        "`broker_order_id`, `display_status`, verified quote price, and policy version.\n"
        "   - If `allowed == False` (`HALTED`, `ACTION_NOT_IN_CATALOG`, `OUTSIDE_APPROVED_PLAN`, "
        "`NOTIONAL_CAP_EXCEEDED`, `DUPLICATE_ORDER`, `APPROVAL_REQUIRED`, etc.): do NOT retry "
        "blocked policy/duplicate/plan decisions. Report the exact `code`, `deciding_control`, "
        "`owner`, and `reason` so the person can review or re-approve on the Order Ticket.\n"
        "4. Keep your summary concise and free of emojis or raw JSON dumps."
    ),
    tools=[request_action],
    before_model_callback=_execution_model_guard,
)
