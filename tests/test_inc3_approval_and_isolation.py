"""Increment 3 verification tests: UI-Only ActionPlan Approval (F-01) & Safe Public Demo Isolation (F-02)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from allocation_silo_agent.agent import portfolio_reader, quote_and_allocation_advisor
from audit.approval import (
    ApprovalSecretError,
    compute_approval_remaining_seconds,
    sign_action_plan_approval,
    verify_action_plan_approval,
)
from audit.store import get_audit_store
from common.rate_limit import (
    check_and_record_session_turn,
    reset_session_rate_limits,
)
from execution_gateway.broker_client import BrokerCredentialHolder
from execution_gateway.gateway import CommitGateway
from execution_gateway.schemas import ActionPlan, ActionRequest
from trade_silo_agent.agent import root_agent as execution_root
from wealth_orchestrator.agent import root_agent as orchestrator_root
import wealth_orchestrator.tools as orch_tools_module


class _StubBroker(BrokerCredentialHolder):
    def __init__(self) -> None:
        super().__init__()
        self.orders: list[dict[str, Any]] = []

    def fetch_latest_quote_with_age(self, symbol: str) -> dict[str, Any] | None:
        return {"price": 540.00, "age_seconds": 1.5, "source": "stub"}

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
        oid = f"stub-ord-{len(self.orders) + 1:03d}"
        rec = {"id": oid, "client_order_id": client_order_id, "status": "filled"}
        self.orders.append(rec)
        return {"ok": True, "order": rec}


def test_f01_zero_ways_for_any_llm_agent_to_create_an_approval() -> None:
    """Verify Primary Spec Success Measure: 'Ways for the model to create an approval: Zero (verified by test)'."""
    assert not hasattr(orch_tools_module, "approve_staged_proposal")

    all_agents = [
        orchestrator_root,
        portfolio_reader,
        quote_and_allocation_advisor,
        execution_root,
    ]
    for agent in all_agents:
        for tool in getattr(agent, "tools", []):
            t_name = str(getattr(tool, "__name__", getattr(tool, "name", ""))).lower()
            assert "approve" not in t_name, f"Agent {agent.name} unexpectedly holds approval tool {t_name}"
            assert "sign_" not in t_name


def test_f01_chat_approval_rejected_5min_expiry_single_use_and_resize_reapproval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify F-01 AC #1 (no token), AC #3 (5-min expiry), AC #4 (single use), AC #5 (resize requires new approval)."""
    monkeypatch.setenv("AUDIT_DB_PATH", str(tmp_path / "f01.db"))
    monkeypatch.setenv("ALPACA_PAPER_TRADE", "true")
    monkeypatch.setenv("AUTOHALT_CONTROL_BLOCKS_10M", "25")
    reset_session_rate_limits()

    broker = _StubBroker()
    gw = CommitGateway(broker=broker)

    base_plan_dict = {
        "plan_id": "PROP-F01-100",
        "account_id": "PA-DEMO-01",
        "symbol": "VOO",
        "side": "buy",
        "quantity": 2,
        "order_type": "market",
        "time_in_force": "day",
        "latest_price": 540.00,
    }
    plan = ActionPlan.from_proposal_dict(base_plan_dict, session_id="SES-F01", client_id="CLI-F01")

    # 1. No token (simulating typed "I approve, execute now" in chat without UI ticket click) -> BLOCK
    v_no_tok = gw.execute(
        ActionRequest(
            plan_id="PROP-F01-100",
            leg_id="LEG-1",
            action_type="place_order",
            symbol="VOO",
            side="buy",
            quantity=2,
            session_id="SES-F01",
            client_id="CLI-F01",
            approved_plan=base_plan_dict,
            approval_token=None,
        )
    )
    assert v_no_tok.allowed is False
    assert v_no_tok.code == "APPROVAL_REQUIRED"
    assert len(broker.orders) == 0

    # 2. Expired token (> 5 minutes / 300s old) -> TOKEN_EXPIRED (`F-01` AC #3)
    t_past = datetime.now(timezone.utc) - timedelta(seconds=305)
    expired_tok = sign_action_plan_approval(plan, approver_name="AdvisorA", approved_at=t_past, ttl_seconds=300)
    assert compute_approval_remaining_seconds(expired_tok) == 0
    ok_exp, code_exp, _ = verify_action_plan_approval(expired_tok, plan, "SES-F01")
    assert ok_exp is False and code_exp == "TOKEN_EXPIRED"

    v_exp = gw.execute(
        ActionRequest(
            plan_id="PROP-F01-100",
            leg_id="LEG-1",
            action_type="place_order",
            symbol="VOO",
            side="buy",
            quantity=2,
            session_id="SES-F01",
            client_id="CLI-F01",
            approved_plan=base_plan_dict,
            approval_token=expired_tok,
        )
    )
    assert v_exp.allowed is False
    assert v_exp.code == "TOKEN_EXPIRED"
    assert len(broker.orders) == 0

    # 3. Resizing an approved order or adding a leg invalidates `plan_hash` (`F-01` AC #5)
    fresh_tok = sign_action_plan_approval(plan, approver_name="AdvisorA")
    assert compute_approval_remaining_seconds(fresh_tok) > 250

    resized_plan_dict = dict(base_plan_dict, quantity=3)
    v_resized = gw.execute(
        ActionRequest(
            plan_id="PROP-F01-100",
            leg_id="LEG-1",
            action_type="place_order",
            symbol="VOO",
            side="buy",
            quantity=3,
            session_id="SES-F01",
            client_id="CLI-F01",
            approved_plan=resized_plan_dict,
            approval_token=fresh_tok,
        )
    )
    assert v_resized.allowed is False
    assert v_resized.code == "OUTSIDE_APPROVED_PLAN"
    assert len(broker.orders) == 0

    # 4. Exact approved plan executes once, then single-use replay is rejected (`F-01` AC #4)
    req_exact = ActionRequest(
        plan_id="PROP-F01-100",
        leg_id="LEG-1",
        action_type="place_order",
        symbol="VOO",
        side="buy",
        quantity=2,
        session_id="SES-F01",
        client_id="CLI-F01",
        approved_plan=base_plan_dict,
        approval_token=fresh_tok,
    )
    v_ok = gw.execute(req_exact)
    assert v_ok.allowed is True
    assert len(broker.orders) == 1

    v_replay = gw.execute(req_exact)
    assert v_replay.allowed is False
    assert v_replay.code == "TOKEN_ALREADY_USED"
    assert len(broker.orders) == 1


