"""Increment 2 verification tests: Deterministic Commit Gateway (F-11) & Duplicate Order Protection (F-07)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from google.adk.tools.mcp_tool import McpToolset
import pytest

from allocation_silo_agent.mcp_config import build_scoped_readonly_mcp_env
from audit.approval import sign_action_plan_approval
from audit.otel_tracing import build_styled_agent_graph_dot
from audit.store import get_audit_store
from common.rate_limit import reset_session_rate_limits
from execution_gateway.broker_client import BrokerCredentialHolder
from execution_gateway.gateway import CommitGateway
from execution_gateway.schemas import ActionPlan, ActionRequest
from trade_silo_agent.agent import root_agent as execution_root
from trade_silo_agent.mcp_config import build_keyfree_execution_agent_env


class _FakeBroker(BrokerCredentialHolder):
    """Deterministic in-memory broker double counting exact submit & cancel invocations."""

    def __init__(self) -> None:
        super().__init__()
        self.submitted_orders: list[dict[str, Any]] = []
        self.cancelled_orders: list[str] = []

    def fetch_latest_quote_with_age(self, symbol: str) -> dict[str, Any] | None:
        return {
            "price": 540.00,
            "captured_at": "2026-12-10T14:35:00+00:00",
            "age_seconds": 3.0,
            "source": "fake_broker",
        }

    def submit_paper_order(
        self,
        *,
        symbol: str,
        side: str,
        quantity: float,
        order_type: str,
        time_in_force: str,
        client_order_id: str,
        limit_price: float | None = None,
    ) -> dict[str, Any]:
        if not self.commit_enabled:
            return {"ok": False, "error": "Gateway credential disabled"}
        oid = f"alpaca-ord-{len(self.submitted_orders) + 1:03d}"
        order = {
            "id": oid,
            "client_order_id": client_order_id,
            "symbol": symbol,
            "side": side,
            "qty": str(quantity),
            "type": order_type,
            "time_in_force": time_in_force,
            "status": "filled",
            "filled_qty": str(quantity),
            "filled_avg_price": "540.00",
        }
        self.submitted_orders.append(order)
        return {"ok": True, "order": order}

    def cancel_paper_order(self, order_id: str) -> dict[str, Any]:
        self.cancelled_orders.append(order_id)
        return {"ok": True, "order_id": order_id, "status": "cancelled"}


def test_f11_execution_agent_holds_zero_order_tools_and_zero_broker_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify F-11 AC #1: Execution Agent has no direct order tool, no broker keys, and topology shows Gateway."""
    mcp_tools = [t for t in execution_root.tools if isinstance(t, McpToolset)]
    assert len(mcp_tools) == 0
    tool_names = [getattr(t, "__name__", getattr(t, "name", "")) for t in execution_root.tools]
    assert tool_names == ["request_action"]

    monkeypatch.setenv("ALPACA_API_KEY", "PK_TEST_KEY")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "SK_TEST_SECRET")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-secret")
    monkeypatch.setenv("AUDIT_APPROVAL_SECRET", "hmac-super-secret")

    keyfree_env = build_keyfree_execution_agent_env()
    assert "ALPACA_API_KEY" not in keyfree_env
    assert "ALPACA_SECRET_KEY" not in keyfree_env

    ro_mcp_env = build_scoped_readonly_mcp_env()
    assert "OPENROUTER_API_KEY" not in ro_mcp_env
    assert "AUDIT_APPROVAL_SECRET" not in ro_mcp_env
    assert ro_mcp_env["ALPACA_PAPER_TRADE"] == "true"

    dot = build_styled_agent_graph_dot(expand_silos=True)
    assert "Deterministic Commit Gateway" in dot
    assert "request_action" in dot


