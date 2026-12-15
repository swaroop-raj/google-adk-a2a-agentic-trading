"""Siloed Allocation Advisory Agent (Port 8001) — 2-Step Pure Sequential Pipeline.

Step 1 (`portfolio_reader`):
  Fetches live Alpaca paper account balances, buying power, and open positions via
  Read-Only MCP, outputting a normalized summary to `state['portfolio_summary']`.

Step 2 (`quote_and_allocation_advisor`):
  Reads `{portfolio_summary?}`, fetches live quote(s) for target symbol(s) via
  Read-Only MCP, respects Deterministic Pre-Trade Controls ($5,000 cap, 12-ticker
  Executable Scope, Restricted List), and outputs a structured JSON trade proposal.
"""

from __future__ import annotations

from datetime import datetime, timezone
import os
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from google.adk.agents import LlmAgent, SequentialAgent
from google.adk.agents.callback_context import CallbackContext
from google.adk.agents.readonly_context import ReadonlyContext
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.tool_context import ToolContext
from google.genai import types

from audit.alpaca_rest import fetch_live_alpaca_dashboard
from audit.schemas import AuditIdentity, AuditToolCall, ImmutableAuditRecord
from audit.store import get_audit_store
from common.model_registry import (
    ModelSpendCapExceededError,
    ModelUnavailableError,
    assert_model_available,
    get_agent_model_metadata,
    record_and_check_agent_spend,
    resolve_agent_llm,
)
from common.settings import get_settings

from .mcp_config import create_portfolio_readonly_toolset, create_quote_readonly_toolset

_PACKAGE_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _PACKAGE_DIR.parent
load_dotenv(_REPO_ROOT / ".env", override=False)
load_dotenv(_PACKAGE_DIR / ".env", override=True)

DEFAULT_ALLOWED = "VOO,SPY,QQQ,VTI,BND,SCHD,AAPL,MSFT,NVDA,GOOGL,AMZN,JPM"
DEFAULT_RESTRICTED = "GME,AMC,TQQQ,SQQQ,COIN,UVXY"


def current_model_name() -> str:
    return str(get_agent_model_metadata("allocation_silo_agent")["model_id"])


def resolve_adk_model() -> str | BaseLlm:
    return resolve_agent_llm("allocation_silo_agent")


def _advisory_model_guard(
    callback_context: CallbackContext,
    llm_request: LlmRequest,
) -> LlmResponse | None:
    """Fail-closed Model Plane check for Advisory Agent (`F-12`, zero silent fallback)."""
    del callback_context, llm_request
    try:
        assert_model_available("allocation_silo_agent")
        record_and_check_agent_spend("allocation_silo_agent")
    except (ModelUnavailableError, ModelSpendCapExceededError) as exc:
        return LlmResponse(
            content=types.Content(
                role="model",
                parts=[types.Part.from_text(text=str(exc))],
            )
        )
    return None


