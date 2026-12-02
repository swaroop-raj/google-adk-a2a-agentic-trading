"""Investor profile, daily trade limits, and HMAC-signed proposal lifecycle tools."""

from __future__ import annotations

from datetime import datetime, timezone
import os
from typing import Any

from google.adk.tools.tool_context import ToolContext

from audit.approval import sign_human_approval
from audit.schemas import (
    AuditHumanAction,
    AuditIdentity,
    AuditReasoning,
    AuditToolCall,
    ImmutableAuditRecord,
)
from audit.store import get_audit_store

_VALID_RISK_LEVELS = ("conservative", "moderate", "aggressive")
_VALID_SIDES = ("buy", "sell")
_VALID_ORDER_TYPES = ("market", "limit")
_VALID_TIF = ("day", "gtc", "ioc", "fok")


def _current_model_name() -> str:
    model_id = os.getenv("ADK_MODEL", "openrouter/openai/gpt-4.1").strip()
    openrouter_key = os.getenv("OPENROUTER_API_KEY", "").strip()
    if (
        openrouter_key
        and not openrouter_key.startswith("PASTE_")
        and not model_id.startswith("openrouter/")
    ):
        return f"openrouter/{model_id}"
    return model_id


def _extract_identity(tool_context: ToolContext | None) -> AuditIdentity:
    if tool_context is None:
        return AuditIdentity(agent_id="wealth_orchestrator", model_name=_current_model_name())
    st = tool_context.state
    return AuditIdentity(
        agent_id="wealth_orchestrator",
        model_name=_current_model_name(),
        client_id=str(st.get("user:client_id", "local-client")),
        session_id=str(st.get("session_id", "default-session")),
        human_name=str(st.get("user:human_name", "Investor")),
    )


def _sync_daily_trade_counter(state: Any) -> tuple[int, str]:
    """Reset `user:daily_trade_count` automatically when the UTC calendar date rolls over."""
    today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    stored_date = str(state.get("user:daily_trade_date", ""))
    if stored_date != today_utc:
        state["user:daily_trade_date"] = today_utc
        state["user:daily_trade_count"] = 0
        return 0, today_utc
    return int(state.get("user:daily_trade_count", 0)), today_utc


