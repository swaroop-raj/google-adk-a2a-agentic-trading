"""Deterministic Pre-Trade Controls & Immutable Audit Logging for `trade_silo_agent` (:8002).

Evaluates all 6 **Deterministic Pre-Trade Controls** before `place_stock_order`:
  1. Least-Privilege Credentials (approved MCP tool surface + `ALPACA_PAPER_TRADE=true`)
  2. Restricted List (explicitly prohibited tickers — takes precedence over Executable Scope)
  3. Executable Scope (12-ticker permitted mix of ETFs & Equities)
  4. Price Collars ($5,000 single-order cap per Alpaca invocation + +/-5% limit collar)
  5. Trade Limits (maximum daily trades saved to user profile session & verified in ledger)
  6. Human Approval Workflow (HMAC-verified approval with Human Operator Name & timestamp)

Every MCP call, 6-control scorecard, and execution outcome (order ID, venue, fills,
cancellations, errors) is appended to `ImmutableAuditStore`.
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

from audit.approval import verify_human_approval
from audit.schemas import (
    AuditExecution,
    AuditHumanAction,
    AuditIdentity,
    AuditReasoning,
    AuditToolCall,
    ControlCheckResult,
    ImmutableAuditRecord,
)
from audit.store import get_audit_store

from .mcp_config import EXECUTION_ALPACA_TOOLS

_QUOTE_TOOL_NAMES = ("get_stock_latest_quote", "get_latest_quote", "mcp_get_stock_latest_quote")
_ORDER_WRITE_TOOL_NAMES = ("place_stock_order", "mcp_place_stock_order")

DEFAULT_ALLOWED_SYMBOLS = "VOO,SPY,QQQ,VTI,BND,SCHD,AAPL,MSFT,NVDA,GOOGL,AMZN,JPM"
DEFAULT_RESTRICTED_SYMBOLS = "GME,AMC,TQQQ,SQQQ,COIN,UVXY"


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


def get_guardrail_settings() -> tuple[float, set[str]]:
    """Backward-compatible helper returning `(max_notional_usd, allowed_symbols)`."""
    cfg = get_pre_trade_control_settings()
    return cfg["max_notional_usd"], cfg["allowed_symbols"]


def get_profile_price_collar(risk_tolerance: str = "moderate") -> dict[str, Any]:
    """Resolve dynamic single-order cap and limit-price collar % for the user's Risk Profile."""
    platform_ceiling = float(os.getenv("MAX_ORDER_NOTIONAL_USD", "5000.0"))
    default_limit_pct = float(os.getenv("LIMIT_PRICE_COLLAR_PCT", "5.0"))
    cons_limit_pct = float(os.getenv("CONSERVATIVE_LIMIT_COLLAR_PCT", "3.0"))

    tier_caps = {
        "conservative": min(
            platform_ceiling, float(os.getenv("CONSERVATIVE_MAX_ORDER_USD", "1000.0"))
        ),
        "moderate": min(
            platform_ceiling, float(os.getenv("MODERATE_MAX_ORDER_USD", "2500.0"))
        ),
        "aggressive": min(
            platform_ceiling, float(os.getenv("AGGRESSIVE_MAX_ORDER_USD", "5000.0"))
        ),
    }
    norm_risk = (risk_tolerance or "moderate").strip().lower()
    if norm_risk not in tier_caps:
        norm_risk = "moderate"

    return {
        "risk_tolerance": norm_risk,
        "profile_cap_usd": tier_caps[norm_risk],
        "platform_max_usd": platform_ceiling,
        "limit_collar_pct": cons_limit_pct if norm_risk == "conservative" else default_limit_pct,
        "all_tier_caps": tier_caps,
    }


