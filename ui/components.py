"""Shared Institutional UI Components: Global Header, Halt Dialog, Order Ticket, Verdict & Evidence (F-08b)."""

from __future__ import annotations

from datetime import datetime, timezone
import html
import os
import time
from typing import Any

import pandas as pd
import streamlit as st

from audit.control_plane import get_kill_switch
from audit.evidence_pack import (
    build_order_evidence_pack,
    export_evidence_pack_html,
    export_evidence_pack_json,
    verify_ledger_integrity_cached,
)
from audit.schemas import (
    AuditHumanAction,
    AuditIdentity,
    AuditReasoning,
    AuditToolCall,
    ImmutableAuditRecord,
)
from audit.store import get_audit_store
from common.model_registry import get_agent_model_metadata
from common.settings import get_settings
from execution_gateway.gateway import get_commit_gateway
from execution_gateway.schemas import ActionPlan

from .runtime import (
    approve_and_commit_ticket_plan,
    clear_adk_proposed_order_async,
    execute_chat_turn,
    get_cached_market_clock,
    get_runtime,
    is_a2a_healthy,
    probe_three_agent_health,
    start_new_chat_session,
)
from .theme import render_brand_and_signature_bar


# ---------------------------------------------------------------------------
# 1. Dialogs: Emergency Halt, Evidence Pack Modal, Ticket Confirmation & Profile
# ---------------------------------------------------------------------------
@st.dialog("Emergency Trading Halt (Kill Switch)")
def open_halt_dialog(default_scope: str = "Account") -> None:
    """Short confirmation modal opened from the persistent global HALT button (`F-03`)."""
    cfg = get_settings()
    st.markdown(
        "Triggering a halt acts directly on the **Deterministic Commit Gateway**: it blocks all new "
        "orders in scope, cancels open paper orders, and permanently revokes unused approvals. "
        "**Stopping trading never requires special role permission.**"
    )
    scopes = ["Account", "Agent", "Firm"]
    idx = scopes.index(default_scope) if default_scope in scopes else 0
    chosen_scope = st.selectbox(
        "Halt Scope",
        options=scopes,
        index=idx,
        format_func=lambda s: (
            f"Account ({cfg.demo_account_id})"
            if s == "Account"
            else ("Agent (Execution service :8002)" if s == "Agent" else "Firm (All agent orders)")
        ),
    )
    reason = st.text_input(
        "Reason for Halt",
        value="Operator manual risk intervention",
    )
    c1, c2 = st.columns(2)
    with c1:
        if st.button("Enable Kill Switch (Halt Now)", key="dlg_confirm_halt_btn", type="primary", use_container_width=True):
            res = get_kill_switch().trigger_halt(
                scope=chosen_scope,
                actor_name=st.session_state.human_name or "Operator",
                actor_role=st.session_state.actor_role,
                reason=reason,
                session_id=st.session_state.session_id,
                client_id=st.session_state.client_id,
            )
            st.session_state.alpaca_dashboard_cache = None
            st.session_state.last_kill_switch_event_summary = res["summary"]
            st.rerun()
    with c2:
        if st.button("Cancel", use_container_width=True):
            st.rerun()


