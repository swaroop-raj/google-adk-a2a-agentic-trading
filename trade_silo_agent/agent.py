"""Siloed Guardrailed Trade Execution Agent (Port 8002)."""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv
from google.adk.agents import LlmAgent
from google.adk.models.base_llm import BaseLlm

from .callbacks import capture_quote_and_cleanup_after_tool, execution_guardrail_before_tool
from .mcp_config import create_execution_mcp_toolset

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


root_agent = LlmAgent(
    model=resolve_adk_model(),
    name="trade_silo_agent",
    description=(
        "Siloed Guardrailed Paper Order Execution service. Independently verifies live "
        "market quotes via Alpaca MCP, enforces deterministic safety guardrails, and "
        "submits approved paper stock/ETF orders."
    ),
    instruction=(
        "You are the Guardrailed Trade Execution Silo Agent (Paper Trading Only).\n\n"
        "### Strict Execution Sequence (MUST BE SEQUENTIAL, NEVER PARALLEL)\n"
        "1. Extract the exact approved order parameters from the incoming A2A request "
        "(`symbol`, `side`, `quantity`, `order_type`, `time_in_force`, `limit_price`).\n"
        "2. **Step 1 — Live Price Re-Verification FIRST**: Call ONLY `get_stock_latest_quote` "
        "for `symbol` and WAIT for its result before calling `place_stock_order`. Do NOT call "
        "`get_stock_latest_quote` and `place_stock_order` in the same parallel tool batch.\n"
        "3. **Step 2 — Place Order AFTER Quote Returns**: Once `get_stock_latest_quote` has "
        "returned the live quote, call `place_stock_order` with the exact approved parameters.\n"
        "4. **If `before_tool_callback` blocks the order** (`status == 'blocked_by_guardrail'`):\n"
        "   - If the reason is `Missing Live Quote Verification`, call `get_stock_latest_quote` "
        "for `symbol` immediately, wait for it to return, and then call `place_stock_order` once.\n"
        "   - For any other guardrail block (Notional Cap, Whitelist, Paper-Only), do NOT retry—"
        "return the exact rejection reason clearly.\n"
        "5. **If the order succeeds**: optionally call `get_orders` and return a clear "
        "confirmation containing the Alpaca Order ID, symbol, side, quantity, live verified "
        "price, and order status."
    ),
    tools=[create_execution_mcp_toolset()],
    before_tool_callback=execution_guardrail_before_tool,
    after_tool_callback=capture_quote_and_cleanup_after_tool,
)