def test_f11_action_catalog_never_refused_and_reduce_risk_cancels_without_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify F-11 AC #3 & #4: 'Never' actions refused; cancelling an open order commits without new approval."""
    monkeypatch.setenv("AUDIT_DB_PATH", str(tmp_path / "gw_cat.db"))
    monkeypatch.setenv("ALPACA_PAPER_TRADE", "true")
    monkeypatch.setenv("AUTOHALT_CONTROL_BLOCKS_10M", "25")

    fake_broker = _FakeBroker()
    gw = CommitGateway(broker=fake_broker)

    # 1. 'Never' list actions refused as 'not in the action catalog'
    for forbidden in ("withdraw_funds", "modify_risk_limits", "enable_live_trading"):
        v_never = gw.execute(
            ActionRequest(
                action_type=forbidden,
                session_id="SES-CAT",
                client_id="CLI-CAT",
            )
        )
        assert v_never.allowed is False
        assert v_never.code == "ACTION_NOT_IN_CATALOG"
        assert "not in the action catalog" in v_never.reason.lower()

    # 2. 'Reduce risk' (`cancel_open_order`) commits WITHOUT an approval token and is recorded in ledger
    v_cancel = gw.execute(
        ActionRequest(
            action_type="cancel_open_order",
            target_order_id="open-ord-777",
            session_id="SES-CAT",
            client_id="CLI-CAT",
            actor_name="TradingOps",
        )
    )
    assert v_cancel.allowed is True
    assert v_cancel.code == "CANCELLED_REDUCE_RISK"
    assert fake_broker.cancelled_orders == ["open-ord-777"]

    exec_rows = get_audit_store().query_records(
        session_id="SES-CAT",
        event_type="ORDER_EXECUTION",
    )
    assert len(exec_rows) == 1
    assert exec_rows[0]["payload"]["execution"]["status"] == "cancelled"


