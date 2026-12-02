"""Siloed Allocation Advisory Agent (Port 8001) — 2-Step Pure Sequential Pipeline.

Step 1 (`portfolio_reader`):
  Fetches live Alpaca paper account balances, buying power, and open positions via
  Read-Only MCP, outputting a normalized summary to `state['portfolio_summary']`.

Step 2 (`quote_and_allocation_advisor`):
  Reads `{portfolio_summary?}`, fetches live quote(s) for the target symbol(s) via
  Read-Only MCP, computes portfolio weights, and outputs a structured JSON trade
  proposal + plain-English explanation.
"""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv
from google.adk.agents import LlmAgent, SequentialAgent
from google.adk.models.base_llm import BaseLlm

from .mcp_config import create_portfolio_readonly_toolset, create_quote_readonly_toolset

_PACKAGE_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _PACKAGE_DIR.parent
load_dotenv(_REPO_ROOT / ".env", override=False)
load_dotenv(_PACKAGE_DIR / ".env", override=True)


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


MODEL = resolve_adk_model()
MAX_NOTIONAL = float(os.getenv("MAX_ORDER_NOTIONAL_USD", "1000.0"))
ALLOWED_SYMBOLS = os.getenv("ALLOWED_SYMBOLS", "VOO,QQQ,SPY,AAPL,MSFT").strip()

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
)

# ---------------------------------------------------------------------------
# Step 2: Live Quote Lookup & Structured Allocation Proposal
# ---------------------------------------------------------------------------
quote_and_allocation_advisor = LlmAgent(
    model=MODEL,
    name="quote_and_allocation_advisor",
    description="Fetches live quotes and produces a plain-English allocation & structured trade proposal.",
    instruction=(
        "You are Step 2 of the Allocation Advisory Pipeline (Strictly Read-Only).\n\n"
        "Current Portfolio Summary from Step 1:\n"
        "{portfolio_summary?}\n\n"
        "### Your Task\n"
        "1. Review the investor's request, risk profile, and preferred tickers.\n"
        f"2. Default whitelisted symbols: {ALLOWED_SYMBOLS}. Default single-order notional cap: ${MAX_NOTIONAL:,.2f}.\n"
        "3. Call `get_stock_latest_quote` (or `get_stock_snapshot`) for the 1-2 best-aligned symbol(s) "
        "to get the exact live ask/bid price.\n"
        "4. Compute a concrete, actionable trade recommendation sized within the notional cap "
        "(unless the user explicitly requested a larger/non-whitelisted trade to test guardrails).\n"
        "5. Return BOTH:\n"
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
        "   c) Explicitly remind the user to confirm before execution."
    ),
    tools=[create_quote_readonly_toolset()],
    output_key="advisory_proposal",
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
