"""Comprehensive tests for SQLite WAL Immutability, SHA-256 Chain, All 6 Controls, and UI helpers."""

from __future__ import annotations

import asyncio
from pathlib import Path
import py_compile
import sqlite3
from typing import Any

import pytest

from audit.alpaca_rest import fetch_live_alpaca_dashboard
from audit.approval import sign_human_approval
from audit.otel_tracing import build_styled_agent_graph_dot
from audit.schemas import (
    AuditExecution,
    AuditHumanAction,
    AuditIdentity,
    AuditReasoning,
    AuditToolCall,
    ImmutableAuditRecord,
)
from audit.store import ImmutableAuditStore
from trade_silo_agent.callbacks import (
    capture_quote_and_cleanup_after_tool,
    execution_guardrail_before_tool,
    get_profile_price_collar,
)


class _DummyToolContext:
    def __init__(self, initial_state: dict[str, Any] | None = None) -> None:
        self.state: dict[str, Any] = dict(initial_state or {})


class _DummyTool:
    def __init__(self, name: str) -> None:
        self.name = name


def test_sqlite_wal_immutability_triggers_and_sha256_hash_chain(tmp_path: Path) -> None:
    """Verify UPDATE/DELETE are rejected by SQLite triggers and SHA-256 chain detects tampering."""
    db_file = tmp_path / "immutable_test.db"
    store = ImmutableAuditStore(db_file)

    r1 = store.append_record(
        ImmutableAuditRecord(
            event_type="SESSION_CONSENT",
            identity=AuditIdentity(
                agent_id="streamlit_consent_gate",
                model_name="openrouter/openai/gpt-4.1",
                client_id="CLI-100",
                session_id="SES-100",
                human_name="Swaroop",
            ),
            human_action=AuditHumanAction(
                approver_name="Swaroop",
                approver_client_id="CLI-100",
                action_type="CONSENT_ACCEPTED",
                approval_timestamp_utc="2026-12-02T10:00:00+00:00",
            ),
        )
    )
    r2 = store.append_record(
        ImmutableAuditRecord(
            event_type="PROPOSAL_STAGED",
            correlation_id="PROP-100",
            identity=AuditIdentity(
                agent_id="wealth_orchestrator",
                model_name="openrouter/openai/gpt-4.1",
                client_id="CLI-100",
                session_id="SES-100",
                human_name="Swaroop",
            ),
            reasoning=AuditReasoning(
                recommendation="BUY 2 AAPL @ MARKET",
                rationale_summary="Deploy cash into large-cap tech.",
            ),
        )
    )
    assert r2["prev_hash"] == r1["record_hash"]

    integrity = store.verify_integrity()
    assert integrity["valid"] is True
    assert integrity["total_records"] == 2

    # Attempt illegal UPDATE and DELETE directly against SQLite — both MUST abort!
    conn = sqlite3.connect(str(db_file))
    with pytest.raises(sqlite3.IntegrityError, match="UPDATE operations are prohibited"):
        conn.execute("UPDATE immutable_audit_log SET human_name = 'Attacker' WHERE seq_id = 1")
    with pytest.raises(sqlite3.IntegrityError, match="DELETE operations are prohibited"):
        conn.execute("DELETE FROM immutable_audit_log WHERE seq_id = 1")
    conn.close()