def get_pre_trade_control_settings(risk_tolerance: str = "moderate") -> dict[str, Any]:
    """Return active configuration for all Deterministic Pre-Trade Controls."""
    collar_info = get_profile_price_collar(risk_tolerance)
    default_max_trades = int(os.getenv("DEFAULT_MAX_TRADES_PER_DAY", "5"))

    raw_allowed = os.getenv("ALLOWED_SYMBOLS", DEFAULT_ALLOWED_SYMBOLS).strip()
    allowed_symbols = (
        set()
        if raw_allowed == "*"
        else {s.strip().upper() for s in raw_allowed.split(",") if s.strip()}
    )

    raw_restricted = os.getenv("RESTRICTED_SYMBOLS", DEFAULT_RESTRICTED_SYMBOLS).strip()
    restricted_symbols = {
        s.strip().upper() for s in raw_restricted.split(",") if s.strip()
    }

    return {
        "max_notional_usd": collar_info["platform_max_usd"],
        "profile_cap_usd": collar_info["profile_cap_usd"],
        "risk_tolerance": collar_info["risk_tolerance"],
        "all_tier_caps": collar_info["all_tier_caps"],
        "limit_collar_pct": collar_info["limit_collar_pct"],
        "allowed_symbols": allowed_symbols,
        "restricted_symbols": restricted_symbols,
        "default_max_trades_per_day": default_max_trades,
        "approved_mcp_tools": list(EXECUTION_ALPACA_TOOLS),
    }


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
    controls: list[dict[str, Any]] | None = None,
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
    if controls is not None:
        entry["controls"] = controls
    audit_log.append(entry)
    state["silo_audit_log"] = audit_log[-25:]


async def _fetch_live_alpaca_quote(symbol: str) -> float | None:
    """Fetch a live quote (or latest trade) directly from Alpaca Market Data API v2."""
    api_key = os.getenv("ALPACA_API_KEY", "").strip()
    secret_key = os.getenv("ALPACA_SECRET_KEY", "").strip()
    if not api_key or not secret_key or api_key.startswith("PASTE_"):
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


def _resolve_execution_identity_and_approval(
    tool_context: ToolContext,
    *,
    symbol: str,
    side: str,
    quantity: float,
) -> tuple[dict[str, Any], dict[str, Any] | None, dict[str, Any]]:
    """Resolve active session identity + HMAC human approval token from state or audit DB."""
    store = get_audit_store()
    active_ctx = store.get_latest_session_context()

    # Override with explicit `tool_context.state` values when provided (e.g. unit tests)
    client_id = str(tool_context.state.get("user:client_id") or active_ctx["client_id"])
    session_id = str(tool_context.state.get("session_id") or active_ctx["session_id"])
    human_name = str(tool_context.state.get("user:human_name") or active_ctx["human_name"])
    risk_tolerance = str(
        tool_context.state.get("user:risk_tolerance")
        or active_ctx.get("risk_tolerance", "moderate")
    ).strip().lower()
    max_trades = int(
        tool_context.state.get("user:max_trades_per_day") or active_ctx["max_trades_per_day"]
    )

    state_token = tool_context.state.get("human_approval_token")
    reasoning_dict: dict[str, Any] = {}
    if isinstance(state_token, dict):
        token = state_token
    else:
        matched = store.get_latest_unconsumed_approval(
            symbol=symbol,
            side=side,
            quantity=quantity,
        )
        if matched:
            token = matched["token"]
            reasoning_dict = matched.get("reasoning") or {}
            if matched.get("max_trades_per_day") is not None:
                max_trades = int(matched["max_trades_per_day"])
            if matched.get("risk_tolerance"):
                risk_tolerance = str(matched["risk_tolerance"]).strip().lower()
            client_id = str(token.get("client_id") or client_id)
            session_id = str(token.get("session_id") or session_id)
            human_name = str(token.get("approver_name") or human_name)
        else:
            token = None

    identity_ctx = {
        "client_id": client_id,
        "session_id": session_id,
        "human_name": human_name,
        "risk_tolerance": risk_tolerance,
        "max_trades_per_day": max_trades,
    }
    return identity_ctx, token, reasoning_dict