@st.dialog("Four-Eyes Compliance Resume (Separation of Duties)")
def open_resume_dialog(scope: str, halted_by: str) -> None:
    """Resume modal enforcing Compliance role + second person, with 1-click Demo Role Handoff (`F-03` AC #3)."""
    cfg = get_settings()
    ks = get_kill_switch()
    curr_name = (st.session_state.human_name or "Operator").strip()
    curr_role = (st.session_state.actor_role or "Advisor").strip()
    clean_halted_by = (halted_by or "Operator").strip()
    is_eligible_direct = (
        curr_role.lower() == "compliance" and curr_name.lower() != clean_halted_by.lower()
    )

    st.markdown(
        f"**Halted Scope:** `{scope}` · **Initiated By:** **{clean_halted_by}**\n\n"
        "**Separation of Duties (Four-Eyes Principle):** A Kill Switch can be triggered by anyone immediately, "
        "but disabling it strictly requires **a different person** holding **Compliance** authority. "
        "Previously revoked approvals are never restored."
    )

    if is_eligible_direct:
        st.success(
            f"Active identity **{curr_name}** (`{curr_role}`) is an independent Compliance Officer eligible to resume `{scope}`."
        )
        reason = st.text_input(
            "Compliance Sign-Off Note",
            value="Incident reviewed; risk controls verified intact.",
            key=f"dlg_direct_resume_note_{scope}",
        )
        if st.button(
            "Verify Four-Eyes & Disable Kill Switch",
            key=f"dlg_direct_resume_btn_{scope}",
            type="primary",
            use_container_width=True,
        ):
            res = ks.resume_scope(
                scope=scope,
                actor_name=curr_name,
                actor_role=curr_role,
                reason=reason,
                session_id=st.session_state.session_id,
                client_id=st.session_state.client_id,
            )
            if not res.get("ok"):
                st.error(res["reason"])
            else:
                if not ks.active_halt_banner(cfg.demo_account_id, client_id=st.session_state.client_id)["halted"]:
                    get_commit_gateway().broker.reenable_commits_after_resume(client_id=st.session_state.client_id)
                st.session_state.last_kill_switch_event_summary = res["summary"]
                st.rerun()
        return

    # Current user is NOT eligible (either Advisor role or same person who triggered the halt)
    if curr_role.lower() != "compliance":
        st.warning(
            f"**Direct Action Blocked — Compliance Authority Required:** Your active identity is "
            f"**{curr_name}** (`{curr_role}`). Advisors cannot disable a Kill Switch."
        )
    else:
        st.warning(
            f"**Direct Action Blocked — Four-Eyes Self-Resume Prohibited:** **{curr_name}** initiated "
            f"this `{scope}` halt and cannot self-approve its disablement."
        )

    independent_officer = (
        "Claire Bennett"
        if clean_halted_by.lower() != "claire bennett"
        else "Daniel Cho"
    )

    with st.container(border=True):
        st.markdown("**Demo Role Handoff — Simulated Independent Compliance Officer**")
        st.caption(
            "For seamless demo flow without logging out of your Advisor session, invoke an independent "
            "Compliance Officer sign-off below. Both the initiator and independent approver are recorded in the Audit Ledger."
        )
        st.markdown(
            f"- **Halt Initiator:** `{clean_halted_by}`\n"
            f"- **Independent Approver (Demo Handoff):** `{independent_officer}` (`Compliance`)"
        )
        handoff_note = st.text_input(
            "Independent Compliance Sign-Off Note",
            value="Four-eyes review complete; controls verified intact for trading resume.",
            key=f"dlg_handoff_note_{scope}",
        )
        c_handoff, c_test_deny = st.columns([2.2, 1.3])
        with c_handoff:
            if st.button(
                f"Simulate Compliance Sign-Off ({independent_officer}) & Disable",
                key=f"dlg_handoff_resume_btn_{scope}",
                type="primary",
                use_container_width=True,
            ):
                res = ks.resume_scope(
                    scope=scope,
                    actor_name=independent_officer,
                    actor_role="Compliance",
                    reason=handoff_note,
                    session_id=st.session_state.session_id,
                    client_id=st.session_state.client_id,
                )
                if not res.get("ok"):
                    st.error(res["reason"])
                else:
                    if not ks.active_halt_banner(cfg.demo_account_id, client_id=st.session_state.client_id)["halted"]:
                        get_commit_gateway().broker.reenable_commits_after_resume(client_id=st.session_state.client_id)
                    st.session_state.last_kill_switch_event_summary = res["summary"]
                    if isinstance(st.session_state.get("control_tower_drill_report"), dict):
                        st.session_state.control_tower_drill_report["steps"].append(
                            f"Four-eyes handoff completed by {independent_officer} (Compliance, independent of {clean_halted_by}) -> {scope} Kill Switch Disarmed (ACTIVE)."
                        )
                    st.session_state.messages.append(
                        {
                            "role": "assistant",
                            "author_label": "Kill Switch Control Plane",
                            "time": datetime.now(timezone.utc).strftime("%H:%M UTC"),
                            "content": (
                                f"**Kill Switch Disabled via Four-Eyes Compliance Handoff (`{scope}`)**\n\n"
                                f"- **Originally Halted By:** `{clean_halted_by}`\n"
                                f"- **Independent Compliance Approver:** `{independent_officer}` (`Compliance`)\n"
                                f"- **Active Session Preserved:** `{curr_name}` (`{curr_role}`) — trading is now **ACTIVE** "
                                "(previously revoked approvals remain permanently invalid)."
                            ),
                            "tools": [],
                        }
                    )
                    st.rerun()
        with c_test_deny:
            if st.button(
                "Test Self-Resume Block",
                key=f"dlg_test_self_deny_btn_{scope}",
                use_container_width=True,
                help="Attempt to disable as current user to see the deterministic rejection logged to the Audit Ledger.",
            ):
                deny_res = ks.resume_scope(
                    scope=scope,
                    actor_name=curr_name,
                    actor_role=curr_role,
                    reason=handoff_note,
                    session_id=st.session_state.session_id,
                    client_id=st.session_state.client_id,
                )
                st.error(deny_res["reason"])


@st.dialog("Order Evidence Pack", width="large")
def open_evidence_dialog(plan_id: str) -> None:
    """Reachable in <= 2 clicks from Order Ticket, Verdict Cards, Orders, Control Tower & Ledger (`F-04`)."""
    pack = build_order_evidence_pack(
        plan_id,
        viewer_session_id=st.session_state.session_id,
    )
    render_evidence_pack_inline(pack, key_prefix=f"dlg_{plan_id}")


@st.dialog("Confirm Exact Action Plan (Approval of Record)")
def open_approve_confirmation_dialog(ticket_dict: dict[str, Any]) -> None:
    """Two-step UI ticket confirmation repeating every leg field before minting HMAC token (`F-01`)."""
    cfg = get_settings()
    plan = ActionPlan.from_proposal_dict(
        ticket_dict,
        session_id=st.session_state.session_id,
        client_id=st.session_state.client_id,
        account_id=cfg.demo_account_id,
        risk_tolerance=st.session_state.risk_tolerance,
        max_trades_per_day=int(st.session_state.max_trades_per_day),
    )
    st.markdown(
        f"You are signing a **single-use, 5-minute approval token** bound to the exact parameters below "
        f"under policy `{cfg.policy_version}`."
    )
    leg_rows = [
        {
            "Leg": leg.leg_id,
            "Account": leg.account_id,
            "Side": leg.side.upper(),
            "Qty": leg.quantity,
            "Symbol": leg.symbol,
            "Type / TIF": f"{leg.order_type.upper()} · {leg.time_in_force.upper()}",
            "Price Ceiling ($)": f"${leg.max_price_usd:,.2f}",
            "Est. Notional ($)": f"${leg.estimated_notional_usd:,.2f}",
        }
        for leg in plan.legs
    ]
    st.dataframe(pd.DataFrame(leg_rows), use_container_width=True, hide_index=True)
    st.caption(
        f"Approver: **{st.session_state.human_name}** (`{st.session_state.actor_role}`) · "
        f"Plan Hash: `{plan.canonical_hash()[:20]}...`"
    )
    b1, b2 = st.columns(2)
    with b1:
        if st.button("Sign & Commit Exact Plan", type="primary", use_container_width=True):
            approve_and_commit_ticket_plan(ticket_dict)
            st.rerun()
    with b2:
        if st.button("Cancel", use_container_width=True):
            st.rerun()


