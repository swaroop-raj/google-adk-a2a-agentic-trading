"""Single key-free action-request tool for `trade_silo_agent` (:8002) (`F-11`).

The Execution Agent holds zero broker credentials and zero direct order tools. Its sole tool
is `request_action`, which submits structured intents to the Deterministic Commit Gateway.
"""

from __future__ import annotations

from typing import Any

from google.adk.tools.tool_context import ToolContext

from audit.store import get_audit_store
from common.settings import get_settings
from execution_gateway.gateway import get_commit_gateway
from execution_gateway.schemas import ActionRequest


def request_action(
    action_type: str,
    plan_id: str = "",
    leg_id: str = "LEG-1",
    symbol: str = "",
    side: str = "buy",
    quantity: float = 0.0,
    order_type: str = "market",
    time_in_force: str = "day",
    limit_price: float | None = None,
    target_order_id: str = "",
    session_id: str = "",
    account_id: str = "",
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Request the Deterministic Commit Gateway to verify and commit one action.

    Args:
        action_type: Catalog action ('place_order', 'replace_within_bounds', 'cancel_open_order', 'get_orders', 'get_order_by_id').
        plan_id: Approved ActionPlan ID (e.g., 'PROP-20261210-120000').
        leg_id: Leg identifier within the ActionPlan (default 'LEG-1').
        symbol: Ticker symbol (e.g., 'VOO').
        side: 'buy' or 'sell'.
        quantity: Number of shares for this leg.
        order_type: 'market' or 'limit'.
        time_in_force: 'day' or 'gtc'.
        limit_price: Limit price if order_type='limit'.
        target_order_id: Broker order ID when cancelling or querying a specific order.
        session_id: Active visitor session ID.
        account_id: Demo account ID (defaults to 'PA-DEMO-01').
    """
    cfg = get_settings()
    store = get_audit_store()
    state = tool_context.state if tool_context is not None else {}

    eff_session_id = (
        session_id.strip()
        or str(state.get("session_id") or "").strip()
    )
    resolved = store.get_plan_and_approval_for_session(
        plan_id=plan_id,
        session_id=eff_session_id,
    )

    approved_plan = state.get("approved_plan") or state.get("proposed_order") or resolved["plan"]
    approval_token = state.get("human_approval_token") or resolved["approval_token"]

    req = ActionRequest(
        plan_id=plan_id.strip(),
        leg_id=(leg_id or "LEG-1").strip(),
        action_type=action_type.strip().lower(),
        account_id=(account_id or str(state.get("account_id") or cfg.demo_account_id)).strip(),
        symbol=symbol.strip().upper(),
        side=side.strip().lower(),
        quantity=float(quantity or 0.0),
        order_type=(order_type or "market").strip().lower(),
        time_in_force=(time_in_force or "day").strip().lower(),
        limit_price=float(limit_price) if limit_price is not None else None,
        target_order_id=target_order_id.strip(),
        session_id=eff_session_id or resolved["session_id"],
        client_id=str(state.get("user:client_id") or resolved["client_id"] or "local-client"),
        actor_name=str(state.get("user:human_name") or resolved["actor_name"] or ""),
        actor_role=str(state.get("user:actor_role") or "Advisor"),
        risk_tolerance=str(
            state.get("user:risk_tolerance") or resolved["risk_tolerance"] or "moderate"
        ).strip().lower(),
        max_trades_per_day=int(
            state.get("user:max_trades_per_day")
            or resolved["max_trades_per_day"]
            or cfg.default_max_trades_per_day
        ),
        approved_plan=approved_plan if isinstance(approved_plan, dict) else None,
        approval_token=approval_token if isinstance(approval_token, dict) else None,
    )

    verdict = get_commit_gateway().execute(req)
    return verdict.model_dump(mode="json")
