"""Deterministic Pre-Trade Guardrails & Live Quote Price Capture for `trade_silo_agent` (Port 8002).

Because `trade_silo_agent` runs in an isolated A2A process, it NEVER trusts upstream
price claims blindly:
  1. `after_tool_callback` captures the live quote returned by `get_stock_latest_quote`
     (or `get_latest_quote`) directly into `silo_state["verified_quotes"][symbol]`.
  2. `before_tool_callback` intercepts `place_stock_order` and enforces:
       - `ALPACA_PAPER_TRADE == "true"` (paper-only sandbox assertion)
       - Symbol whitelist check (`ALLOWED_SYMBOLS`)
       - Live-verified quote existence for `symbol` (must have called `get_stock_latest_quote`)
       - Single-order notional cap (`quantity * verified_live_price <= MAX_ORDER_NOTIONAL_USD`)
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
import re
from typing import Any

from google.adk.tools.base_tool import BaseTool
from google.adk.tools.tool_context import ToolContext
import httpx

_QUOTE_TOOL_NAMES = ("get_stock_latest_quote", "get_latest_quote", "mcp_get_stock_latest_quote")
_ORDER_WRITE_TOOL_NAMES = ("place_stock_order", "mcp_place_stock_order")


def get_guardrail_settings() -> tuple[float, set[str]]:
    """Read `MAX_ORDER_NOTIONAL_USD` and `ALLOWED_SYMBOLS` from environment."""
    max_notional = float(os.getenv("MAX_ORDER_NOTIONAL_USD", "1000.0"))
    raw_symbols = os.getenv("ALLOWED_SYMBOLS", "VOO,QQQ,SPY,AAPL,MSFT").strip()
    if raw_symbols == "*":
        allowed_symbols: set[str] = set()
    else:
        allowed_symbols = {s.strip().upper() for s in raw_symbols.split(",") if s.strip()}
    return max_notional, allowed_symbols


def _normalize_symbol_arg(args: dict[str, Any]) -> str:
    """Normalize `symbol` or `symbol_or_symbols` (str or list[str]) to uppercase ticker."""
    raw = args.get("symbol") or args.get("symbol_or_symbols") or ""
    if isinstance(raw, (list, tuple)):
        raw = raw[0] if raw else ""
    return str(raw).strip().upper()


def _extract_price_from_quote_response(resp: Any) -> float | None:
    """Extract a positive share price (ask, mid, or bid) from Alpaca MCP tool output."""
    if hasattr(resp, "model_dump"):
        resp = resp.model_dump()

    if isinstance(resp, dict):
        # Direct numeric fields
        for key in ("ask_price", "ap", "price", "last_price", "bid_price", "bp"):
            val = resp.get(key)
            if isinstance(val, (int, float)) and float(val) > 0:
                return float(val)
            if isinstance(val, str):
                try:
                    parsed = float(val.replace("$", "").replace(",", "").strip())
                    if parsed > 0:
                        return parsed
                except ValueError:
                    pass

        # Nested MCP `content` text blocks: [{"type": "text", "text": "..."}] or TextContent
        for container_key in ("content", "structuredContent", "result"):
            container = resp.get(container_key)
            if isinstance(container, list):
                for item in container:
                    text_val = getattr(item, "text", None) or (
                        item.get("text") if isinstance(item, dict) else None
                    )
                    if isinstance(text_val, str):
                        found = _extract_price_from_quote_response(text_val)
                        if found is not None:
                            return found
            elif isinstance(container, dict):
                found = _extract_price_from_quote_response(container)
                if found is not None:
                    return found

        # Recurse into nested dicts
        for val in resp.values():
            if isinstance(val, dict):
                found = _extract_price_from_quote_response(val)
                if found is not None:
                    return found

    elif isinstance(resp, str):
        text = resp.strip()
        if text.startswith("{") or text.startswith("["):
            try:
                return _extract_price_from_quote_response(json.loads(text))
            except json.JSONDecodeError:
                pass
        # Regex fallback for human-readable Alpaca MCP quote text
        for pattern in (
            r"(?i)ask[_\s]*(?:price)?\s*[:=]\s*\$?([0-9,]+(?:\.[0-9]+)?)",
            r"(?i)bid[_\s]*(?:price)?\s*[:=]\s*\$?([0-9,]+(?:\.[0-9]+)?)",
            r"(?i)(?:last[_\s]*)?price\s*[:=]\s*\$?([0-9,]+(?:\.[0-9]+)?)",
            r"\$([0-9,]+(?:\.[0-9]+))",
        ):
            match = re.search(pattern, text)
            if match:
                val = float(match.group(1).replace(",", ""))
                if val > 0:
                    return val

    return None


def _append_silo_audit(
    state: Any,
    *,
    tool_name: str,
    args: dict[str, Any],
    decision: str,
    reason: str | None = None,
) -> None:
    audit_log: list[dict[str, Any]] = list(state.get("silo_audit_log", []))
    entry: dict[str, Any] = {
        "tool": tool_name,
        "args": args,
        "decision": decision,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    if reason:
        entry["reason"] = reason
    audit_log.append(entry)
    state["silo_audit_log"] = audit_log[-25:]


async def _fetch_live_alpaca_quote(symbol: str) -> float | None:
    """Fetch a live quote (or latest trade) directly from Alpaca Market Data API v2."""
    api_key = os.getenv("ALPACA_API_KEY", "").strip()
    secret_key = os.getenv("ALPACA_SECRET_KEY", "").strip()
    if not api_key or not secret_key:
        return None

    headers = {
        "APCA-API-KEY-ID": api_key,
        "APCA-API-SECRET-KEY": secret_key,
    }
    base_data_url = os.getenv("ALPACA_DATA_URL", "https://data.alpaca.markets").rstrip("/")

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            quote_resp = await client.get(
                f"{base_data_url}/v2/stocks/{symbol}/quotes/latest",
                headers=headers,
            )
            if quote_resp.status_code == 200:
                quote = quote_resp.json().get("quote", {})
                for key in ("ap", "bp"):
                    val = quote.get(key)
                    if isinstance(val, (int, float)) and float(val) > 0:
                        return float(val)

            # Outside market hours, quotes may report ap=0; fall back to latest trade price
            trade_resp = await client.get(
                f"{base_data_url}/v2/stocks/{symbol}/trades/latest",
                headers=headers,
            )
            if trade_resp.status_code == 200:
                trade = trade_resp.json().get("trade", {})
                price = trade.get("p")
                if isinstance(price, (int, float)) and float(price) > 0:
                    return float(price)
    except Exception:
        return None

    return None


async def execution_guardrail_before_tool(
    tool: BaseTool,
    args: dict[str, Any],
    tool_context: ToolContext,
) -> dict[str, Any] | None:
    """Enforce zero-trust deterministic guardrails before `place_stock_order` fires."""
    if tool.name not in _ORDER_WRITE_TOOL_NAMES:
        _append_silo_audit(
            tool_context.state,
            tool_name=tool.name,
            args=args,
            decision="allowed_readonly_or_verify",
        )
        return None

    # 1. Paper-Only Assertion
    paper_flag = os.getenv("ALPACA_PAPER_TRADE", "").strip().lower()
    api_url = (
        os.getenv("ALPACA_API_BASE_URL", "") or os.getenv("APCA_API_BASE_URL", "")
    ).strip().lower()
    if paper_flag != "true" or ("alpaca.markets" in api_url and "paper-api" not in api_url):
        reason = (
            "Paper-Only Assertion Failed: ALPACA_PAPER_TRADE must be strictly 'true' "
            "and live endpoints are prohibited."
        )
        _append_silo_audit(
            tool_context.state,
            tool_name=tool.name,
            args=args,
            decision="blocked_paper_assertion",
            reason=reason,
        )
        return {"status": "blocked_by_guardrail", "reason": reason}

    arg_symbol = str(args.get("symbol", "")).strip().upper()
    raw_qty = args.get("quantity") if args.get("quantity") is not None else args.get("qty")
    raw_notional = args.get("notional")
    raw_limit = args.get("limit_price")

    max_notional, allowed_symbols = get_guardrail_settings()

    # 2. Symbol Whitelist Check
    if allowed_symbols and arg_symbol not in allowed_symbols:
        reason = (
            f"Symbol Whitelist Violation: '{arg_symbol}' is not in allowed symbols "
            f"{sorted(allowed_symbols)}."
        )
        _append_silo_audit(
            tool_context.state,
            tool_name=tool.name,
            args=args,
            decision="blocked_symbol_whitelist",
            reason=reason,
        )
        return {"status": "blocked_by_guardrail", "reason": reason}

    # 3. Independent Live Quote Verification Check (with direct Alpaca Market Data fallback)
    verified_quotes: dict[str, Any] = dict(tool_context.state.get("verified_quotes", {}))
    quote_record = verified_quotes.get(arg_symbol)
    live_price = (
        float(quote_record["price"])
        if isinstance(quote_record, dict) and float(quote_record.get("price", 0)) > 0
        else None
    )

    if live_price is None:
        live_price = await _fetch_live_alpaca_quote(arg_symbol)
        if live_price is not None:
            verified_quotes[arg_symbol] = {
                "price": live_price,
                "source": "alpaca_market_data_api",
                "captured_at": datetime.now(timezone.utc).isoformat(),
            }
            tool_context.state["verified_quotes"] = verified_quotes

    if live_price is None or live_price <= 0:
        reason = (
            f"Missing Live Quote Verification: Unable to verify a live quote for "
            f"'{arg_symbol}' via MCP or Alpaca Market Data API before `place_stock_order`."
        )
        _append_silo_audit(
            tool_context.state,
            tool_name=tool.name,
            args=args,
            decision="blocked_missing_live_quote",
            reason=reason,
        )
        return {"status": "blocked_by_guardrail", "reason": reason}

    limit_val = float(raw_limit) if raw_limit is not None else 0.0
    effective_price = max(live_price, limit_val)

    # 4. Single-Order Notional Cap Check (<= $1,000 default)
    if raw_notional is not None:
        computed_notional = float(raw_notional)
    elif raw_qty is not None and float(raw_qty) > 0:
        computed_notional = round(float(raw_qty) * effective_price, 2)
    else:
        reason = "Invalid Order Size: Specify a positive share `quantity` or `notional`."
        _append_silo_audit(
            tool_context.state,
            tool_name=tool.name,
            args=args,
            decision="blocked_invalid_quantity",
            reason=reason,
        )
        return {"status": "blocked_by_guardrail", "reason": reason}

    if computed_notional > max_notional:
        reason = (
            f"Notional Cap Exceeded: Live-verified order value ${computed_notional:,.2f} "
            f"(using live quote ${live_price:,.2f} for {arg_symbol}) exceeds single-order "
            f"cap of ${max_notional:,.2f}."
        )
        _append_silo_audit(
            tool_context.state,
            tool_name=tool.name,
            args=args,
            decision="blocked_notional_cap",
            reason=reason,
        )
        return {"status": "blocked_by_guardrail", "reason": reason}

    _append_silo_audit(
        tool_context.state,
        tool_name=tool.name,
        args=args,
        decision="approved_for_execution",
        reason=f"Verified paper mode, whitelist, live quote ${live_price:,.2f}, and notional ${computed_notional:,.2f} <= ${max_notional:,.2f}.",
    )
    return None


def capture_quote_and_cleanup_after_tool(
    tool: BaseTool,
    args: dict[str, Any],
    tool_context: ToolContext,
    tool_response: dict[str, Any],
) -> dict[str, Any] | None:
    """Store verified live quotes from `get_stock_latest_quote` and record executed orders."""
    if tool.name in _QUOTE_TOOL_NAMES:
        symbol = _normalize_symbol_arg(args)
        extracted_price = _extract_price_from_quote_response(tool_response)
        if symbol and extracted_price is not None:
            verified_quotes = dict(tool_context.state.get("verified_quotes", {}))
            verified_quotes[symbol] = {
                "price": extracted_price,
                "source": "mcp_quote_tool",
                "captured_at": datetime.now(timezone.utc).isoformat(),
            }
            tool_context.state["verified_quotes"] = verified_quotes
        else:
            _append_silo_audit(
                tool_context.state,
                tool_name=tool.name,
                args=args,
                decision="quote_capture_missed",
                reason=f"Could not extract price for '{symbol}' from response type {type(tool_response).__name__}.",
            )
        return None

    if tool.name in _ORDER_WRITE_TOOL_NAMES:
        if isinstance(tool_response, dict) and tool_response.get("status") == "blocked_by_guardrail":
            return None
        # Clear cached quote after execution so a subsequent order must re-verify live market price
        symbol = str(args.get("symbol", "")).strip().upper()
        verified_quotes = dict(tool_context.state.get("verified_quotes", {}))
        verified_quotes.pop(symbol, None)
        tool_context.state["verified_quotes"] = verified_quotes
        tool_context.state["last_silo_order"] = {
            "args": args,
            "response": tool_response,
            "executed_at": datetime.now(timezone.utc).isoformat(),
        }
    return None
