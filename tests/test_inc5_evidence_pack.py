"""Increment 5 verification tests: 6-Step Order Evidence Pack & Automatic Fill Reconciler (F-04)."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
from typing import Any

import pytest

from audit.approval import sign_action_plan_approval
from audit.evidence_pack import (
    build_order_evidence_pack,
    export_evidence_pack_html,
    export_evidence_pack_json,
    list_recent_evidence_plans,
)
from audit.schemas import (
    AuditIdentity,
    AuditReasoning,
    AuditToolCall,
    ImmutableAuditRecord,
)
from audit.store import get_audit_store
from common.rate_limit import reset_session_rate_limits
from execution_gateway.broker_client import BrokerCredentialHolder
from execution_gateway.gateway import CommitGateway
from execution_gateway.reconciler import FillReconciler
from execution_gateway.schemas import ActionPlan, ActionRequest


class _ReconcilingBroker(BrokerCredentialHolder):
    """Simulates an order submitted as `'pending_new'` that transitions to `'filled'` on poll #2."""

    def __init__(self, *, final_status: str = "filled") -> None:
        super().__init__()
        self.poll_count = 0
        self.final_status = final_status
        self.orders_by_id: dict[str, dict[str, Any]] = {}

    def fetch_latest_quote_with_age(self, symbol: str) -> dict[str, Any] | None:
        return {"price": 540.00, "age_seconds": 2.0, "source": "recon_stub"}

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
        oid = f"ord-{len(self.orders_by_id) + 1:03d}"
        rec = {
            "id": oid,
            "client_order_id": client_order_id,
            "symbol": symbol,
            "side": side,
            "qty": str(quantity),
            "status": "pending_new",
        }
        self.orders_by_id[oid] = rec
        return {"ok": True, "order": rec}

    def get_paper_order(self, order_id: str) -> dict[str, Any]:
        self.poll_count += 1
        order = dict(self.orders_by_id[order_id])
        if self.poll_count >= 2:
            order["status"] = self.final_status
            if self.final_status == "filled":
                order["filled_qty"] = order["qty"]
                order["filled_avg_price"] = "540.12"
                order["filled_at"] = "2026-12-10T15:00:02Z"
        return {"ok": True, "order": order}


def test_f04_filled_order_6_steps_reconciliation_queued_market_closed_and_exports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify F-04 AC #1 (6 steps), AC #4 (JSON/HTML export), AC #5 (never raw pending_new/new)."""
    monkeypatch.setenv("AUDIT_DB_PATH", str(tmp_path / "f04.db"))
    monkeypatch.setenv("ALPACA_PAPER_TRADE", "true")
    reset_session_rate_limits()

    store = get_audit_store()
    broker = _ReconcilingBroker(final_status="filled")
    gw = CommitGateway(broker=broker)
    reconciler = FillReconciler(broker=broker)

    plan_id = "PROP-F04-FILLED"
    plan_dict = {
        "plan_id": plan_id,
        "account_id": "PA-DEMO-01",
        "symbol": "VOO",
        "side": "buy",
        "quantity": 2,
        "order_type": "market",
        "time_in_force": "day",
        "latest_price": 540.00,
        "rationale": "Core S&P 500 allocation within Moderate cap.",
    }
    store.append_record(
        ImmutableAuditRecord(
            event_type="PROPOSAL_STAGED",
            correlation_id=plan_id,
            identity=AuditIdentity(
                agent_id="allocation_silo_agent",
                model_name="openrouter/openai/gpt-4.1",
                model_version="gpt-4.1-2025-04-14",
                client_id="CLI-F04",
                session_id="SES-F04",
                human_name="ReviewerOne",
            ),
            reasoning=AuditReasoning(
                recommendation="BUY 2 VOO @ MARKET",
                rationale_summary=plan_dict["rationale"],
            ),
            tool_call=AuditToolCall(
                call_type="FUNCTION",
                tool_name="stage_trade_proposal",
                parameters=plan_dict,
                response={"status": "proposal_staged"},
            ),
        )
    )

    plan = ActionPlan.from_proposal_dict(plan_dict, session_id="SES-F04", client_id="CLI-F04")
    tok = sign_action_plan_approval(plan, approver_name="ReviewerOne")

    v_sub = gw.execute(
        ActionRequest(
            plan_id=plan_id,
            leg_id="LEG-1",
            action_type="place_order",
            account_id="PA-DEMO-01",
            symbol="VOO",
            side="buy",
            quantity=2,
            session_id="SES-F04",
            client_id="CLI-F04",
            actor_name="ReviewerOne",
            approved_plan=plan_dict,
            approval_token=tok,
        )
    )
    assert v_sub.allowed is True
    assert v_sub.display_status not in ("pending_new", "new")

    # Reconcile during market open -> transitions automatically to 'Filled'
    rec_res = reconciler.reconcile_order(
        plan_id=plan_id,
        order_id=v_sub.broker_order_id,
        client_order_id=v_sub.client_order_id,
        session_id="SES-F04",
        client_id="CLI-F04",
        actor_name="ReviewerOne",
        max_polls=3,
        poll_interval_seconds=0.0,
        market_is_open=True,
    )
    assert rec_res["ok"] is True
    assert rec_res["display_status"] == "Filled"

    pack = build_order_evidence_pack(plan_id, force_verify_chain=True)
    assert pack["found"] is True
    steps = pack["steps"]
    assert steps["proposal"]["present"] is True
    assert steps["proposal"]["model_id"] == "openrouter/openai/gpt-4.1"
    assert steps["proposal"]["model_version"] == "gpt-4.1-2025-04-14"
    assert steps["policy_checks"]["status"] == "PASS"
    assert steps["approval"]["lifecycle"] == "CONSUMED"
    assert steps["submission"]["client_order_id"] == f"{plan_id}-LEG-1"
    assert steps["submission"]["broker_order_id"] == v_sub.broker_order_id
    assert steps["fill"]["display_status"] == "Filled"
    assert float(steps["fill"]["filled_avg_price"]) == 540.12
    assert steps["chain"]["valid"] is True
    assert "Verified" in steps["chain"]["label"]

    # Export JSON and HTML (`F-04` AC #4)
    json_out = export_evidence_pack_json(pack)
    parsed = json.loads(json_out)
    assert parsed["plan_id"] == plan_id

    html_out = export_evidence_pack_html(pack)
    assert "<!DOCTYPE html>" in html_out
    assert plan_id in html_out
    assert "gpt-4.1-2025-04-14" in html_out

    # Outside US market hours, 'pending_new' / 'new' reads 'Queued for market open' (`F-04` AC #5)
    closed_broker = _ReconcilingBroker(final_status="new")
    closed_rec = FillReconciler(broker=closed_broker)
    sub_closed = closed_broker.submit_paper_order(
        symbol="QQQ",
        side="buy",
        quantity=1,
        order_type="market",
        time_in_force="day",
        client_order_id="CLOSED-1",
    )
    queued = closed_rec.reconcile_order(
        plan_id="PROP-CLOSED",
        order_id=sub_closed["order"]["id"],
        market_is_open=False,
        max_polls=2,
        poll_interval_seconds=0.0,
    )
    assert queued["display_status"] == "Queued for market open"


