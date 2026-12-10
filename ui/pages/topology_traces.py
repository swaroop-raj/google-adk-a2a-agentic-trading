"""Topology & Traces Page — Engineering Architecture Graph, OTel Waterfall & Model Registry (F-12, F-08b)."""

from __future__ import annotations

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from audit.otel_tracing import build_styled_agent_graph_dot
from common.model_registry import get_model_registry
from ui.components import render_global_header, render_sidebar_footer


def render_topology_traces_page() -> None:
    render_global_header()
    render_sidebar_footer()

    st.markdown(
        """
        <div class="ks-page-hdr">
            <h1 class="ks-page-title">Topology &amp; Traces</h1>
            <span class="ks-admin-tag">Engineering view</span>
        </div>
        """,
        unsafe_allow_html=True,
    )

    # 1. Architecture Topology Graph (Shows Key-Free Execution Agent -> Commit Gateway separation)
    with st.container(border=True):
        st.markdown("#### Service Wiring & Broker Credential Boundary (F-11)")
        expand = st.toggle(
            "Expand Remote A2A Services (`Advisory :8001` & `Execution :8002 -> Deterministic Commit Gateway`)",
            value=True,
        )
        dot_src = build_styled_agent_graph_dot(
            active_nodes=st.session_state.active_graph_nodes,
            active_edges=st.session_state.active_graph_edges,
            expand_silos=expand,
        )
        st.graphviz_chart(dot_src, use_container_width=True)
        st.caption(
            "Verification invariant: Orchestrator and Execution Agent hold zero broker keys and zero direct order tools; "
            "only the Deterministic Commit Gateway holds broker credentials."
        )

    # 2. Governed Model Plane Registry (F-12)
    with st.container(border=True):
        st.markdown("#### Governed Model Plane Registry (F-12)")
        st.caption(
            "All agents use one pinned model through OpenRouter (`allow_fallbacks: false`, `data_collection: deny`). "
            "Swapping a model for any single agent is a registry configuration change, not a code change."
        )
        entries = list(get_model_registry().values())
        st.dataframe(
            pd.DataFrame([e.model_dump() for e in entries])[
                [
                    "agent_display_name",
                    "duty_zone",
                    "model_id",
                    "pinned_version",
                    "provider",
                    "data_policy",
                    "eval_status",
                    "approver",
                    "effective_date",
                ]
            ].rename(
                columns={
                    "agent_display_name": "Agent",
                    "duty_zone": "Duty Zone",
                    "model_id": "Model ID",
                    "pinned_version": "Pinned Version",
                    "provider": "Provider",
                    "data_policy": "Data Policy",
                    "eval_status": "Eval Status",
                    "approver": "Approver",
                    "effective_date": "Effective Date",
                }
            ),
            use_container_width=True,
            hide_index=True,
        )

    # 3. Turn-Level OpenTelemetry Span Waterfall
    with st.container(border=True):
        st.markdown("#### Turn-Level OpenTelemetry Span Waterfall")
        if not st.session_state.turn_traces:
            st.info("Submit an advisory request on Order Desk to capture live ADK & A2A OpenTelemetry spans.")
        else:
            labels = [
                f"{t['timestamp']} — {t['turn_label']} ({len(t['spans'])} spans)"
                for t in st.session_state.turn_traces
            ]
            idx = st.selectbox(
                "Select Turn",
                options=list(range(len(labels))),
                format_func=lambda i: labels[i],
            )
            chosen = st.session_state.turn_traces[idx]
            spans = chosen["spans"]
            if not spans:
                st.caption("No OpenTelemetry spans captured on this turn.")
            else:
                fig = go.Figure()
                y_lbls = [f"{i + 1}. {s['indented_name']}" for i, s in enumerate(spans)]
                fig.add_trace(
                    go.Bar(
                        y=y_lbls,
                        x=[s["duration_ms"] for s in spans],
                        base=[s["start_ms"] for s in spans],
                        orientation="h",
                        marker_color=[
                            "#2FB37A"
                            if "tool" in s["name"].lower()
                            else ("#4C8DFF" if "a2a" in s["name"].lower() else "#64748B")
                            for s in spans
                        ],
                        text=[f"{s['duration_ms']:.1f} ms" for s in spans],
                        textposition="auto",
                    )
                )
                fig.update_layout(
                    height=max(240, 34 * len(spans)),
                    yaxis=dict(autorange="reversed"),
                    xaxis_title="Elapsed Time Within Turn (ms)",
                    margin=dict(l=10, r=20, t=10, b=30),
                    paper_bgcolor="rgba(0,0,0,0)",
                    plot_bgcolor="#121A2B",
                    font_color="#E6EDF7",
                )
                st.plotly_chart(fig, use_container_width=True)
                with st.expander("Inspect Raw Span Attributes (JSON)"):
                    st.json(spans)