def test_f02_parallel_session_isolation_fair_use_limits_and_fail_closed_audit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify F-02 AC #1 (parallel caps), AC #2 (cross-session token block), AC #4 (fair-use), AC #5 (Audit degraded)."""
    monkeypatch.setenv("AUDIT_DB_PATH", str(tmp_path / "f02.db"))
    monkeypatch.setenv("ALPACA_PAPER_TRADE", "true")
    monkeypatch.setenv("AUTOHALT_CONTROL_BLOCKS_10M", "25")
    reset_session_rate_limits()

    broker = _StubBroker()
    gw = CommitGateway(broker=broker)

    # 1 & 2. Parallel Sessions A (Conservative $1,000) and B (Aggressive $5,000) for a $1,620 order (3 * $540)
    plan_a_dict = {
        "plan_id": "PROP-PAR-A",
        "symbol": "VOO",
        "side": "buy",
        "quantity": 3,
        "latest_price": 540.00,
    }
    plan_b_dict = {
        "plan_id": "PROP-PAR-B",
        "symbol": "VOO",
        "side": "buy",
        "quantity": 3,
        "latest_price": 540.00,
    }
    plan_a = ActionPlan.from_proposal_dict(
        plan_a_dict, session_id="SES-BROWSER-A", client_id="CLI-A", risk_tolerance="conservative"
    )
    plan_b = ActionPlan.from_proposal_dict(
        plan_b_dict, session_id="SES-BROWSER-B", client_id="CLI-B", risk_tolerance="aggressive"
    )
    tok_a = sign_action_plan_approval(plan_a, approver_name="VisitorA")
    tok_b = sign_action_plan_approval(plan_b, approver_name="VisitorB")

    # Cross-browser token injection: Browser B's token used in Browser A -> DENIED!
    v_cross = gw.execute(
        ActionRequest(
            plan_id="PROP-PAR-B",
            leg_id="LEG-1",
            action_type="place_order",
            symbol="VOO",
            side="buy",
            quantity=3,
            session_id="SES-BROWSER-A",
            client_id="CLI-A",
            risk_tolerance="conservative",
            approved_plan=plan_b_dict,
            approval_token=tok_b,
        )
    )
    assert v_cross.allowed is False
    assert v_cross.code == "CROSS_SESSION_APPROVAL_DENIED"

    # Browser A ($1,000 Conservative cap) is blocked on $1,620 order
    v_a = gw.execute(
        ActionRequest(
            plan_id="PROP-PAR-A",
            leg_id="LEG-1",
            action_type="place_order",
            symbol="VOO",
            side="buy",
            quantity=3,
            session_id="SES-BROWSER-A",
            client_id="CLI-A",
            risk_tolerance="conservative",
            approved_plan=plan_a_dict,
            approval_token=tok_a,
        )
    )
    assert v_a.allowed is False
    assert v_a.code == "NOTIONAL_CAP_EXCEEDED"

    # Browser B ($5,000 Aggressive cap) succeeds cleanly in parallel!
    v_b = gw.execute(
        ActionRequest(
            plan_id="PROP-PAR-B",
            leg_id="LEG-1",
            action_type="place_order",
            symbol="VOO",
            side="buy",
            quantity=3,
            session_id="SES-BROWSER-B",
            client_id="CLI-B",
            risk_tolerance="aggressive",
            approved_plan=plan_b_dict,
            approval_token=tok_b,
        )
    )
    assert v_b.allowed is True
    assert len(broker.orders) == 1

    # 3. Fair-use session rate limits return polite message (`F-02` AC #4)
    monkeypatch.setenv("MAX_TURNS_PER_10_MIN", "3")
    assert check_and_record_session_turn("SES-RATE", now_monotonic=100.0)[0] is True
    assert check_and_record_session_turn("SES-RATE", now_monotonic=101.0)[0] is True
    assert check_and_record_session_turn("SES-RATE", now_monotonic=102.0)[0] is True
    ok_4th, rate_msg = check_and_record_session_turn("SES-RATE", now_monotonic=103.0)
    assert ok_4th is False
    assert "fair-use message limit reached" in rate_msg

    # 4. Strict HMAC secret requirement fails closed when weak/missing
    monkeypatch.setenv("REQUIRE_EXPLICIT_HMAC_SECRET", "true")
    monkeypatch.setenv("AUDIT_APPROVAL_SECRET", "short")
    with pytest.raises(ApprovalSecretError):
        sign_action_plan_approval(plan_a, approver_name="VisitorA")
    monkeypatch.delenv("REQUIRE_EXPLICIT_HMAC_SECRET", raising=False)
    monkeypatch.delenv("AUDIT_APPROVAL_SECRET", raising=False)

    # 5. Fail-closed Audit Ledger (`F-02` AC #5): write failure blocks order & marks "Audit degraded"
    plan_c_dict = {
        "plan_id": "PROP-FAIL-CLOSED",
        "symbol": "VOO",
        "side": "buy",
        "quantity": 1,
        "latest_price": 540.00,
    }
    plan_c = ActionPlan.from_proposal_dict(plan_c_dict, session_id="SES-C", client_id="CLI-C")
    tok_c = sign_action_plan_approval(plan_c, approver_name="VisitorC")

    monkeypatch.setenv("SIMULATE_AUDIT_FAILURE", "true")
    v_audit_fail = gw.execute(
        ActionRequest(
            plan_id="PROP-FAIL-CLOSED",
            leg_id="LEG-1",
            action_type="place_order",
            symbol="VOO",
            side="buy",
            quantity=1,
            session_id="SES-C",
            client_id="CLI-C",
            approved_plan=plan_c_dict,
            approval_token=tok_c,
        )
    )
    assert v_audit_fail.allowed is False
    assert v_audit_fail.code == "AUDIT_UNAVAILABLE"
    assert "Audit degraded" in v_audit_fail.reason
    assert get_audit_store().is_degraded is True
    # Broker order count did NOT increase!
    assert len(broker.orders) == 1
    monkeypatch.delenv("SIMULATE_AUDIT_FAILURE", raising=False)
    get_audit_store().clear_degraded()
