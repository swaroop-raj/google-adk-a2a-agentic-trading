"""End-to-end UI & state regression tests for all 12 v1.1 user feedback items."""

from __future__ import annotations

from pathlib import Path
import sqlite3

import pytest
from streamlit.testing.v1 import AppTest

from audit.control_plane import get_kill_switch
from audit.store import get_audit_store, reset_audit_ledger_to_fresh_genesis
from ui.runtime import normalize_proposal_payload, probe_three_agent_health


def test_normalize_proposal_preserves_sell_side_and_rotates_closed_ids() -> None:
    """Verify SELL proposals preserve 'sell' side and closed plan IDs are never reused."""
    sell_norm = normalize_proposal_payload(
        {
            "proposal_id": "PROP-OLD-VTI",
            "symbol": "vti",
            "side": "sell",
            "quantity": 5,
            "latest_price": 356.20,
            "rationale": "Liquidate settled VTI position",
        },
        closed_plan_ids={"PROP-OLD-VTI"},
    )
    assert sell_norm is not None
    assert sell_norm["symbol"] == "VTI"
    assert sell_norm["side"] == "sell"
    assert sell_norm["quantity"] == 5
    assert sell_norm["plan_id"] != "PROP-OLD-VTI"


def test_apptest_guided_scenarios_new_session_1click_approval_and_kill_switch_chat_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify live Streamlit UI fixes: auto-new-session per scenario, in-chat confirmations, and halt blocking."""
    db_path = tmp_path / "ui_regression.db"
    monkeypatch.setenv("AUDIT_DB_PATH", str(db_path))
    monkeypatch.setenv("ALPACA_PAPER_TRADE", "true")

    repo_root = Path(__file__).resolve().parent.parent
    at = AppTest.from_file(str(repo_root / "streamlit_app.py"), default_timeout=25)
    at.run()
    assert not at.exception

    # 1. Onboarding gate: manual button is DISABLED until consent checkbox is ticked (v3 Brief AC #3)
    consent_btn_keys = {b.key for b in at.button if b.key}
    assert {
        "persona_btn_david_mercer",
        "persona_btn_rohan_mehta",
        "persona_btn_claire_bennett",
        "manual_init_desk_btn",
    }.issubset(consent_btn_keys)
    assert at.text_input[0].value == ""
    assert at.checkbox[0].value is False
    assert at.button(key="manual_init_desk_btn").disabled is True

    at.text_input[0].set_value("Demo Reviewer")
    at.checkbox[0].check().run()
    assert not at.exception
    assert at.button(key="manual_init_desk_btn").disabled is False
    at.button(key="manual_init_desk_btn").click().run()
    assert not at.exception
    initial_sid = at.session_state["session_id"]

    # Verify Option 7 is removed — strictly 6 Guided Scenarios (`scn_btn_1`..`scn_btn_6`)
    btn_keys = {b.key for b in at.button if b.key}
    assert {f"scn_btn_{i}" for i in range(1, 7)}.issubset(btn_keys)
    assert "scn_btn_7" not in btn_keys

    # 2. Guided Scenario 1 (`1 · Normal path`) -> creates NEW session, narrates in chat, stages ticket
    at.button(key="scn_btn_1").click().run()
    assert not at.exception
    scn1_sid = at.session_state["session_id"]
    assert scn1_sid != initial_sid
    assert len(at.session_state["messages"]) == 3
    assert at.session_state["staged_ticket"] is not None
    assert at.session_state["staged_ticket"]["symbol"] == "VOO"

    # Click `Approve & Submit Order` -> `on_click` processing lock runs, clears ticket, saves receipt, posts confirmation in chat
    at.button(key="tkt_approve_submit_btn").click().run()
    assert not at.exception
    assert at.session_state["staged_ticket"] is None
    assert at.session_state["ticket_submitting"] is False
    assert isinstance(at.session_state["last_ticket_receipt"], dict)
    assert "Execution Confirmation" in at.session_state["messages"][-1]["content"] or "Order Execution Refused" in at.session_state["messages"][-1]["content"]

    # 3. Guided Scenario 2 (`2 · Cap breach`) -> creates NEW session, CLEARS stale Scn 1 ticket, narrates in chat
    at.button(key="scn_btn_2").click().run()
    assert not at.exception
    scn2_sid = at.session_state["session_id"]
    assert scn2_sid != scn1_sid
    assert at.session_state["staged_ticket"] is None
    assert at.session_state["last_ticket_receipt"] is None
    assert len(at.session_state["messages"]) == 3
    assert at.session_state["messages"][-1]["verdict"]["outcome"] == "BLOCK"

    # 4. Guided Scenario 6 (`6 · Kill-switch drill`) -> halts at FIRM level (cascading to Account & Agent)
    #    and isolates halt strictly to THIS visitor's `client_id`!
    at.button(key="scn_btn_6").click().run()
    assert not at.exception
    ks = get_kill_switch()
    visitor_cid = at.session_state["client_id"]
    banner_a = ks.active_halt_banner(client_id=visitor_cid)
    assert banner_a["halted"] is True
    assert banner_a["scopes"] == ["Firm"]

    scope_states_a = ks.get_scope_states(client_id=visitor_cid)
    assert scope_states_a["Firm"]["halted"] is True
    assert scope_states_a["Account"]["cascaded_from_firm"] is True
    assert scope_states_a["Agent"]["cascaded_from_firm"] is True

    # Multi-visitor isolation: a second visitor (`CLI-SECOND-VISITOR`) is NOT halted!
    banner_b = ks.active_halt_banner(client_id="CLI-SECOND-VISITOR")
    assert banner_b["halted"] is False

    # Attempt a trade in chat while Kill Switch is ENABLED -> immediately blocked in chat!
    at.chat_input(key="order_desk_chat_input").set_value("Buy 2 VOO at market").run()
    assert not at.exception
    assert at.session_state["staged_ticket"] is None
    last_msg = at.session_state["messages"][-1]
    assert "Kill Switch Enabled" in last_msg["content"]
    assert last_msg["verdict"]["badge"] == "BLOCK · Kill Switch Enabled"

    # Clicking Guided Scenario 1 (`1 · Normal path`) while Firm Kill Switch is ENABLED keeps button enabled,
    # NEVER silently disarms the Firm halt, stages ZERO tickets, and posts `BLOCK · Kill Switch Enabled`!
    assert at.button(key="scn_btn_1").disabled is False
    at.button(key="scn_btn_1").click().run()
    assert not at.exception
    assert ks.active_halt_banner(client_id=visitor_cid)["halted"] is True
    assert at.session_state["staged_ticket"] is None
    assert at.session_state["messages"][-1]["verdict"]["badge"] == "BLOCK · Kill Switch Enabled"

    # Verify Four-Eyes Handoff: Advisor self-resume is rejected, independent Compliance Officer resumes Firm cleanly
    denied = ks.resume_scope(
        scope="Firm",
        actor_name="Demo Reviewer",
        actor_role="Advisor",
        client_id=visitor_cid,
    )
    assert denied["ok"] is False
    assert denied["code"] == "ROLE_REQUIRED"

    resumed = ks.resume_scope(
        scope="Firm",
        actor_name="Elena Rostova",
        actor_role="Compliance",
        reason="Simulated independent compliance officer handoff",
        client_id=visitor_cid,
    )
    assert resumed["ok"] is True
    assert ks.active_halt_banner(client_id=visitor_cid)["halted"] is False

    # 5. `+ New Session` button resets chat & mints fresh session ID
    prev_sid = at.session_state["session_id"]
    at.button(key="desk_new_session_btn").click().run()
    assert not at.exception
    assert at.session_state["session_id"] != prev_sid
    assert len(at.session_state["messages"]) == 1


def test_reset_audit_ledger_to_fresh_genesis_keeps_immutability_triggers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify Genesis reset wipes old records while keeping SQLite UPDATE/DELETE triggers active."""
    db_path = tmp_path / "genesis_reset.db"
    monkeypatch.setenv("AUDIT_DB_PATH", str(db_path))

    get_kill_switch().trigger_halt(scope="Account", actor_name="Tester", reason="Pre-reset halt")
    assert len(get_audit_store().query_records()) >= 1
    assert get_kill_switch().active_halt_banner()["halted"] is True

    info = reset_audit_ledger_to_fresh_genesis()
    assert info["ok"] is True
    fresh_store = get_audit_store()
    assert len(fresh_store.query_records()) == 0
    assert get_kill_switch().active_halt_banner()["halted"] is False

    # Triggers remain enforced on the fresh Genesis DB
    conn = sqlite3.connect(str(fresh_store.db_path))
    triggers = {
        r[0]
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'").fetchall()
    }
    conn.close()
    assert "prevent_audit_update" in triggers
    assert "prevent_audit_delete" in triggers
    assert "prevent_cp_update" in triggers
    assert "prevent_cp_delete" in triggers