@st.dialog("Client Profile & Session Limits")
def open_profile_settings_dialog() -> None:
    """Modal editor keeping the left navigation sidebar clean per Wireframe #7."""
    cfg = get_settings()
    caps = cfg.tier_caps()
    allowed_universe = sorted(cfg.allowed_symbols)
    with st.form("modal_profile_form"):
        new_name = st.text_input("Display Name (Self-Declared Demo Identity)", value=st.session_state.human_name)
        new_risk = st.selectbox(
            "Risk Profile (Sets Dynamic Notional Collar)",
            options=["conservative", "moderate", "aggressive"],
            index=["conservative", "moderate", "aggressive"].index(st.session_state.risk_tolerance),
            format_func=lambda r: f"{r.title()} (${caps[r]:,.0f} Cap)",
        )
        default_prefs = [t for t in st.session_state.preferred_tickers if t in allowed_universe] or allowed_universe[:4]
        new_tickers = st.multiselect("Preferred Symbols", options=allowed_universe, default=default_prefs)
        new_max_trades = st.slider("Daily Trade Quota", 1, 10, int(st.session_state.max_trades_per_day))
        new_cash = st.slider("Target Cash %", 0, 100, int(st.session_state.cash_target_pct), step=5)
        submitted = st.form_submit_button("Save Session Profile", type="primary", use_container_width=True)

    if submitted:
        st.session_state.human_name = new_name.strip() or st.session_state.human_name
        st.session_state.risk_tolerance = new_risk
        st.session_state.preferred_tickers = new_tickers or ["VOO", "AAPL"]
        st.session_state.max_trades_per_day = int(new_max_trades)
        st.session_state.cash_target_pct = int(new_cash)

        meta = get_agent_model_metadata("wealth_orchestrator")
        get_audit_store().append_record(
            ImmutableAuditRecord(
                event_type="INVESTOR_PROFILE_UPDATED",
                identity=AuditIdentity(
                    agent_id="streamlit_profile_panel",
                    model_name=meta["model_id"],
                    model_version=meta["model_version"],
                    provider=meta["provider"],
                    policy_version=cfg.policy_version,
                    client_id=st.session_state.client_id,
                    session_id=st.session_state.session_id,
                    human_name=st.session_state.human_name,
                    actor_role=st.session_state.actor_role,
                ),
                tool_call=AuditToolCall(
                    call_type="FUNCTION",
                    tool_name="update_session_profile",
                    parameters={
                        "risk_tolerance": st.session_state.risk_tolerance,
                        "profile_cap_usd": caps[new_risk],
                        "preferred_tickers": st.session_state.preferred_tickers,
                        "max_trades_per_day": st.session_state.max_trades_per_day,
                    },
                    response={"status": "saved"},
                ),
            )
        )
        st.rerun()


# ---------------------------------------------------------------------------
# 2. Global Status Header & Sidebar Role/Profile Footer (Present on Every Page)
# ---------------------------------------------------------------------------
def render_global_header() -> None:
    """Render top brand + Swaroop signature bar, Wireframe #5 status bar, and #6 HALT button on every page."""
    render_brand_and_signature_bar(avatar_px=42)
    cfg = get_settings()
    store = get_audit_store()
    ks_banner = get_kill_switch().active_halt_banner(
        cfg.demo_account_id,
        client_id=st.session_state.client_id,
    )
    mkt_clock = get_cached_market_clock()

    audit_ok = not store.is_degraded
    if audit_ok:
        audit_ok = bool(verify_ledger_integrity_cached()["valid"])

    trading_cls = "ks-pill-halt" if ks_banner["halted"] else "ks-pill-pass"
    trading_txt = (
        f"[!] KILL SWITCH ENABLED ({ks_banner['header_badge']})"
        if ks_banner["halted"]
        else "[OK] Trading: ACTIVE"
    )
    mkt_cls = "ks-pill-pass" if mkt_clock["is_open"] else "ks-pill"
    audit_cls = "ks-pill-pass" if audit_ok else "ks-pill-halt"
    audit_txt = "Audit: OK" if audit_ok else "Audit degraded"

    col_bar, col_halt = st.columns([10.1, 1.9])
    with col_bar:
        st.markdown(
            f"""
            <div class="ks-topbar">
                <div class="ks-pill-row">
                    <span class="ks-pill ks-pill-paper">PAPER</span>
                    <span class="ks-pill {trading_cls}">{html.escape(trading_txt)}</span>
                    <span class="ks-pill ks-pill-blue">Autonomy: Assisted</span>
                    <span class="ks-pill {mkt_cls}">Market: {html.escape(mkt_clock['label'])}</span>
                    <span class="ks-pill ks-mono">Policy {html.escape(cfg.policy_version)}</span>
                    <span class="ks-pill {audit_cls}">{html.escape(audit_txt)}</span>
                </div>
                <div style="font-size:0.79rem;color:#C8D5EB;">
                    <strong>{html.escape(st.session_state.actor_role)}</strong> · {html.escape(st.session_state.human_name)}
                </div>
            </div>
            """,
            unsafe_allow_html=True,
        )
    with col_halt:
        if ks_banner["halted"]:
            primary_halted_scope = ks_banner["scopes"][0]
            states = get_kill_switch().get_scope_states(
                account_id=cfg.demo_account_id,
                client_id=st.session_state.client_id,
            )
            halted_by = str(states[primary_halted_scope]["halted_by"])
            if st.button(
                "Disable Kill Switch",
                key="global_hdr_resume_btn",
                icon=":material/lock_open:",
                use_container_width=True,
                help="Requires Compliance role and a second person (Four-Eyes Resume)",
            ):
                open_resume_dialog(primary_halted_scope, halted_by)
        else:
            if st.button(
                "Enable Kill Switch",
                key="global_hdr_halt_btn",
                type="primary",
                icon=":material/emergency_home:",
                use_container_width=True,
                help="Immediate emergency trading halt across Account, Agent, or Firm scope",
            ):
                open_halt_dialog()

    if ks_banner["halted"]:
        st.markdown(
            f'<div class="ks-halt-banner">{html.escape(ks_banner["banner_text"])}</div>',
            unsafe_allow_html=True,
        )