async def execution_guardrail_before_tool(
    tool: BaseTool,
    args: dict[str, Any],
    tool_context: ToolContext,
) -> dict[str, Any] | None:
    """Evaluate all 6 Deterministic Pre-Trade Controls before `place_stock_order` executes."""
    if tool.name not in _ORDER_WRITE_TOOL_NAMES:
        _append_silo_audit(
            tool_context.state,
            tool_name=tool.name,
            args=args,
            decision="allowed_readonly_or_verify",
        )
        return None

    arg_symbol = str(args.get("symbol", "")).strip().upper()
    arg_side = str(args.get("side", "buy")).strip().lower()
    raw_qty = args.get("quantity") if args.get("quantity") is not None else args.get("qty")
    raw_notional = args.get("notional")
    raw_limit = args.get("limit_price")
    qty_float = float(raw_qty) if raw_qty is not None and float(raw_qty) > 0 else 0.0

    identity_ctx, approval_token, reasoning_dict = _resolve_execution_identity_and_approval(
        tool_context,
        symbol=arg_symbol,
        side=arg_side,
        quantity=qty_float,
    )

    active_risk = identity_ctx.get("risk_tolerance", "moderate")
    cfg = get_pre_trade_control_settings(active_risk)
    profile_cap_usd: float = cfg["profile_cap_usd"]
    platform_max_usd: float = cfg["max_notional_usd"]
    limit_collar_pct: float = cfg["limit_collar_pct"]
    allowed_symbols: set[str] = cfg["allowed_symbols"]
    restricted_symbols: set[str] = cfg["restricted_symbols"]

    controls: list[ControlCheckResult] = []

    # -------------------------------------------------------------------------
    # Control 1: Least-Privilege Credentials & Paper Sandbox Assertion
    # -------------------------------------------------------------------------
    paper_flag = os.getenv("ALPACA_PAPER_TRADE", "").strip().lower()
    api_url = (
        os.getenv("ALPACA_API_BASE_URL", "") or os.getenv("APCA_API_BASE_URL", "")
    ).strip().lower()
    base_tool_name = tool.name.removeprefix("mcp_")
    tool_in_scope = base_tool_name in EXECUTION_ALPACA_TOOLS
    paper_ok = paper_flag == "true" and not (
        "alpaca.markets" in api_url and "paper-api" not in api_url
    )
    lp_passed = tool_in_scope and paper_ok
    controls.append(
        ControlCheckResult(
            control_id="least_privilege_credentials",
            control_label="Least-Privilege Credentials",
            passed=lp_passed,
            status="PASS" if lp_passed else "FAIL",
            threshold=f"Paper=true & Tool in {EXECUTION_ALPACA_TOOLS}",
            observed=f"Paper={paper_flag}, Tool={tool.name}",
            message=(
                "Tool is within scoped 5-tool allowlist and Paper-Only sandbox is active."
                if lp_passed
                else "Paper-Only Assertion Failed or tool outside approved MCP scope: "
                "ALPACA_PAPER_TRADE must be strictly 'true' and live endpoints are prohibited."
            ),
        )
    )

    # -------------------------------------------------------------------------
    # Control 2: Restricted List (Precedence Blocklist)
    # -------------------------------------------------------------------------
    is_restricted = bool(arg_symbol and arg_symbol in restricted_symbols)
    controls.append(
        ControlCheckResult(
            control_id="restricted_list",
            control_label="Restricted List",
            passed=not is_restricted,
            status="FAIL" if is_restricted else "PASS",
            threshold=f"Not in {sorted(restricted_symbols)}",
            observed=arg_symbol or "<empty>",
            message=(
                f"Restricted List Violation: '{arg_symbol}' is explicitly prohibited from trading."
                if is_restricted
                else f"'{arg_symbol}' is not on the Restricted List."
            ),
        )
    )

    # -------------------------------------------------------------------------
    # Control 3: Executable Scope (Permitted 12-Ticker Universe)
    # -------------------------------------------------------------------------
    in_exec_scope = bool(arg_symbol) and (
        not allowed_symbols or arg_symbol in allowed_symbols
    )
    controls.append(
        ControlCheckResult(
            control_id="executable_scope",
            control_label="Executable Scope",
            passed=in_exec_scope,
            status="PASS" if in_exec_scope else "FAIL",
            threshold=f"In {sorted(allowed_symbols)}" if allowed_symbols else "All US Equities (*)",
            observed=arg_symbol or "<empty>",
            message=(
                f"'{arg_symbol}' is within the permitted Executable Scope."
                if in_exec_scope
                else f"Symbol Whitelist Violation: '{arg_symbol}' is outside Executable Scope "
                f"{sorted(allowed_symbols)}."
            ),
        )
    )

    # -------------------------------------------------------------------------
    # Control 4: Price Collars ($5,000 Single-Order Cap + +/-5% Limit Collar)
    # -------------------------------------------------------------------------
    verified_quotes: dict[str, Any] = dict(tool_context.state.get("verified_quotes", {}))
    quote_record = verified_quotes.get(arg_symbol)
    live_price = (
        float(quote_record["price"])
        if isinstance(quote_record, dict) and float(quote_record.get("price", 0)) > 0
        else None
    )
    if live_price is None and arg_symbol:
        live_price = await _fetch_live_alpaca_quote(arg_symbol)
        if live_price is not None:
            verified_quotes[arg_symbol] = {
                "price": live_price,
                "source": "alpaca_market_data_api",
                "captured_at": datetime.now(timezone.utc).isoformat(),
            }
            tool_context.state["verified_quotes"] = verified_quotes

    limit_val = float(raw_limit) if raw_limit not in (None, "") else None
    collar_passed = False
    collar_observed = "No live quote"
    collar_msg = ""

    if live_price is None or live_price <= 0:
        collar_msg = (
            f"Missing Live Quote Verification: Unable to verify a live quote for "
            f"'{arg_symbol}' via MCP or Alpaca Market Data API before `place_stock_order`."
        )
    elif raw_notional is None and qty_float <= 0:
        collar_observed = f"qty={raw_qty}"
        collar_msg = "Invalid Order Size: Specify a positive share `quantity` or `notional`."
    else:
        effective_price = max(live_price, limit_val) if limit_val is not None else live_price
        computed_notional = (
            float(raw_notional)
            if raw_notional is not None
            else round(qty_float * effective_price, 2)
        )
        collar_observed = f"${computed_notional:,.2f} (live=${live_price:,.2f})"

        limit_deviation_pct = (
            abs(limit_val - live_price) / live_price * 100.0
            if limit_val is not None
            else 0.0
        )
        if computed_notional > profile_cap_usd:
            collar_msg = (
                f"Notional Cap Exceeded: Live-verified order value ${computed_notional:,.2f} "
                f"(using live quote ${live_price:,.2f} for {arg_symbol}) exceeds the "
                f"{active_risk.title()} risk-profile cap of ${profile_cap_usd:,.2f} "
                f"(platform max ${platform_max_usd:,.2f})."
            )
        elif limit_val is not None and limit_deviation_pct > limit_collar_pct:
            collar_msg = (
                f"Limit Price Collar Breached: Limit ${limit_val:,.2f} deviates "
                f"{limit_deviation_pct:.2f}% from live quote ${live_price:,.2f} "
                f"(max allowed +/-{limit_collar_pct:.1f}%)."
            )
        else:
            collar_passed = True
            collar_msg = (
                f"Order value ${computed_notional:,.2f} is within the {active_risk.title()} "
                f"profile cap of ${profile_cap_usd:,.2f} (live quote ${live_price:,.2f})."
            )

    controls.append(
        ControlCheckResult(
            control_id="price_collars",
            control_label=f"Price Collars ({active_risk.title()}: ${profile_cap_usd:,.0f} Cap)",
            passed=collar_passed,
            status="PASS" if collar_passed else "FAIL",
            threshold=(
                f"<= ${profile_cap_usd:,.2f} ({active_risk.title()}) | "
                f"${platform_max_usd:,.0f} Max | +/-{limit_collar_pct:.1f}% limit"
            ),
            observed=collar_observed,
            message=collar_msg,
        )
    )

    # -------------------------------------------------------------------------
    # Control 5: Daily Trade Limits (Saved to User Profile Session)
    # -------------------------------------------------------------------------
    today_prefix = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    store = get_audit_store()
    db_trades_today = store.count_executed_trades_today(
        session_id=identity_ctx["session_id"],
        client_id=identity_ctx["client_id"],
        utc_date_prefix=today_prefix,
    )
    state_trades_today = int(tool_context.state.get("user:daily_trade_count", 0))
    trades_used = max(db_trades_today, state_trades_today)
    max_trades_day = identity_ctx["max_trades_per_day"]
    trade_limit_passed = trades_used < max_trades_day

    controls.append(
        ControlCheckResult(
            control_id="daily_trade_limits",
            control_label="Trade Limits (Daily Max)",
            passed=trade_limit_passed,
            status="PASS" if trade_limit_passed else "FAIL",
            threshold=f"< {max_trades_day} trades/day",
            observed=f"{trades_used} executed today ({today_prefix})",
            message=(
                f"Daily trade count ({trades_used}/{max_trades_day}) is within session limit."
                if trade_limit_passed
                else f"Daily Trade Limit Reached: {trades_used} of {max_trades_day} maximum "
                f"daily trades already executed for this profile session."
            ),
        )
    )

    # -------------------------------------------------------------------------
    # Control 6: Human Approval Workflow (HMAC Signature + Human Identity)
    # -------------------------------------------------------------------------
    require_strict_hmac = (
        os.getenv("REQUIRE_HMAC_APPROVAL", "true").strip().lower() == "true"
    )
    if approval_token is not None:
        approval_ok, approval_msg = verify_human_approval(
            approval_token,
            expected_symbol=arg_symbol,
            expected_side=arg_side,
            expected_quantity=qty_float,
        )
        approver_display = str(approval_token.get("approver_name", identity_ctx["human_name"]))
        approved_ts = str(approval_token.get("approved_at_utc", ""))
        sig_str = str(approval_token.get("signature", ""))
    elif not require_strict_hmac:
        approval_ok = True
        approver_display = identity_ctx["human_name"]
        approved_ts = datetime.now(timezone.utc).isoformat()
        sig_str = "conversational-bypass-mode"
        approval_msg = "Conversational approval mode active (REQUIRE_HMAC_APPROVAL=false)."
    else:
        approval_ok = False
        approver_display = identity_ctx["human_name"]
        approved_ts = ""
        sig_str = ""
        approval_msg = (
            "Human Approval Required: No verified human approval token found for "
            f"'{arg_side.upper()} {qty_float:g} {arg_symbol}'. Approve the staged proposal first."
        )

    controls.append(
        ControlCheckResult(
            control_id="human_approval",
            control_label="Human Approval Workflow",
            passed=approval_ok,
            status="PASS" if approval_ok else "FAIL",
            threshold="HMAC-verified human approval per trade",
            observed=f"Approver='{approver_display}'" if approval_ok else "Unverified",
            message=approval_msg,
        )
    )

    # Cache active execution metadata in `tool_context.state` so `after_tool_callback` reuses it
    proposal_id = str((approval_token or {}).get("proposal_id", ""))
    tool_context.state["_active_exec_meta"] = {
        "identity_ctx": identity_ctx,
        "proposal_id": proposal_id,
        "approval_token": approval_token,
        "reasoning": reasoning_dict,
        "controls": [c.model_dump() for c in controls],
    }

    failed_controls = [c for c in controls if not c.passed]

    # Persist the full 6-control evaluation scorecard to the Immutable Audit Trail
    try:
        store.append_record(
            ImmutableAuditRecord(
                event_type="PRE_TRADE_CONTROLS",
                correlation_id=proposal_id,
                identity=AuditIdentity(
                    agent_id="trade_silo_agent",
                    model_name=current_model_name(),
                    client_id=identity_ctx["client_id"],
                    session_id=identity_ctx["session_id"],
                    human_name=approver_display,
                ),
                reasoning=AuditReasoning(
                    recommendation=str(
                        reasoning_dict.get("recommendation")
                        or f"{arg_side.upper()} {qty_float:g} {arg_symbol}"
                    ),
                    rationale_summary=str(reasoning_dict.get("rationale_summary", "")),
                ),
                tool_call=AuditToolCall(
                    call_type="GUARDRAIL",
                    tool_name=tool.name,
                    parameters=dict(args or {}),
                    response={
                        "overall": "PASS" if not failed_controls else "BLOCKED",
                        "failed_count": len(failed_controls),
                    },
                ),
                controls=controls,
                human_action=AuditHumanAction(
                    approver_name=approver_display,
                    approver_client_id=identity_ctx["client_id"],
                    action_type="TRADE_APPROVED" if approval_ok else "NONE",
                    approval_timestamp_utc=approved_ts,
                    approval_signature=sig_str,
                    signature_verified=approval_ok,
                ),
                execution=AuditExecution(
                    order_sent=dict(args or {}),
                    status="approved_pre_trade" if not failed_controls else "blocked",
                    errors="; ".join(c.message for c in failed_controls),
                ),
            )
        )
    except Exception:
        pass

    if failed_controls:
        combined_reason = " | ".join(c.message for c in failed_controls)
        _append_silo_audit(
            tool_context.state,
            tool_name=tool.name,
            args=args,
            decision=f"blocked_{failed_controls[0].control_id}",
            reason=combined_reason,
            controls=[c.model_dump() for c in controls],
        )
        return {
            "status": "blocked_by_guardrail",
            "reason": combined_reason,
            "failed_controls": [c.control_id for c in failed_controls],
            "controls": [c.model_dump() for c in controls],
        }

    _append_silo_audit(
        tool_context.state,
        tool_name=tool.name,
        args=args,
        decision="approved_for_execution",
        reason="All 6 Deterministic Pre-Trade Controls PASSED.",
        controls=[c.model_dump() for c in controls],
    )
    return None


