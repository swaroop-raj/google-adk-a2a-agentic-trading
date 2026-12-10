"""Portfolio & Orders Page — KPI Row, Orders Table Primary, and Horizontal Allocation Table (F-08b)."""

from __future__ import annotations

import html

import pandas as pd
import plotly.express as px
import streamlit as st

from audit.alpaca_rest import fetch_live_alpaca_dashboard, format_institutional_order_status
from audit.evidence_pack import list_recent_evidence_plans
from common.settings import get_settings
from ui.components import open_evidence_dialog, render_global_header, render_sidebar_footer
from ui.runtime import get_cached_market_clock


def render_portfolio_orders_page() -> None:
    render_global_header()
    render_sidebar_footer()
    cfg = get_settings()
    mkt_clock = get_cached_market_clock()

    hdr_l, hdr_r = st.columns([5, 1.3])
    with hdr_l:
        st.markdown(
            """
            <div class="ks-page-hdr">
                <h1 class="ks-page-title">Portfolio &amp; Orders</h1>
                <span class="ks-page-sub">Direct Alpaca Paper REST v2 feed · Zero LLM calls</span>
            </div>
            """,
            unsafe_allow_html=True,
        )
    with hdr_r:
        if st.button("Refresh Feed", icon=":material/refresh:", use_container_width=True):
            st.session_state.alpaca_dashboard_cache = fetch_live_alpaca_dashboard()

    if st.session_state.alpaca_dashboard_cache is None:
        st.session_state.alpaca_dashboard_cache = fetch_live_alpaca_dashboard()
    dash = st.session_state.alpaca_dashboard_cache

    # Prominent, non-intrusive Live Alpaca Paper Trading Environment Strip
    banner_cls = "ks-live-paper-banner" if dash["ok"] else "ks-live-paper-offline"
    live_pill = (
        '<span class="ks-pill ks-pill-pass">[LIVE] ALPACA PAPER TRADING</span>'
        if dash["ok"]
        else '<span class="ks-pill ks-pill-paper">[LOCAL] PAPER FEED OFFLINE</span>'
    )
    mkt_pill_cls = "ks-pill ks-pill-pass" if mkt_clock["is_open"] else "ks-pill"
    st.markdown(
        f"""
        <div class="{banner_cls}">
            <div style="display:flex;align-items:center;flex-wrap:wrap;gap:0.55rem;">
                {live_pill}
                <span style="font-size:0.82rem;color:#DCE6F7;">
                    Connected directly to <strong>paper-api.alpaca.markets/v2</strong> — real-time paper balances, quotes &amp; order fills using virtual funds (zero live-money path).
                </span>
            </div>
            <div class="ks-pill-row">
                <span class="ks-pill ks-mono">Account: {html.escape(cfg.demo_account_id)}</span>
                <span class="{mkt_pill_cls}">Market: {html.escape(mkt_clock["label"])}</span>
                <span class="ks-pill ks-pill-paper">VIRTUAL FUNDS</span>
            </div>
        </div>
        """,
        unsafe_allow_html=True,
    )

    # 1. Key Figures Row
    if dash["ok"]:
        acct = dash["account"]
        k1, k2, k3, k4 = st.columns(4)
        k1.metric(
            "Total Portfolio Equity",
            f"${acct['equity']:,.2f}",
            delta=f"{acct['day_pl_usd']:+,.2f} ({acct['day_pl_pct']:+.2f}%) today",
        )
        k2.metric(
            "Available Cash",
            f"${acct['cash']:,.2f}",
            delta=f"{acct['cash_weight_pct']:.1f}% of equity",
            delta_color="off",
        )
        k3.metric("Paper Buying Power", f"${acct['buying_power']:,.2f}")
        k4.metric("Account Status", f"{acct['status']} · PAPER")
    else:
        st.warning(f"Live Alpaca Paper feed unavailable ({dash['error']}). Displaying local ledger orders below.")

    # 2. Orders Table as Main Element (with human-readable status, client_order_id, and View evidence)
    st.markdown("#### Orders & Governed Execution Plans")
    evidence_plans = list_recent_evidence_plans(
        viewer_session_id=st.session_state.session_id,
        limit=25,
    )

    if dash["ok"] and dash["orders"]:
        ord_rows = []
        for o in dash["orders"]:
            coid = str(o.get("client_order_id") or "")
            plan_ref = coid.rsplit("-LEG-", 1)[0] if "-LEG-" in coid else ""
            ord_rows.append(
                {
                    "Submitted (UTC)": str(o.get("submitted_at", ""))[:19].replace("T", " "),
                    "Symbol": o.get("symbol", ""),
                    "Side": str(o.get("side", "")).upper(),
                    "Qty": o.get("qty", ""),
                    "Filled Qty": o.get("filled_qty", ""),
                    "Fill Price ($)": o.get("filled_avg_price"),
                    "Type": str(o.get("type", "")).upper(),
                    "Status": format_institutional_order_status(
                        str(o.get("status", "")), market_is_open=mkt_clock["is_open"]
                    ),
                    "Client Order ID": coid or "—",
                    "Plan Ref": plan_ref or "—",
                    "Broker Order ID": str(o.get("id", ""))[:14],
                }
            )
        st.dataframe(pd.DataFrame(ord_rows), use_container_width=True, hide_index=True)
    elif evidence_plans:
        st.dataframe(
            pd.DataFrame(evidence_plans)[
                ["timestamp_utc", "plan_id", "order", "outcome", "fill_status", "owner", "chain_label"]
            ].rename(
                columns={
                    "timestamp_utc": "Timestamp (UTC)",
                    "plan_id": "Plan ID",
                    "order": "Order",
                    "outcome": "Gateway Verdict",
                    "fill_status": "Status",
                    "owner": "Owner",
                    "chain_label": "Chain",
                }
            ),
            use_container_width=True,
            hide_index=True,
        )
    else:
        st.caption("No paper orders or execution plans recorded yet.")

    if evidence_plans:
        ev_c1, ev_c2 = st.columns([4, 1.5])
        plan_ids = [p["plan_id"] for p in evidence_plans]
        with ev_c1:
            chosen_pid = st.selectbox(
                "Select Order / Plan to Inspect 6-Step Evidence Pack",
                options=plan_ids,
                format_func=lambda pid: next(
                    (f"{p['plan_id']} · {p['order']} · [{p['outcome']}] · {p['fill_status']}" for p in evidence_plans if p["plan_id"] == pid),
                    pid,
                ),
                label_visibility="collapsed",
            )
        with ev_c2:
            if st.button("View evidence ->", icon=":material/verified_user:", use_container_width=True):
                open_evidence_dialog(chosen_pid)

    # 3. Holdings & Horizontal Allocation Table/Bar (Replaces consumer donut chart per F-08b)
    if dash["ok"]:
        st.divider()
        acct = dash["account"]
        eq = max(1.0, float(acct["equity"]))
        alloc_rows = [
            {
                "Asset": "CASH (USD)",
                "Shares": "—",
                "Live Price ($)": 1.00,
                "Market Value ($)": round(max(0.0, float(acct["cash"])), 2),
                "Weight (%)": round((max(0.0, float(acct["cash"])) / eq) * 100.0, 2),
                "Unrealized P&L ($)": 0.00,
            }
        ]
        for p in dash["positions"]:
            alloc_rows.append(
                {
                    "Asset": p["symbol"],
                    "Shares": p["qty"],
                    "Live Price ($)": p["current_price"],
                    "Market Value ($)": p["market_value"],
                    "Weight (%)": p["weight_pct"],
                    "Unrealized P&L ($)": p["unrealized_pl"],
                }
            )
        alloc_df = pd.DataFrame(alloc_rows)

        col_tbl, col_bar = st.columns([6.5, 3.5], gap="medium")
        with col_tbl:
            st.markdown("#### Portfolio Allocation & Open Positions")
            st.dataframe(alloc_df, use_container_width=True, hide_index=True)
        with col_bar:
            st.markdown("#### Allocation Weights (%)")
            fig_bar = px.bar(
                alloc_df,
                x="Weight (%)",
                y="Asset",
                orientation="h",
                text="Weight (%)",
            )
            fig_bar.update_traces(marker_color="#4C8DFF", texttemplate="%{text:.1f}%", textposition="auto")
            fig_bar.update_layout(
                height=max(200, 48 * len(alloc_df)),
                margin=dict(l=10, r=15, t=10, b=20),
                paper_bgcolor="rgba(0,0,0,0)",
                plot_bgcolor="#121A2B",
                font_color="#E6EDF7",
                yaxis=dict(autorange="reversed"),
            )
            st.plotly_chart(fig_bar, use_container_width=True)
