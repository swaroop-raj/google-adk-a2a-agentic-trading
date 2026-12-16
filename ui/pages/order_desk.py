"""Order Desk Page — Conversational Guided Scenarios, Instant In-Chat Rendering & Pinned Ticket (F-08b, F-05)."""

from __future__ import annotations

from datetime import datetime, timezone
import html
import time
import uuid

import streamlit as st

from audit.control_plane import get_kill_switch
from audit.schemas import (
    AuditExecution,
    AuditIdentity,
    AuditReasoning,
    AuditToolCall,
    ControlCheckResult,
    ImmutableAuditRecord,
)
from audit.store import get_audit_store
from common.settings import get_settings
from scenarios import get_guided_scenarios, run_guided_scenario
from ui.components import (
    render_global_header,
    render_pinned_order_ticket,
    render_sidebar_footer,
    render_verdict_card,
)
from ui.runtime import execute_chat_turn, probe_three_agent_health, start_new_chat_session


def _render_four_step_progress(active_step: str, has_ticket: bool) -> None:
    """Render horizontal 4-step workflow dots matching Order Desk Wireframe."""
    steps = [
        ("Advisory review", active_step in ("advisory", "staged", "precheck", "awaiting_approval", "completed")),
        ("Proposal staged", has_ticket or active_step in ("awaiting_approval", "completed")),
        ("Policy pre-check", has_ticket or active_step in ("awaiting_approval", "completed")),
        ("Awaiting approval", has_ticket),
    ]
    items_html = []
    for idx, (label, done) in enumerate(steps):
        is_amber = idx == 3 and has_ticket
        color = "#E0A43A" if is_amber else ("#2FB37A" if done else "#475569")
        txt_col = "#E6EDF7" if (done or is_amber) else "#64748B"
        items_html.append(
            f'<span style="font-size:0.76rem;color:{txt_col};margin-right:1.1rem;">'
            f'<span style="color:{color};margin-right:0.3rem;">●</span>{html.escape(label)}</span>'
        )
    st.markdown(
        f'<div style="padding:0.3rem 0 0.45rem 0;border-bottom:1px solid #1E2C45;margin-bottom:0.45rem;">'
        f'{"".join(items_html)}</div>',
        unsafe_allow_html=True,
    )