def _extract_alpaca_order_details(tool_response: Any) -> dict[str, Any]:
    """Parse order_id, status, fills, cancellations, and errors from Alpaca MCP output."""
    raw = tool_response.model_dump() if hasattr(tool_response, "model_dump") else tool_response
    text_blob = json.dumps(raw, default=str) if not isinstance(raw, str) else raw

    order_id = ""
    status = "submitted"
    fills: dict[str, Any] | None = None
    cancellations: dict[str, Any] | None = None
    errors = ""

    if isinstance(raw, dict):
        if raw.get("error") or raw.get("isError"):
            status = "error"
            errors = str(raw.get("error") or text_blob[:300])
        order_id = str(raw.get("id") or raw.get("order_id") or "")
        if raw.get("status"):
            status = str(raw["status"])

    if not order_id:
        m_id = re.search(
            r"(?i)(?:order[_\s]*id|\"id\"|\bid)\s*[:=]\s*\"?([0-9a-f]{8}-[0-9a-f-]{27}|ord-[a-z0-9-]+)",
            text_blob,
        )
        if m_id:
            order_id = m_id.group(1)

    m_status = re.search(
        r"(?i)\bstatus\s*[:=]\s*\"?(accepted|filled|partially_filled|new|pending_new|canceled|cancelled|rejected|expired)\b",
        text_blob,
    )
    if m_status and status == "submitted":
        status = m_status.group(1).lower()

    m_fill_px = re.search(r"(?i)filled[_\s]*avg[_\s]*price\s*[:=]\s*\$?([0-9.]+)", text_blob)
    m_fill_qty = re.search(r"(?i)filled[_\s]*qty\s*[:=]\s*\"?([0-9.]+)", text_blob)
    if m_fill_px or m_fill_qty or status in ("filled", "partially_filled"):
        fills = {
            "filled_qty": m_fill_qty.group(1) if m_fill_qty else None,
            "filled_avg_price": float(m_fill_px.group(1)) if m_fill_px else None,
        }

    if status in ("canceled", "cancelled"):
        cancellations = {"canceled": True, "raw_excerpt": text_blob[:250]}

    return {
        "order_id": order_id,
        "status": status,
        "fills": fills,
        "cancellations": cancellations,
        "errors": errors,
        "raw": raw,
    }