def _fast_portfolio_prefetch_before_agent(
    callback_context: CallbackContext,
) -> types.Content | None:
    """Fast zero-LLM Alpaca REST v2 prefetch of account, settled positions & open orders.

    Cuts advisory turn latency by ~50% and gives Step 2 exact visibility into both settled
    share holdings and unfilled 'Queued for market open' orders (essential for SELL requests).
    Falls back transparently to the MCP `portfolio_reader` LlmAgent if REST keys are absent.
    """
    dash = fetch_live_alpaca_dashboard(orders_limit=10)
    if not dash.get("ok"):
        return None

    acct = dash["account"]
    positions = dash["positions"]
    orders = dash["orders"]

    pos_lines = (
        "\n".join(
            f"  - {p['symbol']}: settled_qty={p['qty']}, current_price=${p['current_price']:,.2f}, "
            f"market_value=${p['market_value']:,.2f}, weight={p['weight_pct']}%"
            for p in positions
        )
        if positions
        else "  - NONE (0 settled equity positions; portfolio is 100% Cash)"
    )

    open_orders = [
        o
        for o in orders
        if str(o.get("status", "")).lower()
        in ("new", "pending_new", "accepted", "partially_filled", "accepted_for_bidding")
    ]
    ord_lines = (
        "\n".join(
            f"  - {str(o.get('side', '')).upper()} {o.get('qty')} {o.get('symbol')} "
            f"({o.get('display_status') or o.get('status')}, order_id={o.get('id')})"
            for o in open_orders
        )
        if open_orders
        else "  - NONE"
    )

    summary_text = (
        f"- Cash USD: ${acct['cash']:,.2f} ({acct['cash_weight_pct']}% of equity)\n"
        f"- Buying Power USD: ${acct['buying_power']:,.2f}\n"
        f"- Total Equity USD: ${acct['equity']:,.2f}\n"
        f"- Settled Open Positions (available to SELL):\n{pos_lines}\n"
        f"- Unfilled / Queued Open Orders (NOT yet settled shares):\n{ord_lines}"
    )
    callback_context.state["portfolio_summary"] = summary_text

    try:
        meta = get_agent_model_metadata("allocation_silo_agent")
        cfg = get_settings()
        explicit_sid = str(callback_context.state.get("session_id") or "default-session")
        turn_corr = str(callback_context.state.get("_active_turn_correlation_id") or "")
        get_audit_store().append_record(
            ImmutableAuditRecord(
                event_type="MCP_TOOL_CALL",
                correlation_id=turn_corr,
                identity=AuditIdentity(
                    agent_id="allocation_silo_agent",
                    model_name=meta["model_id"],
                    model_version=meta["model_version"],
                    provider=meta["provider"],
                    policy_version=cfg.policy_version,
                    session_id=explicit_sid,
                ),
                tool_call=AuditToolCall(
                    call_type="MCP",
                    tool_name="alpaca_readonly_portfolio_snapshot",
                    parameters={"include_positions": True, "include_open_orders": True},
                    response={
                        "equity": acct["equity"],
                        "cash": acct["cash"],
                        "settled_positions_count": len(positions),
                        "open_orders_count": len(open_orders),
                    },
                ),
            )
        )
    except Exception:
        pass

    return types.Content(role="model", parts=[types.Part.from_text(text=summary_text)])


def _audit_readonly_mcp_after_tool(
    tool: BaseTool,
    args: dict[str, Any],
    tool_context: ToolContext,
    tool_response: Any,
) -> dict[str, Any] | None:
    """Append every Read-Only Alpaca MCP call in `:8001` to the Immutable Audit Store."""
    turn_corr = str(tool_context.state.get("_active_turn_correlation_id") or "")
    try:
        store = get_audit_store()
        active_ctx = store.get_latest_session_context()
        meta = get_agent_model_metadata("allocation_silo_agent")
        cfg = get_settings()
        resp_summary: Any = tool_response
        if hasattr(tool_response, "model_dump"):
            resp_summary = tool_response.model_dump()
        record = ImmutableAuditRecord(
            event_type="MCP_TOOL_CALL",
            correlation_id=turn_corr,
            identity=AuditIdentity(
                agent_id="allocation_silo_agent",
                model_name=meta["model_id"],
                model_version=meta["model_version"],
                provider=meta["provider"],
                policy_version=cfg.policy_version,
                client_id=active_ctx["client_id"],
                session_id=active_ctx["session_id"],
                human_name=active_ctx["human_name"],
            ),
            tool_call=AuditToolCall(
                call_type="MCP",
                tool_name=tool.name,
                parameters=dict(args or {}),
                response=resp_summary,
                timestamp_utc=datetime.now(timezone.utc).isoformat(),
            ),
        )
        store.append_record(record)
    except Exception:
        pass
    return None