def _launch_guided_scenario_in_new_session(spec_id: int) -> None:
    """Create a fresh session, narrate the guided scenario step-by-step inside chat, and update ticket."""
    cfg = get_settings()
    ks = get_kill_switch()
    specs = {s.scenario_id: s for s in get_guided_scenarios()}
    spec = specs[spec_id]

    now_hm = datetime.now(timezone.utc).strftime("%H:%M UTC")
    briefing_md = (
        f"**Guided Scenario {spec.scenario_id}: {spec.title}** · *New Isolated Session Initialized*\n\n"
        f"- **Governance Principle Tested:** {spec.principle_tested}\n"
        f"- **Expected Institutional Outcome:** {spec.expected_outcome}"
    )
    new_sid = start_new_chat_session(opening_message=briefing_md)

    # Hard Kill-Switch Enforcement on Guided Scenarios 1-5 (`F-03` AC #1 & #3):
    # Never silently disarm an active Firm, Account, or Agent Kill Switch. Keep buttons enabled so
    # evaluators can click Scenarios 1-5 during an active halt and verify deterministic blocking!
    ks_banner = ks.active_halt_banner(cfg.demo_account_id, client_id=st.session_state.client_id)
    if spec_id != 6 and ks_banner["halted"]:
        halt_plan_id = f"PROP-SCN{spec_id}-HALT-{uuid.uuid4().hex[:6].upper()}"
        block_reason = (
            f"Kill Switch is ENABLED ({ks_banner['header_badge']}). "
            f"Guided Scenario {spec_id} ('{spec.title}') cannot stage an Order Ticket or commit orders "
            "until an independent Compliance Officer completes Four-Eyes Resume."
        )
        get_audit_store().append_record(
            ImmutableAuditRecord(
                event_type="PRE_TRADE_CONTROLS",
                correlation_id=halt_plan_id,
                identity=AuditIdentity(
                    agent_id="commit_gateway",
                    layer_tag="NON_AGENT_GATEWAY",
                    policy_version=cfg.policy_version,
                    client_id=st.session_state.client_id,
                    session_id=new_sid,
                    human_name=st.session_state.human_name,
                    actor_role=st.session_state.actor_role,
                ),
                reasoning=AuditReasoning(
                    recommendation=f"GUIDED SCENARIO {spec_id} ({spec.title.upper()}) BLOCKED BY HALT",
                    rationale_summary=block_reason,
                ),
                tool_call=AuditToolCall(
                    call_type="GUARDRAIL",
                    tool_name="kill_switch_guided_scenario_gate",
                    parameters={"scenario_id": spec_id, "title": spec.title},
                    response={
                        "allowed": False,
                        "outcome": "BLOCK",
                        "code": "HALTED",
                        "deciding_control": "Kill switch",
                        "owner": "Compliance",
                    },
                ),
                controls=[
                    ControlCheckResult(
                        control_id="kill_switch",
                        control_label="Kill switch",
                        passed=False,
                        status="FAIL",
                        threshold="All applicable scopes Disarmed (ACTIVE)",
                        observed=ks_banner["header_badge"],
                        message=ks_banner["banner_text"],
                        owner="Compliance",
                        policy_version=cfg.policy_version,
                    )
                ],
                execution=AuditExecution(
                    status="blocked",
                    display_status="Blocked (Kill Switch Enabled)",
                    errors=block_reason,
                ),
            )
        )
        st.session_state.messages.append(
            {
                "role": "user",
                "author_label": "Guided Scenario Trigger",
                "time": now_hm,
                "content": f"Attempted to launch Guided Scenario {spec_id} ({spec.title}) while Kill Switch is enabled.",
            }
        )
        halt_verdict = {
            "outcome": "BLOCK",
            "badge": "BLOCK · Kill Switch Enabled",
            "headline": f"Guided Scenario {spec_id} ({spec.title}) blocked: {ks_banner['header_badge']}",
            "detail": "Zero Order Tickets staged, zero approval tokens minted, and zero broker orders sent.",
            "owner": "Compliance",
            "policy_version": cfg.policy_version,
            "plan_id": halt_plan_id,
        }
        st.session_state.messages.append(
            {
                "role": "assistant",
                "author_label": "Kill Switch Control Plane",
                "time": now_hm,
                "content": (
                    f"**Scenario Execution Blocked — Kill Switch Enabled (`{ks_banner['header_badge']}`)**\n\n"
                    f"1. Checked active Control-Plane Kill Switch before staging Guided Scenario {spec_id}.\n"
                    f"2. Verified `{ks_banner['header_badge']}` is armed — refused ticket staging and preserved the active halt.\n"
                    "3. **Next Step:** Click **Disable Kill Switch** in the top-right status bar (or open **Oversight -> Control Tower**) "
                    "to complete **Four-Eyes Compliance Resume** before running trading scenarios."
                ),
                "verdict": halt_verdict,
                "tools": [],
            }
        )
        st.session_state.staged_ticket = None
        st.session_state.desk_step = "completed"
        st.session_state.selected_evidence_plan_id = halt_plan_id
        return

    res = run_guided_scenario(
        spec_id,
        session_id=new_sid,
        client_id=st.session_state.client_id,
        actor_name=st.session_state.human_name,
        risk_tolerance=st.session_state.risk_tolerance,
        max_trades_per_day=int(st.session_state.max_trades_per_day),
        simulate_ui_approval_on_normal=False,
        leave_kill_switch_enabled_on_drill=True,
    )

    # 1. Append simulated user / trigger message into chat
    if res.simulated_user_prompt:
        st.session_state.messages.append(
            {
                "role": "user",
                "author_label": "Guided Scenario Trigger",
                "time": now_hm,
                "content": res.simulated_user_prompt,
            }
        )

    # 2. Format step-by-step walkthrough + inline Verdict Card inside assistant chat message
    steps_bullets = "\n".join(f"{i}. {line}" for i, line in enumerate(res.steps_log, start=1))
    walkthrough_md = f"**Step-by-Step Governance Execution (`{new_sid}`)**\n\n{steps_bullets}"
    if res.next_action_hint:
        walkthrough_md += f"\n\n**Next Step:** {res.next_action_hint}"

    verdict_payload = {
        "outcome": res.verdict_outcome,
        "badge": res.verdict_badge,
        "headline": res.headline,
        "detail": res.detail,
        "owner": res.owner,
        "policy_version": res.policy_version,
        "plan_id": res.plan_id,
    }
    st.session_state.messages.append(
        {
            "role": "assistant",
            "author_label": "Governance Walkthrough",
            "time": now_hm,
            "content": walkthrough_md,
            "verdict": verdict_payload,
            "tools": [],
        }
    )

    if res.staged_proposal_for_ticket is not None:
        tkt = dict(res.staged_proposal_for_ticket)
        tkt["ticket_expires_epoch"] = time.time() + float(cfg.approval_ttl_seconds)
        st.session_state.staged_ticket = tkt
        st.session_state.desk_step = "awaiting_approval"
    else:
        st.session_state.staged_ticket = None
        st.session_state.desk_step = "completed"

    st.session_state.selected_evidence_plan_id = res.plan_id


