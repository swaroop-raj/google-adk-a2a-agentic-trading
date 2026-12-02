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
from google.adk.agents.readonly_context import ReadonlyContext
from google.adk.flows.llm_flows.prompt import inject_session_state
from google.adk.models.base_llm import BaseLlm
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.tool_context import ToolContext

from audit.schemas import AuditIdentity, AuditToolCall, ImmutableAuditRecord
from audit.store import get_audit_store

from .mcp_config import create_portfolio_readonly_toolset, create_quote_readonly_toolset

_PACKAGE_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _PACKAGE_DIR.parent
load_dotenv(_REPO_ROOT / ".env", override=False)
load_dotenv(_PACKAGE_DIR / ".env", override=True)

DEFAULT_ALLOWED = "VOO,SPY,QQQ,VTI,BND,SCHD,AAPL,MSFT,NVDA,GOOGL,AMZN,JPM"
DEFAULT_RESTRICTED = "GME,AMC,TQQQ,SQQQ,COIN,UVXY"


def current_model_name() -> str:
    model_id = os.getenv("ADK_MODEL", "openrouter/openai/gpt-4.1").strip()
    openrouter_key = os.getenv("OPENROUTER_API_KEY", "").strip()
    if (
        openrouter_key
        and not openrouter_key.startswith("PASTE_")
        and not model_id.startswith("openrouter/")
    ):
        return f"openrouter/{model_id}"
    return model_id


def resolve_adk_model() -> str | BaseLlm:
    model_id = current_model_name()
    if "/" in model_id:
        from google.adk.models.lite_llm import LiteLlm

        return LiteLlm(model=model_id)
    return model_id


def _audit_readonly_mcp_after_tool(
    tool: BaseTool,
    args: dict[str, Any],
    tool_context: ToolContext,
    tool_response: Any,
) -> dict[str, Any] | None:
    """Append every Read-Only Alpaca MCP call in `:8001` to the Immutable Audit Store."""
    try:
        store = get_audit_store()
        active_ctx = store.get_latest_session_context()
        resp_summary: Any = tool_response
        if hasattr(tool_response, "model_dump"):
            resp_summary = tool_response.model_dump()
        record = ImmutableAuditRecord(
            event_type="MCP_TOOL_CALL",
            identity=AuditIdentity(
                agent_id="allocation_silo_agent",
                model_name=current_model_name(),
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
    max_notional = float(os.getenv("MAX_ORDER_NOTIONAL_USD", "5000.0"))
    allowed = os.getenv("ALLOWED_SYMBOLS", DEFAULT_ALLOWED).strip()
    restricted = os.getenv("RESTRICTED_SYMBOLS", DEFAULT_RESTRICTED).strip()
    portfolio_summary = ctx.state.get("portfolio_summary", "No portfolio summary captured.")

    return (
        "You are Step 2 of the Allocation Advisory Pipeline (Strictly Read-Only).\n\n"
        "Current Portfolio Summary from Step 1:\n"
        f"{portfolio_summary}\n\n"
        "### Deterministic Pre-Trade Controls Context\n"
        f"- Executable Scope (Permitted Tickers): {allowed}\n"
        f"- Restricted List (Explicitly Prohibited): {restricted}\n"
        f"- Price Collar (Single-Order Cap per Alpaca Invocation): ${max_notional:,.2f}\n\n"
        "### Your Task\n"
        "1. Review the investor's request, human name (if provided), risk profile, and preferred tickers.\n"
        "2. Call `get_stock_latest_quote` (or `get_stock_snapshot`) for the 1-2 best-aligned symbol(s) "
        "to get the exact live ask/bid price.\n"
        "3. Compute a concrete, actionable trade recommendation sized within the $5,000 single-order cap "
        "(unless the user explicitly requested a larger or restricted/out-of-scope ticker to test Deterministic Pre-Trade Controls).\n"
        "4. Return BOTH:\n"
        "   a) A clear plain-English portfolio breakdown & allocation rationale.\n"
        "   b) A fenced `json` block with the exact schema below so `wealth_orchestrator` can stage it:\n"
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
        '  "rationale": "Short explanation"\n'
        "}\n"
        "```\n"
        "   c) Explicitly remind the human investor that their approval is required before execution."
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
        "You are Step 1 of the Allocation Advisory Pipeline.\n"
        "Call `get_account_info` and `get_all_positions` via Alpaca MCP.\n"
        "Summarize the exact numbers clearly in your output:\n"
        "- Cash balance (USD)\n"
        "- Buying power (USD)\n"
        "- Total portfolio equity (USD)\n"
        "- Current cash % vs. invested equity % weights\n"
        "- Every open position (symbol, qty, market_value, unrealized_pl)\n"
        "Do NOT recommend or place any trades in this step."
    ),
    tools=[create_portfolio_readonly_toolset()],
    output_key="portfolio_summary",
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
    after_tool_callback=_audit_readonly_mcp_after_tool,
)

# ---------------------------------------------------------------------------
# Root Sequential Pipeline exposed via A2A on Port 8001
# ---------------------------------------------------------------------------
root_agent = SequentialAgent(
    name="allocation_silo_agent",
    description=(
        "Siloed Read-Only Allocation Advisory service (2-Step Sequential Pipeline): "
        "reads Alpaca paper portfolio & positions, fetches live quotes, and returns a "
        "structured trade proposal without any order-placement capability."
    ),
    sub_agents=[portfolio_reader, quote_and_allocation_advisor],
)
