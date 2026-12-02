"""Root Wealth Orchestrator (`adk web` Port 8000) bridging two siloed A2A agents.

- **Zero Alpaca Credentials**: `wealth_orchestrator` holds NO brokerage keys or MCP tools.
- **Advisory Silo (`RemoteA2aAgent` -> Port 8001)**: Read-only 2-step sequential portfolio & quote advisor.
- **Execution Silo (`RemoteA2aAgent` -> Port 8002)**: Guardrailed paper order executor with live quote verification.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from google.adk.agents import LlmAgent
from google.adk.agents.readonly_context import ReadonlyContext
from google.adk.agents.remote_a2a_agent import RemoteA2aAgent
from google.adk.models.base_llm import BaseLlm
from google.adk.tools.preload_memory_tool import preload_memory_tool

from .callbacks import guardrail_before_model, orchestrator_audit_before_tool
from .tools import (
    cancel_trade_proposal,
    mark_proposal_executed,
    save_investor_profile,
    stage_trade_proposal,
)

_PACKAGE_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _PACKAGE_DIR.parent
load_dotenv(_REPO_ROOT / ".env", override=False)
load_dotenv(_PACKAGE_DIR / ".env", override=True)

ADVISORY_A2A_CARD_URL = os.getenv(
    "ADVISORY_A2A_CARD_URL",
    "http://127.0.0.1:8001/.well-known/agent-card.json",
)
EXECUTION_A2A_CARD_URL = os.getenv(
    "EXECUTION_A2A_CARD_URL",
    "http://127.0.0.1:8002/.well-known/agent-card.json",
)


def resolve_adk_model() -> str | BaseLlm:
    model_id = os.getenv("ADK_MODEL", "openrouter/openai/gpt-4.1").strip()
    openrouter_key = os.getenv("OPENROUTER_API_KEY", "").strip()
    if (
        openrouter_key
        and not openrouter_key.startswith("PASTE_")
        and not model_id.startswith("openrouter/")
    ):
        model_id = f"openrouter/{model_id}"
    if "/" in model_id:
        from google.adk.models.lite_llm import LiteLlm

        return LiteLlm(model=model_id)
    return model_id


def _format_orchestrator_state(ctx: ReadonlyContext) -> str:
    risk = ctx.state.get("user:risk_tolerance", "moderate (default)")
    tickers = ctx.state.get("user:preferred_tickers", ["VOO", "QQQ", "AAPL", "MSFT"])
    cash_target = ctx.state.get("user:cash_target_pct", 20.0)
    proposed: Any = ctx.state.get("proposed_order")
    last_order: Any = ctx.state.get("last_executed_order")

    proposal_str = (
        json.dumps(proposed, indent=2)
        if isinstance(proposed, dict)
        else "None (no trade currently staged)"
    )
    last_str = (
        json.dumps(last_order, indent=2)
        if isinstance(last_order, dict)
        else "None"
    )
    return (
        "=== WEALTH ORCHESTRATOR SESSION STATE ===\n"
        f"- Investor Risk Tolerance: {risk}\n"
        f"- Preferred Tickers: {tickers}\n"
        f"- Target Cash %: {cash_target}%\n"
        f"- Staged Proposal (`proposed_order`):\n{proposal_str}\n"
        f"- Last Executed Order:\n{last_str}\n"
        "=========================================="
    )


def _orchestrator_instruction(ctx: ReadonlyContext) -> str:
    return (
        "You are `wealth_orchestrator`, the Root Wealth Advisory Coordinator (Port 8000).\n"
        "You hold NO brokerage credentials yourself; you coordinate two separately hosted "
        "A2A microservices: `allocation_silo_agent` (:8001) and `trade_silo_agent` (:8002).\n\n"
        f"{_format_orchestrator_state(ctx)}\n\n"
        "### Strict Orchestration Protocol\n"
        "1. **Investor Preferences**: When the user shares or updates risk tolerance, "
        "preferred tickers, or cash target, call `save_investor_profile`.\n"
        "2. **Portfolio Review & Allocation Advice (Delegate to `allocation_silo_agent`)**:\n"
        "   - Transfer to `allocation_silo_agent` whenever the user asks about balances, "
        "positions, quotes, portfolio allocation, or trade recommendations.\n"
        "   - When `allocation_silo_agent` returns a JSON trade proposal, call `stage_trade_proposal` "
        "to persist it in `session.state['proposed_order']`, then present the recommendation "
        "and ask the user for explicit approval (*\"Reply 'Yes, execute' to submit this paper order.\"*).\n"
        "3. **Mandatory Proposal-Before-Execution Rule**:\n"
        "   - NEVER transfer to `trade_silo_agent` if `proposed_order` is `None`.\n"
        "   - If the user asks to buy/sell directly without a staged proposal, delegate to "
        "`allocation_silo_agent` first to verify balances/quotes and stage a proposal for approval.\n"
        "4. **Human-in-the-Loop Execution (Delegate to `trade_silo_agent`)**:\n"
        "   - Only transfer to `trade_silo_agent` when `proposed_order` has `status == 'pending_approval'` "
        "AND the user has explicitly confirmed (e.g., 'Yes, execute', 'Approve').\n"
        "   - Include the exact approved parameters (`symbol`, `side`, `quantity`, `order_type`, "
        "`time_in_force`, `limit_price`) when handing off.\n"
        "   - After `trade_silo_agent` completes (or if it reports a guardrail block), call "
        "`mark_proposal_executed` (if filled/accepted) or `cancel_trade_proposal` (if declined).\n"
    )


# ---------------------------------------------------------------------------
# Remote A2A Proxies (Separate Processes on Ports 8001 & 8002)
# ---------------------------------------------------------------------------
allocation_silo_proxy = RemoteA2aAgent(
    name="allocation_silo_agent",
    description=(
        "Remote Read-Only Allocation Advisory silo (Port 8001 via A2A). "
        "Reads live Alpaca paper balances, positions, and quotes via a 2-step "
        "sequential pipeline and returns a structured trade proposal."
    ),
    agent_card=ADVISORY_A2A_CARD_URL,
)

trade_silo_proxy = RemoteA2aAgent(
    name="trade_silo_agent",
    description=(
        "Remote Guardrailed Trade Execution silo (Port 8002 via A2A). "
        "Independently re-verifies live quotes, enforces paper-only, symbol whitelist, "
        "and $1,000 notional cap guardrails, and submits approved paper orders."
    ),
    agent_card=EXECUTION_A2A_CARD_URL,
)

# ---------------------------------------------------------------------------
# Root Orchestrator Agent (Port 8000)
# ---------------------------------------------------------------------------
root_agent = LlmAgent(
    model=resolve_adk_model(),
    name="wealth_orchestrator",
    description=(
        "Root Wealth Orchestrator combining user memory/state, HITL gating, "
        "and two siloed A2A agents (`allocation_silo_agent` and `trade_silo_agent`)."
    ),
    instruction=_orchestrator_instruction,
    tools=[
        preload_memory_tool,
        save_investor_profile,
        stage_trade_proposal,
        cancel_trade_proposal,
        mark_proposal_executed,
    ],
    sub_agents=[
        allocation_silo_proxy,
        trade_silo_proxy,
    ],
    before_model_callback=guardrail_before_model,
    before_tool_callback=orchestrator_audit_before_tool,
)