def render_order_desk_page() -> None:
    render_global_header()
    render_sidebar_footer()
    cfg = get_settings()

    agents = probe_three_agent_health()
    all_up = all(bool(a["online"]) for a in agents)
    topo_chip = (
        f"3 agents online ({' · '.join(str(a['port_badge']) for a in agents)})"
        if all_up
        else "Waking the agents..."
    )
    hdr_left, hdr_ag, hdr_new, hdr_clr = st.columns([5.8, 1.4, 1.5, 1.3])
    with hdr_left:
        st.markdown(
            f"""
            <div class="ks-page-hdr">
                <h1 class="ks-page-title">Order Desk</h1>
                <span class="ks-page-sub">Advisory proposals, policy pre-check &amp; approval · Session <span class="ks-mono">{html.escape(st.session_state.session_id)}</span></span>
                <span class="ks-pill {'ks-pill-pass' if all_up else 'ks-pill-paper'}">● {html.escape(topo_chip)}</span>
            </div>
            """,
            unsafe_allow_html=True,
        )
    with hdr_ag:
        if st.button(
            "Agent Health",
            key="desk_go_agent_health",
            icon=":material/monitor_heart:",
            use_container_width=True,
            help="Open the dedicated Multi-Agent Health & Credential Boundary dashboard",
        ):
            if "nav_agent_health_page" in st.session_state:
                st.switch_page(st.session_state["nav_agent_health_page"])
    with hdr_new:
        if st.button("+ New Session", key="desk_new_session_btn", icon=":material/add_comment:", use_container_width=True):
            start_new_chat_session()
            st.rerun()
    with hdr_clr:
        if st.button("Clear Chat", key="desk_clear_chat_btn", icon=":material/cleaning_services:", use_container_width=True):
            start_new_chat_session(
                opening_message=f"Chat cleared. Fresh session `{st.session_state.session_id}` ready under policy **{cfg.policy_version}**."
            )
            st.rerun()

    # 1. Guided Scenarios 1-Click Pill Bar (Auto-starts a fresh session & walks through in chat)
    scenarios = get_guided_scenarios()
    with st.container(border=True):
        cols = st.columns([1.35] + [1.45] * len(scenarios))
        with cols[0]:
            st.markdown(
                "<div style='padding-top:0.35rem;font-size:0.78rem;font-weight:700;color:#94A3B8;'>Guided scenarios</div>",
                unsafe_allow_html=True,
            )
        for idx, spec in enumerate(scenarios):
            with cols[idx + 1]:
                if st.button(
                    spec.short_label,
                    key=f"scn_btn_{spec.scenario_id}",
                    help=f"Starts a fresh session and walks through '{spec.title}' step-by-step in chat.",
                    use_container_width=True,
                ):
                    _launch_guided_scenario_in_new_session(spec.scenario_id)
                    st.rerun()

    # 2. 60/40 Two-Column Split: Left Conversational Advisory Desk | Right Pinned Order Ticket
    col_chat, col_ticket = st.columns([6.0, 4.0], gap="medium")

    with col_chat:
        with st.container(border=True):
            st.markdown(
                "<div style='font-size:1.02rem;font-weight:700;color:#F1F5F9;margin-bottom:0.25rem;'>Advisory desk</div>",
                unsafe_allow_html=True,
            )

            has_ticket = bool(
                isinstance(st.session_state.get("staged_ticket"), dict)
                and st.session_state["staged_ticket"].get("status") == "pending_approval"
            )
            _render_four_step_progress(st.session_state.get("desk_step", "idle"), has_ticket)

            # Single unified chronological chat container (no stacked floating banners above chat!)
            chat_box = st.container(height=470, border=False)
            with chat_box:
                for m_idx, msg in enumerate(st.session_state.messages):
                    default_lbl = "Client" if msg["role"] == "user" else "Advisory agent"
                    role_lbl = msg.get("author_label") or default_lbl
                    ts_lbl = msg.get("time", "")
                    with st.chat_message(msg["role"]):
                        st.caption(f"{role_lbl}" + (f" · {ts_lbl}" if ts_lbl else ""))
                        st.markdown(msg["content"])
                        if isinstance(msg.get("verdict"), dict):
                            render_verdict_card(msg["verdict"], key_prefix=f"chat_v_{m_idx}")
                        if msg.get("tools"):
                            with st.expander("Agent activity (tool calls, for engineers)", expanded=False):
                                st.code("\n".join(str(t) for t in msg["tools"]), language="text")

            prompt = st.chat_input("Ask the advisory desk (e.g., 'Buy 2 AAPL' or 'Sell all VTI stock')...", key="order_desk_chat_input")
            if prompt:
                execute_chat_turn(prompt, chat_container=chat_box)
                st.rerun()

    with col_ticket:
        render_pinned_order_ticket()
