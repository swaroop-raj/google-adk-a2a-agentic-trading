"""Control Tower Page — 3-Scope Kill Switch, Inline Drill Scorecard, Auto-Halt Rules, Evidence Pack & F-10."""

from __future__ import annotations

import html

import pandas as pd
import streamlit as st

from audit.control_plane import get_kill_switch
from audit.evidence_pack import build_order_evidence_pack, list_recent_evidence_plans
from common.policy import HONEST_LABELING_SPEC, get_autohalt_rules_display
from common.settings import get_settings
from execution_gateway.gateway import get_commit_gateway
from scenarios import run_guided_scenario
from ui.components import (
    open_evidence_dialog,
    open_halt_dialog,
    open_resume_dialog,
    render_evidence_pack_inline,
    render_global_header,
    render_sidebar_footer,
)
from ui.runtime import reset_demo_environment_and_ledger


def render_control_tower_page() -> None:
    render_global_header()
    render_sidebar_footer()
    cfg = get_settings()
    ks = get_kill_switch()
    states = ks.get_scope_states(
        account_id=cfg.demo_account_id,
        client_id=st.session_state.client_id,
    )

    hdr_l, hdr_reset = st.columns([7.5, 2.5])
    with hdr_l:
        st.markdown(
            """
            <div class="ks-page-hdr">
                <h1 class="ks-page-title">Control Tower</h1>
                <span class="ks-admin-tag">Admin console, shown for demonstration</span>
            </div>
            """,
            unsafe_allow_html=True,
        )
    with hdr_reset:
        if st.button(
            "Reset Demo Ledger (Fresh Genesis)",
            key="ct_reset_genesis_btn",
            icon=":material/restart_alt:",
            use_container_width=True,
            help="Archive/clear current SQLite demo file and start a fresh Genesis hash chain",
        ):
            reset_demo_environment_and_ledger()
            st.rerun()

    # Top Row: #1 Kill Switch (Left) | #2 Auto-Halt Rules (Right)
    c_ks, c_rules = st.columns([5.6, 4.4], gap="medium")

    with c_ks:
        with st.container(border=True):
            any_halted = any(bool(s["halted"]) for s in states.values())
            panel_badge = (
                '<span class="ks-pill ks-pill-halt">KILL SWITCH ENABLED</span>'
                if any_halted
                else '<span class="ks-pill ks-pill-pass">Disarmed · Trading Active</span>'
            )
            st.markdown(
                f"<div style='display:flex;justify-content:space-between;align-items:center;margin-bottom:0.6rem;'>"
                f"<span style='font-size:1.05rem;font-weight:700;color:#F1F5F9;'>Kill switch</span>"
                f"{panel_badge}</div>",
                unsafe_allow_html=True,
            )

            scope_meta = [
                ("Agent", "Agent · Execution service (:8002)"),
                ("Account", f"Account · {cfg.demo_account_id}"),
                ("Firm", "Firm · all agent orders"),
            ]
            last_cancelled = 0
            last_revoked = 0
            for sc_key, sc_title in scope_meta:
                st_info = states[sc_key]  # type: ignore[index]
                is_halted = bool(st_info["halted"])
                is_cascaded = bool(st_info.get("cascaded_from_firm"))
                if is_halted:
                    last_cancelled = max(last_cancelled, int(st_info["cancelled_orders"]))
                    last_revoked = max(last_revoked, int(st_info["revoked_approvals"]))

                r_left, r_btn = st.columns([3.7, 1.8])
                with r_left:
                    if is_halted:
                        status_line = (
                            f"<span style='color:#FF8589;font-weight:700;'>KILL SWITCH ENABLED (HALTED)</span> "
                            f"<span style='color:#CBD5E1;'>· by {html.escape(st_info['halted_by'])} "
                            f"({html.escape(st_info['trigger_type'])})</span>"
                        )
                    elif is_cascaded:
                        firm_actor = str(states["Firm"]["halted_by"])
                        status_line = (
                            f"<span style='color:#FF8589;font-weight:700;'>KILL SWITCH ENABLED (Cascaded from Firm Halt)</span> "
                            f"<span style='color:#CBD5E1;'>· firm-wide halt by {html.escape(firm_actor)}</span>"
                        )
                    else:
                        status_line = (
                            "<span style='color:#2FB37A;font-weight:600;'>Kill Switch Disarmed · Trading Active</span>"
                        )
                    st.markdown(
                        f"<div style='font-size:0.88rem;font-weight:600;color:#F1F5F9;'>{html.escape(sc_title)}</div>"
                        f"<div style='font-size:0.75rem;margin-bottom:0.4rem;'>{status_line}</div>",
                        unsafe_allow_html=True,
                    )
                with r_btn:
                    if is_halted:
                        if st.button("Disable Kill Switch", key=f"ct_res_{sc_key}", use_container_width=True):
                            open_resume_dialog(sc_key, str(st_info["halted_by"]))
                    elif is_cascaded:
                        if st.button("Disable Firm Halt", key=f"ct_res_casc_{sc_key}", use_container_width=True):
                            open_resume_dialog("Firm", str(states["Firm"]["halted_by"]))
                    else:
                        if st.button("Enable Kill Switch", key=f"ct_halt_{sc_key}", type="primary", use_container_width=True):
                            open_halt_dialog(default_scope=sc_key)

            st.caption(
                f"Last halt impact: {last_cancelled} open order(s) cancelled · {last_revoked} approval(s) revoked · "
                "gateway credential commit path disabled (`Demo`)."
            )

            d1, d2 = st.columns([2.4, 2.6])
            with d1:
                if st.button("Run Kill-Switch Drill", key="ct_run_drill", icon=":material/science:", use_container_width=True):
                    drill_res = run_guided_scenario(
                        6,
                        session_id=st.session_state.session_id,
                        client_id=st.session_state.client_id,
                        actor_name=st.session_state.human_name or "Demo Reviewer",
                        risk_tolerance=st.session_state.risk_tolerance,
                        leave_kill_switch_enabled_on_drill=True,
                    )
                    st.session_state.control_tower_drill_report = {
                        "plan_id": drill_res.plan_id,
                        "headline": drill_res.headline,
                        "steps": list(drill_res.steps_log),
                    }
                    st.session_state.selected_evidence_plan_id = drill_res.plan_id
                    st.rerun()
            with d2:
                st.caption("Admin drill enables Firm Kill Switch (cascading across all 3 levels) to verify blocked trading live.")

            # Inline Persistent Drill Scorecard (Replaces ephemeral top-right toast!)
            drill_rep = st.session_state.get("control_tower_drill_report")
            if isinstance(drill_rep, dict):
                st.divider()
                st.markdown("**Kill-Switch Drill Execution Scorecard**")
                for idx, step_txt in enumerate(drill_rep.get("steps", []), start=1):
                    st.markdown(f"{idx}. {step_txt}")

                halted_drill_scope = (
                    "Firm"
                    if states["Firm"]["halted"]
                    else ("Account" if states["Account"]["halted"] else ("Agent" if states["Agent"]["halted"] else ""))
                )
                if halted_drill_scope:
                    halted_by = str(states[halted_drill_scope]["halted_by"])
                    second_officer = (
                        "Claire Bennett"
                        if halted_by.strip().lower() != "claire bennett"
                        else "Daniel Cho"
                    )
                    if st.button(
                        f"Simulate Independent Compliance Sign-Off ({second_officer}) & Disable {halted_drill_scope} Kill Switch",
                        key="ct_drill_complete_4eyes",
                        type="primary",
                        use_container_width=True,
                    ):
                        res_4e = ks.resume_scope(
                            scope=halted_drill_scope,
                            actor_name=second_officer,
                            actor_role="Compliance",
                            reason="Control Tower drill four-eyes verification complete",
                            session_id=st.session_state.session_id,
                            client_id=st.session_state.client_id,
                        )
                        if res_4e.get("ok") and not ks.active_halt_banner(
                            cfg.demo_account_id,
                            client_id=st.session_state.client_id,
                        )["halted"]:
                            get_commit_gateway().broker.reenable_commits_after_resume(
                                client_id=st.session_state.client_id
                            )
                        drill_rep["steps"].append(
                            f"Four-eyes resume completed by {second_officer} (Compliance) -> {halted_drill_scope} Kill Switch Disarmed (ACTIVE)."
                        )
                        st.rerun()

    with c_rules:
        with st.container(border=True):
            st.markdown("#### Auto-halt rules")
            rules_df = pd.DataFrame(get_autohalt_rules_display(cfg)).rename(
                columns={
                    "rule": "Trigger Rule",
                    "threshold": "Threshold",
                    "scope": "Halt Scope",
                    "owner": "Owner",
                }
            )
            st.dataframe(rules_df, use_container_width=True, hide_index=True)
            st.caption(f"Thresholds versioned under policy `{cfg.policy_version}`.")

    # Middle Card (#3): Recent Blocked & Executed Plans with 1-Click Evidence Lookup
    plans = list_recent_evidence_plans(
        viewer_session_id=st.session_state.session_id,
        limit=20,
    )
    with st.container(border=True):
        st.markdown("#### Recent Governance Decisions & Blocked Attempts")
        if not plans:
            st.caption("No governance decisions recorded in this ledger yet. Run any Guided Scenario on Order Desk to populate.")
        else:
            tbl = pd.DataFrame(plans)[
                ["timestamp_utc", "plan_id", "order", "outcome", "deciding_control", "owner", "fill_status"]
            ].rename(
                columns={
                    "timestamp_utc": "Time (UTC)",
                    "plan_id": "Plan ID",
                    "order": "Order / Action",
                    "outcome": "Outcome",
                    "deciding_control": "Deciding Control",
                    "owner": "Owner",
                    "fill_status": "Broker Status",
                }
            )
            st.dataframe(tbl, use_container_width=True, hide_index=True)

            sel_col, btn_col = st.columns([4.5, 1.5])
            plan_ids = [p["plan_id"] for p in plans]
            default_pid = st.session_state.get("selected_evidence_plan_id")
            default_idx = plan_ids.index(default_pid) if default_pid in plan_ids else 0
            with sel_col:
                selected_pid = st.selectbox(
                    "Inspect Order Evidence Pack",
                    options=plan_ids,
                    index=default_idx,
                    format_func=lambda pid: next(
                        (f"{p['plan_id']} — {p['order']} [{p['outcome']}]" for p in plans if p["plan_id"] == pid),
                        pid,
                    ),
                    label_visibility="collapsed",
                )
                st.session_state.selected_evidence_plan_id = selected_pid
            with btn_col:
                if st.button("Open Modal ->", key="ct_open_ev_modal", use_container_width=True):
                    open_evidence_dialog(selected_pid)

    # Bottom Card (#4): Inline Horizontal 6-Step Evidence Pack
    active_pid = st.session_state.get("selected_evidence_plan_id") or (plans[0]["plan_id"] if plans else "")
    with st.container(border=True):
        if active_pid:
            pack = build_order_evidence_pack(
                active_pid,
                viewer_session_id=st.session_state.session_id,
            )
            render_evidence_pack_inline(pack, key_prefix="ct_inline")
        else:
            st.markdown("#### Evidence pack")
            st.caption(
                "One record from advice to fill: who advised, what was checked, who approved, who could have stopped it."
            )

    # F-10 Honest Labeling Panel ("What this demo proves / What production adds")
    with st.container(border=True):
        st.markdown("#### Governance Scope: What This Demo Proves vs. What Production Adds (F-10)")
        h1, h2 = st.columns(2, gap="medium")
        with h1:
            st.markdown("**What This Demo Proves**")
            for item in HONEST_LABELING_SPEC["demo_proves"]:
                st.markdown(f"- {item}")
            st.markdown("**The Demo States Plainly (`Demo` Tags)**")
            for item in HONEST_LABELING_SPEC["demo_states_plainly"]:
                st.markdown(f"- {item}")
        with h2:
            st.markdown("**What Production Adds**")
            for item in HONEST_LABELING_SPEC["production_adds"]:
                st.markdown(f"- {item}")
