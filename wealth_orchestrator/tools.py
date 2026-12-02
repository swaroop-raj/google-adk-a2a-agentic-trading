"""Investor profile memory & cross-silo proposal state tools for `wealth_orchestrator`."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from google.adk.tools.tool_context import ToolContext

_VALID_RISK_LEVELS = ("conservative", "moderate", "aggressive")
_VALID_SIDES = ("buy", "sell")
_VALID_ORDER_TYPES = ("market", "limit")
_VALID_TIF = ("day", "gtc", "ioc", "fok")


def save_investor_profile(
    risk_tolerance: str,
    preferred_tickers: str = "VOO,QQQ,AAPL,MSFT",
    cash_target_pct: float = 20.0,
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Persist investor risk appetite and preferred symbols in ADK `user:` state.

    Args:
        risk_tolerance: 'conservative', 'moderate', or 'aggressive'.
        preferred_tickers: Comma-separated tickers (e.g. 'VOO,QQQ,AAPL').
        cash_target_pct: Target cash allocation percentage (0-100).
    """
    normalized_risk = risk_tolerance.strip().lower()
    if normalized_risk not in _VALID_RISK_LEVELS:
        return {
            "status": "error",
            "reason": f"Invalid risk_tolerance '{risk_tolerance}'. Expected {_VALID_RISK_LEVELS}.",
        }

    tickers = [t.strip().upper() for t in preferred_tickers.split(",") if t.strip()]
    clamped_cash = max(0.0, min(100.0, float(cash_target_pct)))
    profile = {
        "risk_tolerance": normalized_risk,
        "preferred_tickers": tickers,
        "cash_target_pct": clamped_cash,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }

    if tool_context is not None:
        tool_context.state["user:risk_tolerance"] = normalized_risk
        tool_context.state["user:preferred_tickers"] = tickers
        tool_context.state["user:cash_target_pct"] = clamped_cash
        tool_context.state["investor_profile"] = profile

    return {"status": "saved", **profile}


def stage_trade_proposal(
    symbol: str,
    side: str,
    quantity: float,
    latest_price: float,
    order_type: str = "market",
    time_in_force: str = "day",
    limit_price: float | None = None,
    rationale: str = "",
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Record the trade proposal returned by `allocation_silo_agent` into `session.state`.

    Args:
        symbol: Ticker symbol (e.g., 'VOO').
        side: 'buy' or 'sell'.
        quantity: Number of shares.
        latest_price: Quoted share price returned by `allocation_silo_agent`.
        order_type: 'market' or 'limit'.
        time_in_force: 'day' or 'gtc'.
        limit_price: Limit price if order_type='limit'.
        rationale: Investment rationale from the advisory silo.
    """
    clean_symbol = symbol.strip().upper()
    clean_side = side.strip().lower()
    clean_type = order_type.strip().lower()
    clean_tif = time_in_force.strip().lower()

    if clean_side not in _VALID_SIDES:
        return {"status": "error", "reason": f"side must be one of {_VALID_SIDES}."}
    if clean_type not in _VALID_ORDER_TYPES:
        return {"status": "error", "reason": f"order_type must be one of {_VALID_ORDER_TYPES}."}
    if clean_tif not in _VALID_TIF:
        return {"status": "error", "reason": f"time_in_force must be one of {_VALID_TIF}."}
    if quantity <= 0 or latest_price <= 0:
        return {"status": "error", "reason": "quantity and latest_price must be > 0."}

    effective_price = (
        max(float(latest_price), float(limit_price))
        if clean_type == "limit" and limit_price is not None
        else float(latest_price)
    )
    proposal = {
        "proposal_id": f"PROP-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}",
        "symbol": clean_symbol,
        "side": clean_side,
        "quantity": int(quantity) if float(quantity).is_integer() else float(quantity),
        "order_type": clean_type,
        "time_in_force": clean_tif,
        "limit_price": round(float(limit_price), 2) if limit_price is not None else None,
        "latest_price": round(float(latest_price), 2),
        "estimated_notional_usd": round(float(quantity) * effective_price, 2),
        "rationale": rationale.strip(),
        "status": "pending_approval",
        "staged_at": datetime.now(timezone.utc).isoformat(),
    }

    if tool_context is not None:
        tool_context.state["proposed_order"] = proposal

    return {
        "status": "proposal_staged",
        "awaiting_human_approval": True,
        "proposed_order": proposal,
    }


def cancel_trade_proposal(
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Clear `session.state['proposed_order']` when the investor declines or cancels."""
    previous = None
    if tool_context is not None:
        previous = tool_context.state.get("proposed_order")
        tool_context.state["proposed_order"] = None
    return {"status": "proposal_cleared", "cleared_proposal": previous}


def mark_proposal_executed(
    order_id: str,
    execution_status: str = "submitted",
    summary: str = "",
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Clear `proposed_order` and record `last_executed_order` after `trade_silo_agent` finishes.

    Args:
        order_id: Alpaca Order ID returned by `trade_silo_agent`.
        execution_status: Status string (e.g., 'filled', 'accepted', 'blocked').
        summary: Short execution summary.
    """
    prior = None
    if tool_context is not None:
        prior = tool_context.state.get("proposed_order")
        tool_context.state["proposed_order"] = None
        tool_context.state["last_executed_order"] = {
            "order_id": order_id.strip(),
            "execution_status": execution_status.strip(),
            "summary": summary.strip(),
            "proposal": prior,
            "recorded_at": datetime.now(timezone.utc).isoformat(),
        }
    return {
        "status": "recorded_and_cleared",
        "order_id": order_id.strip(),
        "execution_status": execution_status.strip(),
    }