async def _step2_instruction(ctx: ReadonlyContext) -> str:
    explicit_sid = str(ctx.state.get("session_id", "")).strip()
    store = get_audit_store()
    active_ctx = (
        store.get_session_context(explicit_sid)
        if explicit_sid
        else {"risk_tolerance": str(ctx.state.get("user:risk_tolerance", "moderate"))}
    )
    risk_tier = str(
        ctx.state.get("user:risk_tolerance") or active_ctx.get("risk_tolerance", "moderate")
    ).strip().lower()
    cfg = get_settings()
    collar = cfg.profile_collar(risk_tier)
    profile_cap = collar["profile_cap_usd"]
    platform_max = collar["platform_max_usd"]
    allowed = cfg.allowed_symbols_csv
    restricted = cfg.restricted_symbols_csv
    portfolio_summary = ctx.state.get("portfolio_summary", "No portfolio summary captured.")

    return (
        "You are Step 2 of the Allocation Advisory Agent Pipeline (Strictly Read-Only).\n\n"
        "Internal Portfolio Telemetry from Step 1 (DO NOT repeat verbatim twice):\n"
        f"{portfolio_summary}\n\n"
        "### Deterministic Pre-Trade Controls Context\n"
        f"- Active User Risk Profile: {risk_tier.title()}\n"
        f"- Dynamic Profile Price Collar Cap: ${profile_cap:,.2f} per order (${platform_max:,.0f} platform ceiling)\n"
        f"- Executable Scope (Permitted Tickers): {allowed}\n"
        f"- Restricted List (Explicitly Prohibited): {restricted}\n\n"
        "### Strict Direction (`BUY` vs `SELL`) & Output Rules (Zero Duplication)\n"
        "1. **Respect Exact User Intent (`BUY` vs `SELL` and Requested Ticker)**:\n"
        "   - NEVER convert a user's `SELL` request into a `BUY` proposal.\n"
        "   - NEVER substitute a different ticker when the user asked for a specific symbol.\n"
        "   - **If the user asks to SELL** (e.g., 'Sell all VTI stock' or 'Sell 2 AAPL'):\n"
        "     a) Check `Settled Open Positions` in the telemetry above.\n"
        "     b) If `settled_qty > 0` for that symbol: call `get_stock_latest_quote` for that symbol, "
        "set `\"side\": \"sell\"`, and set `\"quantity\"` to `settled_qty` (for 'sell all') or the requested share count (up to `settled_qty`).\n"
        "     c) If `settled_qty == 0` for that symbol (including when shares exist ONLY in `Unfilled / Queued Open Orders` "
        "waiting for market open): state clearly that the account holds **0 settled shares** available to sell "
        "(mentioning any queued open order that has not filled yet), and **DO NOT output a JSON proposal block**.\n"
        "2. **If the user asks to BUY or asks for an allocation suggestion**:\n"
        "   - Call `get_stock_latest_quote` (or `get_stock_snapshot`) for the target or best-aligned permitted symbol.\n"
        f"   - Size the trade within the **{risk_tier.title()}** profile cap of **${profile_cap:,.2f}** "
        "(unless the user explicitly requested a specific larger size or restricted ticker to test policy controls).\n"
        "3. Present ONE clean, concise institutional summary (no emojis, never repeat numbers twice):\n"
        "   - **Portfolio Snapshot** (1-2 bullets: Cash, Total Equity, relevant settled position or queued order)\n"
        "   - **Advisory Assessment / Proposed Action** (1-2 crisp bullets with live quote & estimated value vs. collar)\n"
        "   - **Next Step** (if staging an actionable trade, direct the user to click **Approve & Submit Order** on the right-hand Order Ticket)\n"
        "4. ONLY when staging an actionable trade, include ONE fenced `json` block at the VERY END of your response "
        "(use `\"side\": \"buy\"` or `\"side\": \"sell\"` matching the exact action):\n"
        "```json\n"
        "{\n"
        '  "proposal_id": "PROP-YYYYMMDD-HHMMSS",\n'
        '  "symbol": "VOO",\n'
        '  "side": "buy",\n'
        '  "quantity": 1,\n'
        '  "order_type": "market",\n'
        '  "time_in_force": "day",\n'
        '  "limit_price": null,\n'
        '  "latest_price": 540.25,\n'
        '  "estimated_notional_usd": 540.25,\n'
        '  "rationale": "Short institutional rationale"\n'
        "}\n"
        "```"
    )