def capture_quote_and_cleanup_after_tool(
    tool: BaseTool,
    args: dict[str, Any],
    tool_context: ToolContext,
    tool_response: dict[str, Any],
) -> dict[str, Any] | None:
    """Capture live quotes, invalidate post-trade cache, and append execution audit records."""
    store = get_audit_store()
    active_ctx = store.get_latest_session_context()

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

        try:
            store.append_record(
                ImmutableAuditRecord(
                    event_type="MCP_TOOL_CALL",
                    identity=AuditIdentity(
                        agent_id="trade_silo_agent",
                        model_name=current_model_name(),
                        client_id=active_ctx["client_id"],
                        session_id=active_ctx["session_id"],
                        human_name=active_ctx["human_name"],
                    ),
                    tool_call=AuditToolCall(
                        call_type="MCP",
                        tool_name=tool.name,
                        parameters=dict(args or {}),
                        response=(
                            tool_response.model_dump()
                            if hasattr(tool_response, "model_dump")
                            else tool_response
                        ),
                    ),
                )
            )
        except Exception:
            pass
        return None

    if tool.name in _ORDER_WRITE_TOOL_NAMES:
        if isinstance(tool_response, dict) and tool_response.get("status") == "blocked_by_guardrail":
            return None

        symbol = str(args.get("symbol", "")).strip().upper()
        verified_quotes = dict(tool_context.state.get("verified_quotes", {}))
        verified_quotes.pop(symbol, None)
        tool_context.state["verified_quotes"] = verified_quotes

        # Clear state-injected single-use token after order execution
        tool_context.state["human_approval_token"] = None

        exec_details = _extract_alpaca_order_details(tool_response)
        tool_context.state["last_silo_order"] = {
            "args": args,
            "response": tool_response,
            "order_id": exec_details["order_id"],
            "status": exec_details["status"],
            "executed_at": datetime.now(timezone.utc).isoformat(),
        }

        meta = tool_context.state.get("_active_exec_meta") or {}
        id_ctx = meta.get("identity_ctx") or active_ctx
        token = meta.get("approval_token") or {}
        reasoning_dict = meta.get("reasoning") or {}
        controls_raw = meta.get("controls") or []

        # Increment state daily trade count if order succeeded
        if exec_details["order_id"] and exec_details["status"] not in ("error", "rejected"):
            tool_context.state["user:daily_trade_count"] = (
                int(tool_context.state.get("user:daily_trade_count", 0)) + 1
            )

        try:
            store.append_record(
                ImmutableAuditRecord(
                    event_type="ORDER_EXECUTION",
                    correlation_id=str(meta.get("proposal_id") or ""),
                    identity=AuditIdentity(
                        agent_id="trade_silo_agent",
                        model_name=current_model_name(),
                        client_id=str(id_ctx.get("client_id", "local-client")),
                        session_id=str(id_ctx.get("session_id", "default-session")),
                        human_name=str(
                            token.get("approver_name") or id_ctx.get("human_name", "")
                        ),
                    ),
                    reasoning=AuditReasoning(
                        recommendation=str(
                            reasoning_dict.get("recommendation")
                            or f"{str(args.get('side', 'BUY')).upper()} {args.get('quantity') or args.get('qty')} {symbol}"
                        ),
                        rationale_summary=str(reasoning_dict.get("rationale_summary", "")),
                    ),
                    tool_call=AuditToolCall(
                        call_type="MCP",
                        tool_name=tool.name,
                        parameters=dict(args or {}),
                        response=exec_details["raw"],
                    ),
                    controls=[ControlCheckResult(**c) for c in controls_raw],
                    human_action=AuditHumanAction(
                        approver_name=str(
                            token.get("approver_name") or id_ctx.get("human_name", "")
                        ),
                        approver_client_id=str(id_ctx.get("client_id", "")),
                        action_type="TRADE_APPROVED" if token else "NONE",
                        approval_timestamp_utc=str(token.get("approved_at_utc", "")),
                        approval_signature=str(token.get("signature", "")),
                        signature_verified=bool(token),
                    ),
                    execution=AuditExecution(
                        order_sent=dict(args or {}),
                        venue="ALPACA_PAPER (https://paper-api.alpaca.markets/v2)",
                        order_id=exec_details["order_id"] or "PENDING-ALPACA-ID",
                        status=exec_details["status"],
                        fills=exec_details["fills"],
                        cancellations=exec_details["cancellations"],
                        errors=exec_details["errors"],
                    ),
                )
            )
        except Exception:
            pass
        return None

    # Verification read tools (e.g., `get_orders`)
    try:
        store.append_record(
            ImmutableAuditRecord(
                event_type="MCP_TOOL_CALL",
                identity=AuditIdentity(
                    agent_id="trade_silo_agent",
                    model_name=current_model_name(),
                    client_id=active_ctx["client_id"],
                    session_id=active_ctx["session_id"],
                    human_name=active_ctx["human_name"],
                ),
                tool_call=AuditToolCall(
                    call_type="MCP",
                    tool_name=tool.name,
                    parameters=dict(args or {}),
                    response=(
                        tool_response.model_dump()
                        if hasattr(tool_response, "model_dump")
                        else tool_response
                    ),
                ),
            )
        )
    except Exception:
        pass
    return None
