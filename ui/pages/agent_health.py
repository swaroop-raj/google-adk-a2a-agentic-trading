"""Agent Health Page — Live Multi-Agent Service Probes, Port/In-Process Mode & Credential Boundary Matrix."""

from __future__ import annotations

import html

import pandas as pd
import streamlit as st

from common.model_registry import get_model_registry
from common.settings import get_settings
from execution_gateway.gateway import get_commit_gateway
from ui.components import render_global_header, render_sidebar_footer
from ui.runtime import get_cached_market_clock, probe_three_agent_health


def render_agent_health_page() -> None:
    render_global_header()
    render_sidebar_footer()
    cfg = get_settings()
    mkt_clock = get_cached_market_clock()
    gw = get_commit_gateway()

    hdr_l, hdr_r = st.columns([5.2, 1.4])
    with hdr_l:
        st.markdown(
            """
            <div class="ks-page-hdr">
                <h1 class="ks-page-title">Agent Health</h1>
                <span class="ks-admin-tag">Multi-agent runtime &amp; least-privilege wiring</span>
            </div>
            """,
            unsafe_allow_html=True,
        )
    with hdr_r:
        reprobe = st.button("Re-probe Agents", icon=":material/refresh:", use_container_width=True)
        if reprobe:
            st.toast("Re-probed all three agent services and Commit Gateway.", icon=":material/check_circle:")

    agents = probe_three_agent_health()
    online_count = sum(1 for a in agents if a["online"])
    mode_label = (
        "In-Process Silo Mode (Streamlit Cloud Container)"
        if cfg.is_inprocess_mode
        else "Multi-Port Standalone A2A Mode (:8501 · :8001 · :8002)"
    )

    banner_cls = "ks-live-paper-banner" if online_count == 3 else "ks-live-paper-offline"
    status_pill = (
        '<span class="ks-pill ks-pill-pass">● 3 agents online</span>'
        if online_count == 3
        else '<span class="ks-pill ks-pill-paper">● Waking the agents...</span>'
    )
    gw_ok = gw.broker.is_commit_enabled_for(st.session_state.client_id)
    gw_pill = (
        '<span class="ks-pill ks-pill-pass">Commit Gateway: Armed (Paper Only)</span>'
        if gw_ok
        else '<span class="ks-pill ks-pill-halt">Commit Gateway: Halted</span>'
    )

    st.html(
        f"""
        <div class="{banner_cls}">
            <div style="display:flex;align-items:center;flex-wrap:wrap;gap:0.55rem;">
                {status_pill}
                <span style="font-size:13.5px;color:#E6EDF7;">
                    <strong>Active Topology:</strong> {html.escape(mode_label)} — reasoning, read-only market data, and broker commit authority are strictly separated.
                </span>
            </div>
            <div class="ks-pill-row">
                {gw_pill}
                <span class="ks-pill ks-mono">Market: {html.escape(mkt_clock["label"])}</span>
            </div>
        </div>
        """
    )

    # 1. Three Standalone Google ADK Agent Health Cards
    reg = get_model_registry()
    cards_html: list[str] = []
    for ag in agents:
        is_up = bool(ag["online"])
        card_cls = "ks-agent-card ks-agent-card-online" if is_up else "ks-agent-card"
        pill_cls = "ks-pill ks-pill-pass" if is_up else "ks-pill ks-pill-paper"
        aid = str(ag["agent_id"])
        model_entry = reg.get(aid)
        model_str = f"{model_entry.model_id} ({model_entry.pinned_version})" if model_entry else cfg.adk_model
        cards_html.append(
            f'<div class="{card_cls}">'
            f'<div class="ks-agent-hdr">'
            f'<span class="ks-agent-title">{html.escape(str(ag["index"]))} · {html.escape(str(ag["display_name"]))}</span>'
            f'<span class="{pill_cls}">● {html.escape(str(ag["status_text"]))}</span>'
            f"</div>"
            f'<div class="ks-pill-row" style="margin-bottom:0.45rem;">'
            f'<span class="ks-pill ks-pill-blue ks-mono">{html.escape(str(ag["endpoint_label"]))}</span>'
            f'<span class="ks-pill ks-mono">{html.escape(str(ag["protocol"]))}</span>'
            f"</div>"
            f'<div class="ks-agent-meta">{html.escape(str(ag["role_summary"]))}</div>'
            f'<div class="ks-agent-priv" style="margin-bottom:0.25rem;">Boundary: {html.escape(str(ag["privilege_boundary"]))}</div>'
            f'<div class="ks-mono" style="font-size:12px;color:#8FA1BD;">Pinned Model: {html.escape(model_str)}</div>'
            f"</div>"
        )

    st.html(f'<div class="ks-agent-grid">{"".join(cards_html)}</div>')

    # 2. Architectural Boundary Matrix: Why Agents Never Hold the Keys
    with st.container(border=True):
        st.markdown("#### Least-Privilege Service & Credential Matrix")
        st.caption(
            "Agent boundaries remain identical in both `KEYSTONE_MODE=multiport` (local separate Uvicorn processes) "
            "and `KEYSTONE_MODE=inprocess` (single-port Streamlit Community Cloud container)."
        )
        matrix_rows = [
            {
                "Component": "01 · Orchestrator Agent (wealth_orchestrator)",
                "Hosting (Multiport / Cloud)": ":8501 ADK Host / in-process",
                "Duty Zone": "CONVERSATION",
                "Permitted Tools": "5 session & staging tools (stage_trade_proposal, save_investor_profile)",
                "Holds Broker Keys?": "NO (Zero keys)",
                "Can Place Orders?": "NO — Stages ticket for human approval only",
            },
            {
                "Component": "02 · Advisory Agent (allocation_silo_agent)",
                "Hosting (Multiport / Cloud)": ":8001 A2A Server / in-process",
                "Duty Zone": "THINK (Read-Only)",
                "Permitted Tools": "7 read-only Alpaca MCP tools (balances, positions, live quotes)",
                "Holds Broker Keys?": "Read-only data scope only",
                "Can Place Orders?": "NO — Order placement tools filtered out",
            },
            {
                "Component": "03 · Execution Agent (trade_silo_agent)",
                "Hosting (Multiport / Cloud)": ":8002 Key-Free A2A / in-process",
                "Duty Zone": "PLAN EXECUTION",
                "Permitted Tools": "1 tool: request_action -> Deterministic Commit Gateway",
                "Holds Broker Keys?": "NO (Keys explicitly stripped)",
                "Can Place Orders?": "NO — Must pass Commit Gateway 9-control check",
            },
            {
                "Component": "04 · Deterministic Commit Gateway (Non-LLM Python)",
                "Hosting (Multiport / Cloud)": "Deterministic Control Plane",
                "Duty Zone": "CHECK + ACT",
                "Permitted Tools": "9 deterministic pre-trade checks + Alpaca Paper REST v2",
                "Holds Broker Keys?": "YES (Paper-only keys)",
                "Can Place Orders?": "YES — Only with valid single-use 5m HMAC human token",
            },
        ]
        st.dataframe(pd.DataFrame(matrix_rows), use_container_width=True, hide_index=True)