def test_f04_blocked_order_evidence_and_tampered_chain_broken_detection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify F-04 AC #2 (blocked order shows steps up to block) and AC #3 (tampered record shows 'Chain broken')."""
    db_file = tmp_path / "f04_block_tamper.db"
    monkeypatch.setenv("AUDIT_DB_PATH", str(db_file))
    monkeypatch.setenv("ALPACA_PAPER_TRADE", "true")
    reset_session_rate_limits()

    gw = CommitGateway(broker=_ReconcilingBroker())
    plan_id = "PROP-F04-BLOCKED"
    over_plan = {
        "plan_id": plan_id,
        "symbol": "VOO",
        "side": "buy",
        "quantity": 8,  # 8 * $540 = $4,320 > $2,500 Moderate cap
        "latest_price": 540.00,
    }
    plan = ActionPlan.from_proposal_dict(over_plan, session_id="SES-B", client_id="CLI-B")
    tok = sign_action_plan_approval(plan, approver_name="ReviewerB")

    v_blk = gw.execute(
        ActionRequest(
            plan_id=plan_id,
            leg_id="LEG-1",
            action_type="place_order",
            symbol="VOO",
            side="buy",
            quantity=8,
            session_id="SES-B",
            client_id="CLI-B",
            risk_tolerance="moderate",
            approved_plan=over_plan,
            approval_token=tok,
        )
    )
    assert v_blk.allowed is False
    assert v_blk.code == "NOTIONAL_CAP_EXCEEDED"

    blk_pack = build_order_evidence_pack(plan_id, force_verify_chain=True)
    assert blk_pack["overall_outcome"] == "BLOCK"
    assert blk_pack["steps"]["policy_checks"]["status"] == "BLOCK"
    assert "Notional Cap Exceeded" in blk_pack["steps"]["policy_checks"]["reason"]
    assert blk_pack["steps"]["submission"]["status"] == "NOT_SUBMITTED"
    assert blk_pack["steps"]["fill"]["display_status"] == "Blocked pre-trade"

    summaries = list_recent_evidence_plans(session_id="SES-B")
    assert any(s["plan_id"] == plan_id and s["outcome"] == "BLOCK" for s in summaries)

    # Simulate privileged attacker dropping trigger & tampering with SQLite row (`F-04` AC #3)
    conn = sqlite3.connect(str(db_file))
    conn.execute("DROP TRIGGER prevent_audit_update;")
    conn.execute(
        "UPDATE immutable_audit_log SET payload_json = replace(payload_json, 'NOTIONAL_CAP_EXCEEDED', 'PASS') WHERE seq_id = 1;"
    )
    conn.commit()
    conn.close()

    tampered_pack = build_order_evidence_pack(plan_id, force_verify_chain=True)
    assert tampered_pack["steps"]["chain"]["valid"] is False
    assert tampered_pack["steps"]["chain"]["label"] == "Chain broken"
    assert "Chain broken" in tampered_pack["steps"]["chain"]["reason"]