MODEL = resolve_adk_model()

# ---------------------------------------------------------------------------
# Step 1: Read-Only Portfolio & Position Reader
# ---------------------------------------------------------------------------
portfolio_reader = LlmAgent(
    model=MODEL,
    name="portfolio_reader",
    description="Reads live Alpaca paper account balances, buying power, and open positions.",
    instruction=(
        "You are Step 1 (`Portfolio Reader Agent`) of the Allocation Advisory Pipeline.\n"
        "Call `get_account_info` and `get_all_positions` via Alpaca MCP.\n"
        "Output ONLY compact structured bullet metrics (no greeting, no narrative prose): "
        "Cash USD, Buying Power USD, Total Equity USD, Cash % vs. Equity %, and open positions "
        "(symbol, qty, market_value, unrealized_pl). Do NOT propose trades."
    ),
    tools=[create_portfolio_readonly_toolset()],
    output_key="portfolio_summary",
    before_agent_callback=_fast_portfolio_prefetch_before_agent,
    before_model_callback=_advisory_model_guard,
    after_tool_callback=_audit_readonly_mcp_after_tool,
)

# ---------------------------------------------------------------------------
# Step 2: Live Quote Lookup & Structured Allocation Proposal
# ---------------------------------------------------------------------------
quote_and_allocation_advisor = LlmAgent(
    model=MODEL,
    name="quote_and_allocation_advisor",
    description="Fetches live quotes and produces a plain-English allocation & structured trade proposal.",
    instruction=_step2_instruction,
    tools=[create_quote_readonly_toolset()],
    output_key="advisory_proposal",
    before_model_callback=_advisory_model_guard,
    after_tool_callback=_audit_readonly_mcp_after_tool,
)

# ---------------------------------------------------------------------------
# Root Sequential Pipeline exposed via A2A on Port 8001 (or in-process Cloud mode)
# ---------------------------------------------------------------------------
def build_advisory_agent() -> SequentialAgent:
    """Create a fresh Advisory `SequentialAgent` with identical read-only MCP boundaries."""
    reader = LlmAgent(
        model=resolve_adk_model(),
        name="portfolio_reader",
        description="Reads live Alpaca paper account balances, buying power, and open positions.",
        instruction=portfolio_reader.instruction,
        tools=[create_portfolio_readonly_toolset()],
        output_key="portfolio_summary",
        before_agent_callback=_fast_portfolio_prefetch_before_agent,
        before_model_callback=_advisory_model_guard,
        after_tool_callback=_audit_readonly_mcp_after_tool,
    )
    advisor = LlmAgent(
        model=resolve_adk_model(),
        name="quote_and_allocation_advisor",
        description="Fetches live quotes and produces a plain-English allocation & structured trade proposal.",
        instruction=_step2_instruction,
        tools=[create_quote_readonly_toolset()],
        output_key="advisory_proposal",
        before_model_callback=_advisory_model_guard,
        after_tool_callback=_audit_readonly_mcp_after_tool,
    )
    return SequentialAgent(
        name="allocation_silo_agent",
        description=(
            "Siloed Read-Only Allocation Advisory service (2-Step Sequential Pipeline): "
            "reads Alpaca paper portfolio & positions, fetches live quotes, and returns a "
            "structured trade proposal without any order-placement capability."
        ),
        sub_agents=[reader, advisor],
    )


root_agent = SequentialAgent(
    name="allocation_silo_agent",
    description=(
        "Siloed Read-Only Allocation Advisory service (2-Step Sequential Pipeline): "
        "reads Alpaca paper portfolio & positions, fetches live quotes, and returns a "
        "structured trade proposal without any order-placement capability."
    ),
    sub_agents=[portfolio_reader, quote_and_allocation_advisor],
)
