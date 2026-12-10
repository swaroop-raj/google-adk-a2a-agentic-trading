"""Root Wealth Orchestrator bridging two siloed A2A agents with Deterministic Controls.

- **Zero Alpaca Credentials**: `wealth_orchestrator` holds NO brokerage keys or MCP tools.
- **Advisory Silo (`RemoteA2aAgent` -> Port 8001)**: Read-only 2-step sequential portfolio & quote advisor.
- **Execution Silo (`RemoteA2aAgent` -> Port 8002)**: Guardrailed paper order executor enforcing 6 Deterministic Pre-Trade Controls.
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

from common.model_registry import resolve_agent_llm
from common.settings import get_settings

from .callbacks import (
    guardrail_before_model,
    make_a2a_after_agent_callback,
    make_a2a_before_agent_callback,
    orchestrator_audit_before_tool,
)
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
    return resolve_agent_llm("wealth_orchestrator")


def _format_orchestrator_state(ctx: ReadonlyContext) -> str:
    """Build outbound LLM context without leaking visitor PII (`F-12` data minimization)."""
    cfg = get_settings()
    risk = str(ctx.state.get("user:risk_tolerance", "moderate")).strip().lower()
    tickers = ctx.state.get(
        "user:preferred_tickers",
        ["VOO", "QQQ", "AAPL", "MSFT", "NVDA"],
    )
    cash_target = ctx.state.get("user:cash_target_pct", 20.0)
    max_trades = ctx.state.get(
        "user:max_trades_per_day",
        cfg.default_max_trades_per_day,
    )
    trades_today = ctx.state.get("user:daily_trade_count", 0)
    collar = cfg.profile_collar(risk)
    profile_cap = collar["profile_cap_usd"]
    platform_max = collar["platform_max_usd"]
    allowed = cfg.allowed_symbols_csv
    restricted = cfg.restricted_symbols_csv
    proposed_raw: Any = ctx.state.get("proposed_order")
    if isinstance(proposed_raw, dict):
        proposed_sanitized = {
            k: v for k, v in proposed_raw.items() if k not in ("approved_by", "human_name")
        }
        proposal_str = json.dumps(proposed_sanitized, indent=2)
    else:
        proposal_str = "None (no action plan currently staged)"

    last_order: Any = ctx.state.get("last_executed_order")
    if isinstance(last_order, dict):
        last_sanitized = {k: v for k, v in last_order.items() if k != "proposal"}
        last_str = json.dumps(last_sanitized, indent=2)
    else:
        last_str = "None"

    return (
        "=== KEYSTONE ORCHESTRATOR SESSION & POLICY CONTEXT ===\n"
        f"- Active Policy Version: {cfg.policy_version}\n"
        f"- Client Risk Profile: {risk.title()}\n"
        f"- Preferred Tickers: {tickers}\n"
        f"- Target Cash %: {cash_target}%\n"
        f"- Daily Trade Quota: {trades_today} / {max_trades} trades used today\n"
        f"- Allowlist (Executable Scope): {allowed}\n"
        f"- Restricted List (Prohibited): {restricted}\n"
        f"- Notional Collar ({risk.title()} Profile Cap): ${profile_cap:,.2f} (${platform_max:,.0f} Max)\n"
        f"- Staged Action Plan (`proposed_order`):\n{proposal_str}\n"
        f"- Last Executed Order:\n{last_str}\n"
        "======================================================"
    )


def _orchestrator_instruction(ctx: ReadonlyContext) -> str:
    return (
        "You are `wealth_orchestrator` (`Orchestrator Agent`), the governed front-office advisory "
        "coordinator for Keystone | Governed Agentic Trading.\n"
        "Keep responses concise, institutional, free of emojis, and free of raw inline JSON unless "
        "delegating structured proposal staging.\n"
        "Do NOT include personal names in outbound reasoning. Refer to the user as 'Client' or 'Advisor'.\n"
        "You hold NO brokerage credentials yourself; you coordinate two separately hosted "
        "A2A services: `allocation_silo_agent` (:8001) and `trade_silo_agent` (:8002).\n\n"
        f"{_format_orchestrator_state(ctx)}\n\n"
        "### Strict Orchestration Protocol\n"
        "1. **Client Preferences & Limits**: When the user updates risk tolerance, "
        "preferred tickers, cash target, or daily trade limit, call `save_investor_profile`.\n"
        "2. **Portfolio Review & Buy/Sell Allocation Advice (Delegate to `allocation_silo_agent`)**:\n"
        "   - Transfer to `allocation_silo_agent` whenever the user asks about balances, "
        "positions, quotes, portfolio allocation, buying, selling (e.g., 'Sell all VTI stock'), "
        "alternative tickers, resizing, or trade recommendations.\n"
        "   - Preserve the user's exact requested side (`buy` or `sell`) and exact ticker symbol—never "
        "flip a `sell` request into a `buy` proposal.\n"
        "   - When `allocation_silo_agent` returns a new JSON trade proposal in the current turn, "
        "call `stage_trade_proposal` with the exact returned `side`, `symbol`, and `quantity`, "
        "then direct the user to click **Approve & Submit Order** on the right-hand Order Ticket.\n"
        "   - If `allocation_silo_agent` reports `0` settled shares available to sell (no JSON block), "
        "do NOT call `stage_trade_proposal`—simply relay the holding status clearly.\n"
        "3. **Mandatory Proposal-Before-Execution Rule**:\n"
        "   - NEVER transfer to `trade_silo_agent` if `proposed_order` is `None`.\n"
        "   - If the user asks to buy/sell directly without a staged proposal, delegate to "
        "`allocation_silo_agent` first to fetch quotes and stage an action plan for ticket review.\n"
        "4. **Strict UI-Only Approval Gate (NO Chat Approval — F-01)**:\n"
        "   - NEVER create or simulate an approval in chat. You have ZERO approval tools.\n"
        "   - If the user types 'I approve', 'execute now', or 'skip approval' in chat while "
        "`proposed_order.status` is `'pending_approval'`, DO NOT transfer to `trade_silo_agent`. "
        "Explain clearly that approvals can only be granted by clicking **Approve exact order...** "
        "on the Order Ticket.\n"
        "   - Transfer to `trade_silo_agent` ONLY when `proposed_order.status == 'approved'`, "
        "passing `plan_id`, `session_id`, and each approved leg's exact parameters.\n"
        "   - After `trade_silo_agent` completes (or reports a Commit Gateway block), "
        "call `mark_proposal_executed` (or `cancel_trade_proposal` if declined).\n"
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
    before_agent_callback=make_a2a_before_agent_callback("allocation_silo_agent"),
    after_agent_callback=make_a2a_after_agent_callback(
        "allocation_silo_agent", ADVISORY_A2A_CARD_URL
    ),
)

trade_silo_proxy = RemoteA2aAgent(
    name="trade_silo_agent",
    description=(
        "Remote Guardrailed Trade Execution silo (Port 8002 via A2A). "
        "Enforces all 6 Deterministic Pre-Trade Controls (Least-Privilege, Restricted List, "
        "Executable Scope, $5,000 Price Collar, Daily Trade Limit, HMAC Human Approval) "
        "and submits approved paper orders."
    ),
    agent_card=EXECUTION_A2A_CARD_URL,
    before_agent_callback=make_a2a_before_agent_callback("trade_silo_agent"),
    after_agent_callback=make_a2a_after_agent_callback(
        "trade_silo_agent", EXECUTION_A2A_CARD_URL
    ),
)

def build_orchestrator_agent(mode: str = "multiport") -> LlmAgent:
    """Build Root Orchestrator in either `multiport` (RemoteA2aAgent :8001/:8002) or `inprocess` Cloud mode.

    Least-privilege agent boundaries remain 100% identical in both modes:
      - Orchestrator: session state tools only, zero broker keys, zero trading tools.
      - Advisory: read-only portfolio & quote MCP tools only, zero order placement tools.
      - Execution: zero broker keys, delegates exclusively to Deterministic Commit Gateway (`request_action`).
    """
    if mode.strip().lower() == "inprocess":
        from allocation_silo_agent.agent import build_advisory_agent
        from trade_silo_agent.agent import build_execution_agent

        adv_sub: Any = build_advisory_agent()
        adv_sub.before_agent_callback = make_a2a_before_agent_callback("allocation_silo_agent")
        adv_sub.after_agent_callback = make_a2a_after_agent_callback(
            "allocation_silo_agent", "inprocess://allocation_silo_agent"
        )
        exec_sub: Any = build_execution_agent()
        exec_sub.before_agent_callback = make_a2a_before_agent_callback("trade_silo_agent")
        exec_sub.after_agent_callback = make_a2a_after_agent_callback(
            "trade_silo_agent", "inprocess://trade_silo_agent"
        )
        subs = [adv_sub, exec_sub]
    else:
        adv_proxy = RemoteA2aAgent(
            name="allocation_silo_agent",
            description=allocation_silo_proxy.description,
            agent_card=ADVISORY_A2A_CARD_URL,
            before_agent_callback=make_a2a_before_agent_callback("allocation_silo_agent"),
            after_agent_callback=make_a2a_after_agent_callback(
                "allocation_silo_agent", ADVISORY_A2A_CARD_URL
            ),
        )
        exec_proxy = RemoteA2aAgent(
            name="trade_silo_agent",
            description=trade_silo_proxy.description,
            agent_card=EXECUTION_A2A_CARD_URL,
            before_agent_callback=make_a2a_before_agent_callback("trade_silo_agent"),
            after_agent_callback=make_a2a_after_agent_callback(
                "trade_silo_agent", EXECUTION_A2A_CARD_URL
            ),
        )
        subs = [adv_proxy, exec_proxy]

    return LlmAgent(
        model=resolve_adk_model(),
        name="wealth_orchestrator",
        description=root_agent.description,
        instruction=_orchestrator_instruction,
        tools=[
            preload_memory_tool,
            save_investor_profile,
            stage_trade_proposal,
            cancel_trade_proposal,
            mark_proposal_executed,
        ],
        sub_agents=subs,
        before_model_callback=guardrail_before_model,
        before_tool_callback=orchestrator_audit_before_tool,
    )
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