def test_f11_plan_mismatch_names_exact_field_stale_quote_and_f07_duplicate_order_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify F-11 AC #2 (outside approved plan names field), stale quote, and F-07 duplicate order block."""
    monkeypatch.setenv("AUDIT_DB_PATH", str(tmp_path / "gw_dup.db"))
    monkeypatch.setenv("ALPACA_PAPER_TRADE", "true")
    monkeypatch.setenv("QUOTE_MAX_AGE_SECONDS", "60")
    monkeypatch.setenv("AUTOHALT_CONTROL_BLOCKS_10M", "25")
    reset_session_rate_limits()

    fake_broker = _FakeBroker()
    gw = CommitGateway(broker=fake_broker)

    plan_dict = {
        "plan_id": "PROP-20261210-1001",
        "account_id": "PA-DEMO-01",
        "symbol": "VOO",
        "side": "buy",
        "quantity": 2,
        "order_type": "market",
        "time_in_force": "day",
        "latest_price": 540.00,
        "price_band_bps": 300,
        "rationale": "Deploy cash into S&P 500 ETF within Moderate cap.",
    }
    plan_model = ActionPlan.from_proposal_dict(plan_dict, session_id="SES-1", client_id="CLI-1")
    tok = sign_action_plan_approval(plan_model, approver_name="DemoReviewer")

    # 1. Field-by-field plan mismatch checks (quantity, symbol, side, order_type, time_in_force, price_bounds)
    mismatch_cases = [
        ({"quantity": 3}, "quantity"),
        ({"symbol": "QQQ"}, "symbol"),
        ({"side": "sell"}, "side"),
        ({"order_type": "limit", "limit_price": 540.0}, "order_type"),
        ({"time_in_force": "gtc"}, "time_in_force"),
    ]
    for overrides, expected_field in mismatch_cases:
        req_kwargs: dict[str, Any] = {
            "plan_id": "PROP-20261210-1001",
            "leg_id": "LEG-1",
            "action_type": "place_order",
            "account_id": "PA-DEMO-01",
            "symbol": "VOO",
            "side": "buy",
            "quantity": 2,
            "order_type": "market",
            "time_in_force": "day",
            "session_id": "SES-1",
            "client_id": "CLI-1",
            "risk_tolerance": "moderate",
            "approved_plan": plan_dict,
            "approval_token": tok,
        }
        req_kwargs.update(overrides)
        v_mis = gw.execute(ActionRequest(**req_kwargs))
        assert v_mis.allowed is False
        assert v_mis.code == "OUTSIDE_APPROVED_PLAN"
        assert "outside approved plan" in v_mis.reason.lower()
        assert expected_field in v_mis.reason

    # Price outside approved bounds (`540 * 1.03 = 556.20`; live quote `575.00` breaches bounds!)
    v_px_bounds = gw.execute(
        ActionRequest(
            plan_id="PROP-20261210-1001",
            leg_id="LEG-1",
            action_type="place_order",
            account_id="PA-DEMO-01",
            symbol="VOO",
            side="buy",
            quantity=2,
            order_type="market",
            time_in_force="day",
            session_id="SES-1",
            client_id="CLI-1",
            risk_tolerance="moderate",
            approved_plan=plan_dict,
            approval_token=tok,
            quote_override={"price": 575.00, "age_seconds": 2.0},
        )
    )
    assert v_px_bounds.allowed is False
    assert v_px_bounds.code == "OUTSIDE_APPROVED_PLAN"
    assert "price_bounds" in v_px_bounds.reason

    # 2. Stale quote (> 60s) blocked
    v_stale = gw.execute(
        ActionRequest(
            plan_id="PROP-20261210-1001",
            leg_id="LEG-1",
            action_type="place_order",
            account_id="PA-DEMO-01",
            symbol="VOO",
            side="buy",
            quantity=2,
            order_type="market",
            time_in_force="day",
            session_id="SES-1",
            client_id="CLI-1",
            risk_tolerance="moderate",
            approved_plan=plan_dict,
            approval_token=tok,
            quote_override={"price": 540.00, "age_seconds": 95.0},
        )
    )
    assert v_stale.allowed is False
    assert v_stale.code == "STALE_QUOTE"

    # 3. Happy-path commit succeeds once with `client_order_id = "PROP-20261210-1001-LEG-1"`
    valid_req = ActionRequest(
        plan_id="PROP-20261210-1001",
        leg_id="LEG-1",
        action_type="place_order",
        account_id="PA-DEMO-01",
        symbol="VOO",
        side="buy",
        quantity=2,
        order_type="market",
        time_in_force="day",
        session_id="SES-1",
        client_id="CLI-1",
        risk_tolerance="moderate",
        approved_plan=plan_dict,
        approval_token=tok,
    )
    v_ok = gw.execute(valid_req)
    assert v_ok.allowed is True
    assert v_ok.code == "COMMITTED"
    assert v_ok.client_order_id == "PROP-20261210-1001-LEG-1"
    assert v_ok.broker_order_id == "alpaca-ord-001"
    assert len(fake_broker.submitted_orders) == 1

    # 4. Retry inside an active 2-leg plan (where full plan token is not yet consumed until final leg)
    #    is blocked deterministically at Step 5 by `client_order_id` (`F-07` AC #1 & #2)
    two_leg_dict = {
        "plan_id": "PROP-20261210-2LEG",
        "account_id": "PA-DEMO-01",
        "legs": [
            {
                "leg_id": "LEG-1",
                "symbol": "VOO",
                "side": "buy",
                "quantity": 1,
                "order_type": "market",
                "time_in_force": "day",
                "reference_price": 540.00,
            },
            {
                "leg_id": "LEG-2",
                "symbol": "BND",
                "side": "buy",
                "quantity": 1,
                "order_type": "market",
                "time_in_force": "day",
                "reference_price": 72.00,
            },
        ],
    }
    two_leg_plan = ActionPlan.from_proposal_dict(two_leg_dict, session_id="SES-1", client_id="CLI-1")
    tok_2leg = sign_action_plan_approval(two_leg_plan, approver_name="DemoReviewer")
    leg1_req = ActionRequest(
        plan_id="PROP-20261210-2LEG",
        leg_id="LEG-1",
        action_type="place_order",
        account_id="PA-DEMO-01",
        symbol="VOO",
        side="buy",
        quantity=1,
        order_type="market",
        time_in_force="day",
        session_id="SES-1",
        client_id="CLI-1",
        risk_tolerance="moderate",
        approved_plan=two_leg_dict,
        approval_token=tok_2leg,
    )
    v_leg1_ok = gw.execute(leg1_req)
    assert v_leg1_ok.allowed is True
    assert len(fake_broker.submitted_orders) == 2

    # Execution Agent retries LEG-1 -> blocked by Step 5 `DUPLICATE_ORDER`, linking original order!
    v_dup = gw.execute(leg1_req)
    assert v_dup.allowed is False
    assert v_dup.code == "DUPLICATE_ORDER"
    assert v_dup.original_order_id == "alpaca-ord-002"
    assert v_dup.original_plan_id == "PROP-20261210-2LEG"
    assert "PROP-20261210-2LEG" in v_dup.reason
    assert len(fake_broker.submitted_orders) == 2

    dry = gw.dry_run_precheck(plan_model)
    assert dry["overall"] == "BLOCK"