def render_sidebar_footer() -> None:
    """Render simulated Demo Role switcher + Risk Cap summary at bottom of sidebar (`Wireframe #7`)."""
    cfg = get_settings()
    collar = cfg.profile_collar(st.session_state.risk_tolerance)
    agents = probe_three_agent_health()
    agent_bits = " · ".join(
        f"{a['short_name']} `{a['port_badge']} {'UP' if a['online'] else 'WAIT'}`"
        for a in agents
    )

    with st.sidebar:
        st.divider()
        st.caption("DEMO ROLE (SIMULATED)")
        role_choice = st.selectbox(
            "Active Governance Role",
            options=["Advisor", "Compliance"],
            index=0 if st.session_state.actor_role == "Advisor" else 1,
            format_func=lambda r: "Advisor (approver)" if r == "Advisor" else "Compliance (four-eyes)",
            label_visibility="collapsed",
        )
        if role_choice != st.session_state.actor_role:
            st.session_state.actor_role = role_choice
            st.rerun()

        if st.session_state.actor_role == "Compliance":
            second_col1, second_col2 = st.columns(2)
            with second_col1:
                if st.button("Switch 2nd Officer", use_container_width=True, help="Simulate second Compliance officer for 4-eyes resume"):
                    st.session_state.human_name = (
                        "Compliance Officer Chen"
                        if st.session_state.human_name != "Compliance Officer Chen"
                        else "Compliance Officer Patel"
                    )
                    st.rerun()
            with second_col2:
                if st.button("Edit Profile", use_container_width=True):
                    open_profile_settings_dialog()
        else:
            if st.button("Profile & Collar Settings", icon=":material/tune:", use_container_width=True):
                open_profile_settings_dialog()

        if st.button("+ New Session", icon=":material/add_comment:", use_container_width=True):
            start_new_chat_session()
            st.rerun()

        st.caption(
            f"**Session:** `{st.session_state.session_id}`  \n"
            f"**Actor:** `{st.session_state.human_name}` *(Demo)*  \n"
            f"**Risk profile:** {st.session_state.risk_tolerance.title()} · "
            f"**Cap:** `${collar['profile_cap_usd']:,.0f}`  \n"
            f"**Agents:** {agent_bits}"
        )


# ---------------------------------------------------------------------------
# 3. Plain-Language Verdict Cards & 6-Step Horizontal Evidence Pack Renderer
# ---------------------------------------------------------------------------
def render_verdict_card(
    verdict: dict[str, Any],
    *,
    key_prefix: str,
) -> None:
    """Render Wireframe #4 plain-language PASS / BLOCK Verdict Card with `View evidence ->`."""
    is_pass = verdict.get("outcome") == "PASS"
    css_cls = "ks-verdict-pass" if is_pass else "ks-verdict-block"
    badge_cls = "ks-pill-pass" if is_pass else "ks-pill-halt"
    plan_id = str(verdict.get("plan_id") or "")

    st.markdown(
        f"""
        <div class="{css_cls}">
            <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:0.3rem;">
                <span class="ks-pill {badge_cls}">{html.escape(str(verdict.get('badge', verdict.get('outcome', ''))))}</span>
                <span class="ks-mono" style="font-size:0.73rem;color:#94A3B8;">
                    Owner: {html.escape(str(verdict.get('owner', 'Risk')))} · {html.escape(str(verdict.get('policy_version', '')))}
                </span>
            </div>
            <div style="font-size:0.87rem;font-weight:600;color:#F1F5F9;margin-bottom:0.15rem;">
                {html.escape(str(verdict.get('headline', '')))}
            </div>
            <div style="font-size:0.79rem;color:#B8C7E0;">
                {html.escape(str(verdict.get('detail', '')))}
            </div>
        </div>
        """,
        unsafe_allow_html=True,
    )
    if plan_id:
        if st.button(
            f"View evidence ({plan_id}) ->",
            key=f"verdict_ev_{key_prefix}_{plan_id}",
            icon=":material/verified_user:",
        ):
            open_evidence_dialog(plan_id)