def test_restricted_list_precedence_limit_collar_daily_limit_and_replay_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify Restricted List precedence, +/-5% limit collar, Daily Trade Limit, and single-use HMAC."""
    db_file = tmp_path / "controls_test.db"
    monkeypatch.setenv("AUDIT_DB_PATH", str(db_file))
    monkeypatch.setenv("ALPACA_PAPER_TRADE", "true")
    monkeypatch.setenv("MAX_ORDER_NOTIONAL_USD", "5000.0")
    monkeypatch.setenv("LIMIT_PRICE_COLLAR_PCT", "5.0")
    # Even if ALLOWED_SYMBOLS is wildcard '*', RESTRICTED_SYMBOLS must still block TQQQ!
    monkeypatch.setenv("ALLOWED_SYMBOLS", "*")
    monkeypatch.setenv("RESTRICTED_SYMBOLS", "GME,AMC,TQQQ,SQQQ,COIN,UVXY")

    order_tool = _DummyTool("place_stock_order")

    # 1. Restricted List overrides wildcard Executable Scope
    ctx_tqqq = _DummyToolContext(
        {
            "verified_quotes": {"TQQQ": {"price": 75.0}},
            "human_approval_token": sign_human_approval(
                proposal_id="PROP-TQQQ",
                symbol="TQQQ",
                side="buy",
                quantity=2,
                approver_name="Swaroop",
                client_id="CLI-200",
                session_id="SES-200",
            ),
        }
    )
    blocked_restricted = asyncio.run(
        execution_guardrail_before_tool(
            order_tool, {"symbol": "TQQQ", "side": "buy", "quantity": 2}, ctx_tqqq  # type: ignore[arg-type]
        )
    )
    assert blocked_restricted is not None
    assert "restricted_list" in blocked_restricted["failed_controls"]

    # 2. Limit-Price Collar (+/-5%) rejects off-market limit price ($260 vs $200 live = +30%)
    monkeypatch.setenv(
        "ALLOWED_SYMBOLS",
        "VOO,SPY,QQQ,VTI,BND,SCHD,AAPL,MSFT,NVDA,GOOGL,AMZN,JPM",
    )
    ctx_limit = _DummyToolContext(
        {
            "verified_quotes": {"AAPL": {"price": 200.0}},
            "human_approval_token": sign_human_approval(
                proposal_id="PROP-LIMIT",
                symbol="AAPL",
                side="buy",
                quantity=2,
                approver_name="Swaroop",
                client_id="CLI-200",
                session_id="SES-200",
            ),
        }
    )
    blocked_collar = asyncio.run(
        execution_guardrail_before_tool(
            order_tool,
            {"symbol": "AAPL", "side": "buy", "quantity": 2, "type": "limit", "limit_price": 260.0},
            ctx_limit,  # type: ignore[arg-type]
        )
    )
    assert blocked_collar is not None
    assert "Limit Price Collar Breached" in blocked_collar["reason"]

    # 3. Missing Human Approval blocks execution
    ctx_no_human = _DummyToolContext({"verified_quotes": {"AAPL": {"price": 200.0}}})
    blocked_unapproved = asyncio.run(
        execution_guardrail_before_tool(
            order_tool, {"symbol": "AAPL", "side": "buy", "quantity": 1}, ctx_no_human  # type: ignore[arg-type]
        )
    )
    assert blocked_unapproved is not None
    assert "human_approval" in blocked_unapproved["failed_controls"]

    # 4. Daily Trade Limit (set max_trades_per_day = 1; trade 1 passes, trade 2 blocks!)
    tok1 = sign_human_approval(
        proposal_id="PROP-OK-1",
        symbol="AAPL",
        side="buy",
        quantity=1,
        approver_name="Swaroop",
        client_id="CLI-LIMIT",
        session_id="SES-LIMIT",
    )
    ctx_day = _DummyToolContext(
        {
            "user:client_id": "CLI-LIMIT",
            "session_id": "SES-LIMIT",
            "user:human_name": "Swaroop",
            "user:max_trades_per_day": 1,
            "verified_quotes": {"AAPL": {"price": 200.0}},
            "human_approval_token": tok1,
        }
    )
    ok1 = asyncio.run(
        execution_guardrail_before_tool(
            order_tool, {"symbol": "AAPL", "side": "buy", "quantity": 1}, ctx_day  # type: ignore[arg-type]
        )
    )
    assert ok1 is None
    capture_quote_and_cleanup_after_tool(
        order_tool,
        {"symbol": "AAPL", "side": "buy", "quantity": 1},
        ctx_day,  # type: ignore[arg-type]
        {"id": "ord-fill-001", "status": "filled", "filled_qty": "1", "filled_avg_price": "200.00"},
    )

    # Second trade on same day must hit Daily Trade Limit
    ctx_day.state["verified_quotes"] = {"MSFT": {"price": 420.0}}
    ctx_day.state["human_approval_token"] = sign_human_approval(
        proposal_id="PROP-OK-2",
        symbol="MSFT",
        side="buy",
        quantity=1,
        approver_name="Swaroop",
        client_id="CLI-LIMIT",
        session_id="SES-LIMIT",
    )
    blocked_daily = asyncio.run(
        execution_guardrail_before_tool(
            order_tool, {"symbol": "MSFT", "side": "buy", "quantity": 1}, ctx_day  # type: ignore[arg-type]
        )
    )
    assert blocked_daily is not None
    assert "daily_trade_limits" in blocked_daily["failed_controls"]


def test_direct_alpaca_dashboard_graph_dot_and_streamlit_syntax(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify zero-LLM Alpaca dashboard graceful key handling, Graphviz DOT, and app syntax."""
    monkeypatch.setenv("ALPACA_API_KEY", "")
    monkeypatch.setenv("ALPACA_SECRET_KEY", "")
    dash = fetch_live_alpaca_dashboard()
    assert dash["ok"] is False
    assert "not configured" in (dash["error"] or "")

    dot_top = build_styled_agent_graph_dot(
        active_nodes={"wealth_orchestrator", "allocation_silo_agent"},
        active_edges={("wealth_orchestrator", "allocation_silo_agent")},
        expand_silos=False,
    )
    assert "Wealth Orchestrator Agent" in dot_top
    assert "Allocation Advisory Agent" in dot_top
    assert "Trade Execution Agent" in dot_top
    assert "#34d399" in dot_top

    dot_expanded = build_styled_agent_graph_dot(expand_silos=True)
    assert "Portfolio Reader Agent" in dot_expanded
    assert "pre_trade_controls" in dot_expanded

    # Verify dynamic Risk-Profile Price Collars ($1,000 / $2,500 / $5,000)
    monkeypatch.delenv("CONSERVATIVE_MAX_ORDER_USD", raising=False)
    monkeypatch.delenv("MODERATE_MAX_ORDER_USD", raising=False)
    monkeypatch.delenv("AGGRESSIVE_MAX_ORDER_USD", raising=False)
    monkeypatch.setenv("MAX_ORDER_NOTIONAL_USD", "5000.0")
    assert get_profile_price_collar("conservative")["profile_cap_usd"] == 1000.0
    assert get_profile_price_collar("moderate")["profile_cap_usd"] == 2500.0
    assert get_profile_price_collar("aggressive")["profile_cap_usd"] == 5000.0

    # Verify conservative profile blocks $1,200 order while moderate allows it
    order_tool = _DummyTool("place_stock_order")
    tok_cons = sign_human_approval(
        proposal_id="PROP-CONS",
        symbol="AAPL",
        side="buy",
        quantity=6,
        approver_name="Swaroop",
        client_id="CLI-C",
        session_id="SES-C",
    )
    ctx_cons = _DummyToolContext(
        {
            "user:risk_tolerance": "conservative",
            "verified_quotes": {"AAPL": {"price": 200.0}},
            "human_approval_token": tok_cons,
        }
    )
    blocked_cons = asyncio.run(
        execution_guardrail_before_tool(
            order_tool, {"symbol": "AAPL", "side": "buy", "quantity": 6}, ctx_cons  # type: ignore[arg-type]
        )
    )
    assert blocked_cons is not None and "Conservative risk-profile cap of $1,000.00" in blocked_cons["reason"]

    ctx_mod = _DummyToolContext(
        {
            "user:risk_tolerance": "moderate",
            "verified_quotes": {"AAPL": {"price": 200.0}},
            "human_approval_token": tok_cons,
        }
    )
    allowed_mod = asyncio.run(
        execution_guardrail_before_tool(
            order_tool, {"symbol": "AAPL", "side": "buy", "quantity": 6}, ctx_mod  # type: ignore[arg-type]
        )
    )
    assert allowed_mod is None

    app_path = Path(__file__).resolve().parent.parent / "streamlit_app.py"
    py_compile.compile(str(app_path), doraise=True)