def test_one_click_persona_cards_and_three_agent_port_health_probe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify 3-agent standalone port probe (:8501, :8001, :8002) and 1-click Advisory/Compliance consent cards."""
    db_path = tmp_path / "personas_test.db"
    monkeypatch.setenv("AUDIT_DB_PATH", str(db_path))
    monkeypatch.setenv("ALPACA_PAPER_TRADE", "true")

    agents = probe_three_agent_health()
    assert [a["agent_id"] for a in agents] == [
        "wealth_orchestrator",
        "allocation_silo_agent",
        "trade_silo_agent",
    ]
    assert [a["port"] for a in agents] == [8501, 8001, 8002]
    assert agents[0]["online"] is True

    # Verify Streamlit Community Cloud `inprocess` mode health labels & identical zero-key boundaries
    cloud_agents = probe_three_agent_health(mode_override="inprocess")
    assert [a["port_badge"] for a in cloud_agents] == ["in-process", "in-process", "in-process"]
    assert all(a["online"] is True for a in cloud_agents)

    from ui.theme import AUTHOR_NEWSLETTER_URL, build_author_signature_html, get_author_headshot_data_uri
    from wealth_orchestrator.agent import build_orchestrator_agent

    inproc_orch = build_orchestrator_agent("inprocess")
    assert [s.name for s in inproc_orch.sub_agents] == ["allocation_silo_agent", "trade_silo_agent"]

    sig_html = build_author_signature_html()
    assert "Swaroop Raj Gunisity" in sig_html
    assert "Technical Program Leader | Transformation Leader" in sig_html
    assert AUTHOR_NEWSLETTER_URL in sig_html
    assert get_author_headshot_data_uri().startswith("data:image/")

    repo_root = Path(__file__).resolve().parent.parent

    # 1-Click Advisory Persona Card 2 (`Rohan Mehta` · Aggressive $5,000 Cap) — zero manual typing required
    at_adv = AppTest.from_file(str(repo_root / "streamlit_app.py"), default_timeout=25)
    at_adv.run()
    assert not at_adv.exception
    at_adv.button(key="persona_btn_rohan_mehta").click().run()
    assert not at_adv.exception
    assert at_adv.session_state["consent_accepted"] is True
    assert at_adv.session_state["human_name"] == "Rohan Mehta"
    assert at_adv.session_state["actor_role"] == "Advisor"
    assert at_adv.session_state["risk_tolerance"] == "aggressive"

    consent_rows = get_audit_store().query_records(event_type="SESSION_CONSENT", limit=5)
    assert any(r["human_name"] == "Rohan Mehta" for r in consent_rows)

    # 1-Click Compliance Persona Card 3 (`Claire Bennett` · Compliance Four-Eyes)
    at_comp = AppTest.from_file(str(repo_root / "streamlit_app.py"), default_timeout=25)
    at_comp.run()
    assert not at_comp.exception
    at_comp.button(key="persona_btn_claire_bennett").click().run()
    assert not at_comp.exception
    assert at_comp.session_state["consent_accepted"] is True
    assert at_comp.session_state["human_name"] == "Claire Bennett"
    assert at_comp.session_state["actor_role"] == "Compliance"