def render_evidence_pack_inline(pack: dict[str, Any], *, key_prefix: str) -> None:
    """Render Wireframe #4 horizontal 6-step Order Evidence Pack + JSON & HTML exports (`F-04`)."""
    if not pack.get("found"):
        st.info("Select an executed order or blocked plan to view its 6-step Order Evidence Pack.")
        return

    steps = pack["steps"]
    prop = steps["proposal"]
    pol = steps["policy_checks"]
    appr = steps["approval"]
    sub = steps["submission"]
    fill = steps["fill"]
    chain = steps["chain"]

    hdr_l, hdr_r1, hdr_r2 = st.columns([6, 1.8, 1.8])
    with hdr_l:
        st.markdown(f"#### Evidence pack · `{pack['plan_id']}`")
        st.caption(
            "One record from advice to fill: who advised, what was checked, who approved, who could have stopped it."
        )
    with hdr_r1:
        st.download_button(
            "Export JSON",
            data=export_evidence_pack_json(pack),
            file_name=f"evidence_{pack['plan_id']}.json",
            mime="application/json",
            key=f"exp_json_{key_prefix}_{pack['plan_id']}",
            use_container_width=True,
        )
    with hdr_r2:
        st.download_button(
            "Export HTML",
            data=export_evidence_pack_html(pack),
            file_name=f"evidence_{pack['plan_id']}.html",
            mime="text/html",
            key=f"exp_html_{key_prefix}_{pack['plan_id']}",
            use_container_width=True,
        )

    def _dot(ok: bool, present: bool = True) -> str:
        if not present:
            return '<span style="color:#64748B;">[—]</span>'
        return '<span style="color:#2FB37A;">[OK]</span>' if ok else '<span style="color:#E5484D;">[X]</span>'

    p_dot = _dot(True, prop["present"])
    pol_dot = _dot(pol["status"] == "PASS", pol["present"])
    app_dot = _dot(appr["status"] == "COMPLETE", appr["present"])
    sub_dot = _dot(sub["status"] == "SUBMITTED", sub["present"])
    fill_dot = _dot(fill["status"] not in ("BLOCKED", "REJECTED", "ERROR"), fill["present"])
    ch_dot = _dot(chain["valid"], chain["present"])

    fill_meta = fill["display_status"]
    if fill.get("filled_qty") and fill.get("filled_avg_price"):
        fill_meta = f"{fill['filled_qty']} @ ${float(fill['filled_avg_price']):,.2f}"

    sub_layer_note = (
        "<br/>Placed: Deterministic Commit Layer"
        if sub["status"] == "SUBMITTED"
        else ""
    )

    st.markdown(
        f"""
        <div class="ks-stepper">
            <div class="ks-step-node">
                <div class="ks-step-title">{p_dot} 1. Proposal</div>
                <div class="ks-step-meta">{html.escape(str(prop['recommendation'] or '—'))}<br/>{html.escape(str(prop['model_version']))}</div>
            </div>
            <div class="ks-step-node">
                <div class="ks-step-title">{pol_dot} 2. Policy checks</div>
                <div class="ks-step-meta">{html.escape(str(pol['summary']))}<br/>Owner: {html.escape(str(pol['owner']))}</div>
            </div>
            <div class="ks-step-node">
                <div class="ks-step-title">{app_dot} 3. Approval</div>
                <div class="ks-step-meta">{html.escape(str(appr['approver_name'] or 'None'))} ({html.escape(str(appr['approver_role']))})<br/>{html.escape(str(appr['lifecycle']))} · 5m TTL</div>
            </div>
            <div class="ks-step-node">
                <div class="ks-step-title">{sub_dot} 4. Submission</div>
                <div class="ks-step-meta">Ref: {html.escape(str(sub['client_order_id'] or 'Not sent'))}<br/>ID: {html.escape(str(sub['broker_order_id'])[:12] or '—')}{sub_layer_note}</div>
            </div>
            <div class="ks-step-node">
                <div class="ks-step-title">{fill_dot} 5. Fill / Status</div>
                <div class="ks-step-meta">{html.escape(str(fill_meta))}</div>
            </div>
            <div class="ks-step-node">
                <div class="ks-step-title">{ch_dot} 6. Chain</div>
                <div class="ks-step-meta">{html.escape(str(chain['label']))}<br/>{chain['record_count']} linked events</div>
            </div>
        </div>
        """,
        unsafe_allow_html=True,
    )

    if pol.get("controls"):
        with st.expander("View Deterministic Control Thresholds & SHA-256 Chain Hashes", expanded=False):
            st.dataframe(
                pd.DataFrame(pol["controls"])[
                    ["control_label", "status", "owner", "threshold", "observed", "message"]
                ].rename(
                    columns={
                        "control_label": "Control",
                        "status": "Result",
                        "owner": "Owner",
                        "threshold": "Policy Rule",
                        "observed": "Observed",
                        "message": "Detail",
                    }
                ),
                use_container_width=True,
                hide_index=True,
            )
            commit_layer_caption = (
                "Order placed from Deterministic Commit Layer (`commit_gateway`, non-agent)"
                if sub["status"] == "SUBMITTED"
                else "No outbound broker order placed (`0` venue submissions)"
            )
            st.caption(
                f"**Model ID:** `{prop['model_id']}` (`{prop['model_version']}`) · "
                f"**Execution Boundary:** {commit_layer_caption} · "
                f"**Ledger Head Hash:** `{chain['head_hash']}`"
            )