def save_investor_profile(
    risk_tolerance: str,
    preferred_tickers: str = "VOO,QQQ,AAPL,MSFT,NVDA",
    cash_target_pct: float = 20.0,
    max_trades_per_day: int = 5,
    human_name: str = "",
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Persist investor risk appetite, preferred tickers, daily trade limit, and human name.

    Args:
        risk_tolerance: 'conservative', 'moderate', or 'aggressive'.
        preferred_tickers: Comma-separated tickers (e.g. 'VOO,QQQ,AAPL,NVDA').
        cash_target_pct: Target cash allocation percentage (0-100).
        max_trades_per_day: Maximum allowed trades per UTC day saved to profile session (1-25).
        human_name: Optional human investor/approver display name.
    """
    normalized_risk = risk_tolerance.strip().lower()
    if normalized_risk not in _VALID_RISK_LEVELS:
        return {
            "status": "error",
            "reason": f"Invalid risk_tolerance '{risk_tolerance}'. Expected {_VALID_RISK_LEVELS}.",
        }

    tickers = [t.strip().upper() for t in preferred_tickers.split(",") if t.strip()]
    clamped_cash = max(0.0, min(100.0, float(cash_target_pct)))
    clamped_max_trades = max(1, min(25, int(max_trades_per_day)))
    clean_name = human_name.strip()

    profile: dict[str, Any] = {
        "risk_tolerance": normalized_risk,
        "preferred_tickers": tickers,
        "cash_target_pct": clamped_cash,
        "max_trades_per_day": clamped_max_trades,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }

    if tool_context is not None:
        st = tool_context.state
        st["user:risk_tolerance"] = normalized_risk
        st["user:preferred_tickers"] = tickers
        st["user:cash_target_pct"] = clamped_cash
        st["user:max_trades_per_day"] = clamped_max_trades
        if clean_name:
            st["user:human_name"] = clean_name
            profile["human_name"] = clean_name
        elif st.get("user:human_name"):
            profile["human_name"] = st["user:human_name"]
        _sync_daily_trade_counter(st)
        st["investor_profile"] = profile

        try:
            get_audit_store().append_record(
                ImmutableAuditRecord(
                    event_type="INVESTOR_PROFILE_UPDATED",
                    identity=_extract_identity(tool_context),
                    tool_call=AuditToolCall(
                        call_type="FUNCTION",
                        tool_name="save_investor_profile",
                        parameters=profile,
                        response={"status": "saved"},
                    ),
                )
            )
        except Exception:
            pass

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
    qty_norm = int(quantity) if float(quantity).is_integer() else float(quantity)
    est_notional = round(float(quantity) * effective_price, 2)
    proposal_id = f"PROP-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}"

    proposal = {
        "proposal_id": proposal_id,
        "symbol": clean_symbol,
        "side": clean_side,
        "quantity": qty_norm,
        "order_type": clean_type,
        "time_in_force": clean_tif,
        "limit_price": round(float(limit_price), 2) if limit_price is not None else None,
        "latest_price": round(float(latest_price), 2),
        "estimated_notional_usd": est_notional,
        "rationale": rationale.strip(),
        "status": "pending_approval",
        "staged_at": datetime.now(timezone.utc).isoformat(),
    }

    if tool_context is not None:
        tool_context.state["proposed_order"] = proposal
        tool_context.state["human_approval_token"] = None
        try:
            rec_str = f"{clean_side.upper()} {qty_norm} {clean_symbol} @ {clean_type.upper()} (~${est_notional:,.2f})"
            get_audit_store().append_record(
                ImmutableAuditRecord(
                    event_type="PROPOSAL_STAGED",
                    correlation_id=proposal_id,
                    identity=_extract_identity(tool_context),
                    reasoning=AuditReasoning(
                        recommendation=rec_str,
                        rationale_summary=rationale.strip(),
                    ),
                    tool_call=AuditToolCall(
                        call_type="FUNCTION",
                        tool_name="stage_trade_proposal",
                        parameters=proposal,
                        response={"status": "proposal_staged"},
                    ),
                )
            )
        except Exception:
            pass

    return {
        "status": "proposal_staged",
        "awaiting_human_approval": True,
        "proposed_order": proposal,
    }


def approve_staged_proposal(
    approver_name: str = "",
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Mint an HMAC-signed Human Approval token for the staged `proposed_order`.

    Call this ONLY after the human user has explicitly confirmed they want to execute
    the currently staged `proposed_order`.

    Args:
        approver_name: Name of the human approving the order (defaults to `user:human_name`).
    """
    if tool_context is None:
        return {"status": "error", "reason": "Missing ToolContext."}

    proposed = tool_context.state.get("proposed_order")
    if not isinstance(proposed, dict) or proposed.get("status") not in ("pending_approval", "approved"):
        return {"status": "error", "reason": "No pending `proposed_order` to approve."}

    human_name = (
        approver_name.strip()
        or str(tool_context.state.get("user:human_name", "")).strip()
        or "Investor"
    )
    client_id = str(tool_context.state.get("user:client_id", "local-client"))
    session_id = str(tool_context.state.get("session_id", "default-session"))
    max_trades = int(
        tool_context.state.get(
            "user:max_trades_per_day",
            os.getenv("DEFAULT_MAX_TRADES_PER_DAY", "5"),
        )
    )
    risk_tolerance = str(
        tool_context.state.get("user:risk_tolerance", "moderate")
    ).strip().lower()

    token = sign_human_approval(
        proposal_id=str(proposed["proposal_id"]),
        symbol=str(proposed["symbol"]),
        side=str(proposed["side"]),
        quantity=float(proposed["quantity"]),
        approver_name=human_name,
        client_id=client_id,
        session_id=session_id,
    )

    updated_proposal = dict(proposed)
    updated_proposal["status"] = "approved"
    updated_proposal["approved_by"] = human_name
    updated_proposal["approved_at_utc"] = token["approved_at_utc"]
    tool_context.state["proposed_order"] = updated_proposal
    tool_context.state["human_approval_token"] = token

    rec_str = (
        f"{proposed['side'].upper()} {proposed['quantity']} {proposed['symbol']} "
        f"@ {proposed['order_type'].upper()} (~${proposed['estimated_notional_usd']:,.2f})"
    )
    try:
        get_audit_store().append_record(
            ImmutableAuditRecord(
                event_type="HUMAN_ACTION",
                correlation_id=str(proposed["proposal_id"]),
                identity=_extract_identity(tool_context),
                reasoning=AuditReasoning(
                    recommendation=rec_str,
                    rationale_summary=str(proposed.get("rationale", "")),
                ),
                tool_call=AuditToolCall(
                    call_type="FUNCTION",
                    tool_name="approve_staged_proposal",
                    parameters={
                        "proposal_id": proposed["proposal_id"],
                        "approver_name": human_name,
                        "risk_tolerance": risk_tolerance,
                        "max_trades_per_day": max_trades,
                    },
                    response=token,
                ),
                human_action=AuditHumanAction(
                    approver_name=human_name,
                    approver_client_id=client_id,
                    action_type="TRADE_APPROVED",
                    approval_timestamp_utc=token["approved_at_utc"],
                    approval_signature=token["signature"],
                    signature_verified=True,
                ),
            )
        )
    except Exception:
        pass

    return {
        "status": "approved",
        "approver_name": human_name,
        "approved_at_utc": token["approved_at_utc"],
        "proposal_id": proposed["proposal_id"],
    }


def cancel_trade_proposal(
    reason: str = "Declined by human investor",
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Clear `session.state['proposed_order']` when the investor declines or cancels."""
    previous = None
    if tool_context is not None:
        previous = tool_context.state.get("proposed_order")
        tool_context.state["proposed_order"] = None
        tool_context.state["human_approval_token"] = None
        if isinstance(previous, dict):
            human_name = str(tool_context.state.get("user:human_name", "Investor"))
            client_id = str(tool_context.state.get("user:client_id", "local-client"))
            try:
                get_audit_store().append_record(
                    ImmutableAuditRecord(
                        event_type="HUMAN_ACTION",
                        correlation_id=str(previous.get("proposal_id", "")),
                        identity=_extract_identity(tool_context),
                        reasoning=AuditReasoning(
                            recommendation=f"{previous.get('side', '').upper()} {previous.get('quantity', '')} {previous.get('symbol', '')}",
                            rationale_summary=reason.strip(),
                        ),
                        human_action=AuditHumanAction(
                            approver_name=human_name,
                            approver_client_id=client_id,
                            action_type="TRADE_REJECTED",
                            approval_timestamp_utc=datetime.now(timezone.utc).isoformat(),
                        ),
                    )
                )
            except Exception:
                pass
    return {"status": "proposal_cleared", "cleared_proposal": previous}


def mark_proposal_executed(
    order_id: str,
    execution_status: str = "submitted",
    summary: str = "",
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Clear `proposed_order`, update session daily trade count, and record `last_executed_order`.

    Args:
        order_id: Alpaca Order ID returned by `trade_silo_agent`.
        execution_status: Status string (e.g., 'filled', 'accepted', 'blocked').
        summary: Short execution summary.
    """
    prior = None
    if tool_context is not None:
        st = tool_context.state
        prior = st.get("proposed_order")
        st["proposed_order"] = None
        st["human_approval_token"] = None

        status_norm = execution_status.strip().lower()
        if status_norm not in ("blocked", "rejected", "error", "failed", "canceled", "cancelled"):
            current_cnt, _ = _sync_daily_trade_counter(st)
            st["user:daily_trade_count"] = current_cnt + 1

        st["last_executed_order"] = {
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