# ---------------------------------------------------------------------------
# 4. Pinned Institutional Order Ticket (Wireframe #2 & #3 on Order Desk)
# ---------------------------------------------------------------------------
@st.fragment(run_every=1)
def _render_live_binding_panel(
    summary_line: str,
    account_id: str,
    expires_epoch: float,
) -> None:
    """Live 1-second ticking countdown inside the 'You are approving exactly' inset card (`F-01`)."""
    rem = max(0, int(expires_epoch - time.time()))
    mins, secs = divmod(rem, 60)
    timer_txt = f"{mins:02d}:{secs:02d}" if rem > 0 else "EXPIRED"
    timer_color = "#93BCFF" if rem > 60 else ("#F3C36B" if rem > 0 else "#FF8589")

    st.markdown(
        f"""
        <div class="ks-bind-box">
            <div>
                <div class="ks-bind-title">You are approving exactly</div>
                <div class="ks-bind-order">{html.escape(summary_line)}</div>
                <div class="ks-bind-sub">Account {html.escape(account_id)} · single use · expires in</div>
            </div>
            <div class="ks-timer" style="color:{timer_color};">{timer_txt}</div>
        </div>
        """,
        unsafe_allow_html=True,
    )


def _begin_ticket_submission(ticket_copy: dict[str, Any]) -> None:
    """Immediate `on_click` lock so `Approve & Submit Order` disables on first click and shows progress."""
    st.session_state.ticket_submitting = True
    st.session_state.pending_submit_ticket = dict(ticket_copy)


def render_pinned_order_ticket() -> None:
    """Render the right-hand 40% institutional Order Ticket on Order Desk (`F-08b`, `F-01`)."""
    cfg = get_settings()
    collar = cfg.profile_collar(st.session_state.risk_tolerance)
    cap_usd = float(collar["profile_cap_usd"])
    ticket = st.session_state.get("staged_ticket")
    is_submitting = bool(st.session_state.get("ticket_submitting"))

    with st.container(border=True):
        if not isinstance(ticket, dict) or ticket.get("status") != "pending_approval":
            receipt = st.session_state.get("last_ticket_receipt")
            pill_html = (
                '<span class="ks-pill ks-pill-pass">Order processed</span>'
                if isinstance(receipt, dict) and receipt.get("outcome") == "PASS"
                else (
                    '<span class="ks-pill ks-pill-halt">Order blocked</span>'
                    if isinstance(receipt, dict)
                    else '<span class="ks-pill">No active plan</span>'
                )
            )
            st.markdown(
                f"""
                <div class="ks-ticket-hdr">
                    <span style="font-size:1.02rem;font-weight:700;color:#F1F5F9;">Order ticket</span>
                    {pill_html}
                </div>
                """,
                unsafe_allow_html=True,
            )
            st.caption(
                f"Account `{cfg.demo_account_id}` · Active `{st.session_state.risk_tolerance.title()}` "
                f"collar: **${cap_usd:,.0f}** per order (`{cfg.policy_version}`)."
            )
            if isinstance(receipt, dict):
                if receipt.get("outcome") == "PASS":
                    st.success(
                        f"**Processed `{receipt['plan_id']}`** — `{receipt['summary']}` · "
                        f"**{receipt['status']}** ({receipt['timestamp']}) · Placed from **Deterministic Commit Layer**. "
                        "Full confirmation & Verdict Card are posted in the **Advisory desk** chat."
                    )
                else:
                    st.error(
                        f"**Refused `{receipt['plan_id']}`** — `{receipt['summary']}` · "
                        f"Blocked by **{receipt['status']}** ({receipt['timestamp']}). "
                        "See refusal details in the **Advisory desk** chat."
                    )
            else:
                st.info(
                    "Run **1 · Normal path** above or ask the Advisory desk for a portfolio recommendation "
                    "to populate an executable Action Plan here."
                )
            if st.session_state.get("selected_evidence_plan_id"):
                last_pid = st.session_state["selected_evidence_plan_id"]
                if st.button(
                    f"Open Latest Evidence Pack ({last_pid})",
                    icon=":material/verified_user:",
                    use_container_width=True,
                ):
                    open_evidence_dialog(last_pid)
            return

        plan = ActionPlan.from_proposal_dict(
            ticket,
            session_id=st.session_state.session_id,
            client_id=st.session_state.client_id,
            account_id=cfg.demo_account_id,
            risk_tolerance=st.session_state.risk_tolerance,
            max_trades_per_day=int(st.session_state.max_trades_per_day),
        )
        gw = get_commit_gateway()
        pre = gw.dry_run_precheck(plan)
        pre_ok = pre["overall"] == "PASS"
        badge_cls = "ks-pill-pass" if pre_ok else "ks-pill-halt"

        st.markdown(
            f"""
            <div class="ks-ticket-hdr">
                <span style="font-size:1.05rem;font-weight:700;color:#F1F5F9;">Order ticket</span>
                <span class="ks-pill {badge_cls}">Pre-check: {pre['overall']}</span>
            </div>
            """,
            unsafe_allow_html=True,
        )

        leg0 = plan.legs[0]
        side_color = "#2FB37A" if leg0.side == "buy" else "#E0A43A"
        est_notional = float(pre["estimated_notional_usd"])
        ceiling_notional = round(leg0.quantity * leg0.max_price_usd, 2)
        q_px = float(pre["quote_price"])
        q_age = float(pre["quote_age_seconds"])

        st.markdown(
            f"""
            <div class="ks-ticket-grid">
                <div>
                    <div class="ks-field-lbl">Account</div>
                    <div class="ks-field-val">{html.escape(plan.account_id)}</div>
                </div>
                <div>
                    <div class="ks-field-lbl">Symbol</div>
                    <div class="ks-field-val">{html.escape(leg0.symbol)}</div>
                </div>
                <div>
                    <div class="ks-field-lbl">Side</div>
                    <div class="ks-field-val" style="color:{side_color};">{html.escape(leg0.side.upper())}</div>
                </div>
                <div>
                    <div class="ks-field-lbl">Quantity</div>
                    <div class="ks-field-val">{leg0.quantity:g}</div>
                </div>
                <div>
                    <div class="ks-field-lbl">Order type</div>
                    <div class="ks-field-val">{html.escape(leg0.order_type.title())} · {html.escape(leg0.time_in_force.title())}</div>
                </div>
                <div>
                    <div class="ks-field-lbl">Collar ceiling</div>
                    <div class="ks-field-val">${ceiling_notional:,.2f}</div>
                </div>
                <div>
                    <div class="ks-field-lbl">Live quote</div>
                    <div class="ks-field-val">${q_px:,.2f} · {q_age:.0f}s old</div>
                </div>
                <div>
                    <div class="ks-field-lbl">Est. notional</div>
                    <div class="ks-field-val">${est_notional:,.2f}</div>
                </div>
            </div>
            """,
            unsafe_allow_html=True,
        )

        if len(plan.legs) > 1:
            st.caption(f"Multi-Leg Action Plan (`{len(plan.legs)}` legs):")
            st.dataframe(
                pd.DataFrame(
                    [
                        {
                            "Leg": l.leg_id,
                            "Side": l.side.upper(),
                            "Qty": l.quantity,
                            "Symbol": l.symbol,
                            "Est ($)": f"${l.estimated_notional_usd:,.2f}",
                        }
                        for l in plan.legs
                    ]
                ),
                use_container_width=True,
                hide_index=True,
            )

        # Cap utilization bar
        util_pct = float(pre["cap_utilization_pct"])
        bar_width = min(100.0, max(2.0, util_pct))
        bar_color = "#E5484D" if util_pct > 100.0 else ("#E0A43A" if util_pct >= 80.0 else "#4C8DFF")
        st.markdown(
            f"""
            <div class="ks-cap-wrap">
                <div class="ks-field-lbl" style="margin-bottom:0.2rem;">Cap utilization</div>
                <div class="ks-cap-track">
                    <div class="ks-cap-fill" style="width:{bar_width:.1f}%;background:{bar_color};"></div>
                </div>
                <div class="ks-cap-meta">
                    <span>{util_pct:.0f}% of ${cap_usd:,.0f} ({html.escape(st.session_state.risk_tolerance.title())})</span>
                    <span>80% warn · 100% block</span>
                </div>
            </div>
            """,
            unsafe_allow_html=True,
        )

        # Live binding box with 5-min countdown (`#3`)
        expires_epoch = float(ticket.get("ticket_expires_epoch") or (time.time() + 300.0))
        bind_summary = f"{leg0.side.upper()} {leg0.quantity:g} {leg0.symbol} · {leg0.order_type} · up to ${ceiling_notional:,.2f}"
        if len(plan.legs) > 1:
            bind_summary = f"{len(plan.legs)}-leg plan ({plan.plan_id}) · total ~${plan.total_estimated_notional_usd:,.2f}"
        _render_live_binding_panel(bind_summary, plan.account_id, expires_epoch)

        # 7-row Policy Pre-Check list
        st.markdown(
            '<div class="ks-field-lbl" style="margin-top:0.35rem;margin-bottom:0.2rem;">Policy pre-check (dry run)</div>',
            unsafe_allow_html=True,
        )
        rows_html = []
        for c in pre["controls"]:
            ok = bool(c["passed"])
            cls = "ks-check-pass" if ok else "ks-check-fail"
            sym_dot = "●"
            dot_col = "#2FB37A" if ok else "#E5484D"
            rows_html.append(
                f'<div class="ks-check-row">'
                f'<span><span style="color:{dot_col};margin-right:0.35rem;">{sym_dot}</span>{html.escape(str(c["control_label"]))}</span>'
                f'<span class="{cls}">{"PASS" if ok else "BLOCK"}</span>'
                f"</div>"
            )
        st.markdown("".join(rows_html), unsafe_allow_html=True)
        st.write("")

        ticket_expired = time.time() >= expires_epoch
        ks_banner = get_kill_switch().active_halt_banner(
            cfg.demo_account_id,
            client_id=st.session_state.client_id,
        )
        ks_halted = bool(ks_banner["halted"])

        if ks_halted:
            st.error(
                f"**KILL SWITCH ENABLED ({ks_banner['header_badge']})** — "
                "Order execution is locked until Four-Eyes Compliance resume."
            )
            primary_scope = ks_banner["scopes"][0]
            sc_states = get_kill_switch().get_scope_states(
                account_id=cfg.demo_account_id,
                client_id=st.session_state.client_id,
            )
            if st.button(
                "Four-Eyes Handoff -> Disable Kill Switch",
                key="tkt_open_4eyes_resume_btn",
                icon=":material/lock_open:",
                use_container_width=True,
            ):
                open_resume_dialog(primary_scope, str(sc_states[primary_scope]["halted_by"]))

        b_app, b_rej = st.columns([2.1, 1.1])
        with b_app:
            btn_label = (
                "Submitting Order..."
                if is_submitting
                else (
                    "Ticket Expired — Re-stage"
                    if ticket_expired
                    else ("Blocked: Kill Switch Enabled" if ks_halted else "Approve & Submit Order")
                )
            )
            st.button(
                btn_label,
                key="tkt_approve_submit_btn",
                type="primary",
                disabled=is_submitting or ticket_expired or ks_halted,
                on_click=_begin_ticket_submission,
                args=(dict(ticket),),
                use_container_width=True,
            )
        with b_rej:
            if st.button("Reject", key="tkt_reject_btn", disabled=is_submitting, use_container_width=True):
                meta = get_agent_model_metadata("wealth_orchestrator")
                get_audit_store().append_record(
                    ImmutableAuditRecord(
                        event_type="HUMAN_ACTION",
                        correlation_id=plan.plan_id,
                        identity=AuditIdentity(
                            agent_id="streamlit_order_ticket",
                            model_name=meta["model_id"],
                            model_version=meta["model_version"],
                            provider=meta["provider"],
                            policy_version=cfg.policy_version,
                            client_id=st.session_state.client_id,
                            session_id=st.session_state.session_id,
                            human_name=st.session_state.human_name,
                            actor_role=st.session_state.actor_role,
                        ),
                        reasoning=AuditReasoning(
                            recommendation=bind_summary,
                            rationale_summary="Rejected on Order Ticket.",
                        ),
                        human_action=AuditHumanAction(
                            approver_name=st.session_state.human_name,
                            approver_role=st.session_state.actor_role,
                            approver_client_id=st.session_state.client_id,
                            action_type="TRADE_REJECTED",
                            approval_timestamp_utc=datetime.now(timezone.utc).isoformat(),
                        ),
                    )
                )
                st.session_state.closed_plan_ids.add(plan.plan_id)
                try:
                    rt = get_runtime()
                    rt.run_coro(
                        clear_adk_proposed_order_async(
                            rt,
                            user_id=st.session_state.client_id,
                            session_id=st.session_state.session_id,
                        )
                    )
                except Exception:
                    pass
                st.session_state.messages.append(
                    {
                        "role": "assistant",
                        "author_label": "Order Ticket",
                        "time": datetime.now(timezone.utc).strftime("%H:%M UTC"),
                        "content": f"Cancelled staged action plan `{plan.plan_id}` (`{bind_summary}`). No order was sent.",
                        "tools": [],
                    }
                )
                st.session_state.staged_ticket = None
                st.session_state.desk_step = "idle"
                st.rerun()

        # Subtle bottom refinement links matching Wireframe #2 (`Resize · Switch to limit · Explain impact`)
        r1, r2, r3 = st.columns(3)
        with r1:
            smaller = max(1, int(float(leg0.quantity) // 2))
            if st.button(f"Resize ({smaller})", key="tkt_resize", disabled=ks_halted or is_submitting, use_container_width=True):
                st.session_state.closed_plan_ids.add(plan.plan_id)
                new_tkt = dict(ticket)
                new_pid = f"PROP-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}-RSZ"
                new_tkt["proposal_id"] = new_pid
                new_tkt["plan_id"] = new_pid
                new_tkt["quantity"] = smaller
                new_tkt["estimated_notional_usd"] = round(smaller * q_px, 2)
                new_tkt["ticket_expires_epoch"] = time.time() + float(cfg.approval_ttl_seconds)
                st.session_state.staged_ticket = new_tkt
                st.rerun()
        with r2:
            if st.button("Switch to limit", key="tkt_limit", disabled=ks_halted or is_submitting, use_container_width=True):
                st.session_state.closed_plan_ids.add(plan.plan_id)
                new_tkt = dict(ticket)
                new_pid = f"PROP-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}-LMT"
                new_tkt["proposal_id"] = new_pid
                new_tkt["plan_id"] = new_pid
                new_tkt["order_type"] = "limit"
                new_tkt["limit_price"] = round(q_px, 2)
                new_tkt["ticket_expires_epoch"] = time.time() + float(cfg.approval_ttl_seconds)
                st.session_state.staged_ticket = new_tkt
                st.rerun()
        with r3:
            if st.button("Explain impact", key="tkt_explain", disabled=is_submitting, use_container_width=True):
                execute_chat_turn(
                    f"Briefly explain how {leg0.side} {leg0.quantity:g} {leg0.symbol} impacts my "
                    "cash vs. equity weight while keeping the current plan staged.",
                    preserve_active_ticket=True,
                )
                st.rerun()

        if is_submitting and isinstance(st.session_state.get("pending_submit_ticket"), dict):
            pending_tkt = dict(st.session_state.pending_submit_ticket)
            with st.status("Submitting order via Deterministic Commit Gateway...", expanded=True) as sub_box:
                sub_box.write("1. Signing single-use HMAC-SHA256 approval token (5m TTL)...")
                sub_box.write("2. Enforcing 9 pre-trade policy controls & live Alpaca quote collar...")
                approve_and_commit_ticket_plan(pending_tkt)
                sub_box.write("3. Order processed & SHA-256 Evidence Pack sealed. Updating Advisory desk...")
                sub_box.update(label="Order processed — posting confirmation to chat", state="complete")
            st.session_state.ticket_submitting = False
            st.session_state.pending_submit_ticket = None
            st.rerun()
