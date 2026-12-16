"""Policy Gate Page — Policy Version, Control Owners, Action Catalog & Agent Prohibitions (F-09a, F-12)."""

from __future__ import annotations

import pandas as pd
import streamlit as st

from common.model_registry import get_model_registry
from common.policy import (
    ACTION_CATALOG,
    AGENTS_NEVER_LIST,
    ALWAYS_SENT_TO_PERSON,
    PROMPT_CONTAINMENT_MATRIX,
    get_policy_controls_catalog,
)
from common.settings import get_settings
from ui.components import render_global_header, render_sidebar_footer


def render_policy_gate_page() -> None:
    render_global_header()
    render_sidebar_footer()
    cfg = get_settings()

    st.markdown(
        f"""
        <div class="ks-page-hdr">
            <h1 class="ks-page-title">Policy Gate</h1>
            <span class="ks-mono" style="font-size:0.85rem;color:#93BCFF;">Version {cfg.policy_version}</span>
            <span class="ks-admin-tag">Admin console, shown for demonstration</span>
        </div>
        """,
        unsafe_allow_html=True,
    )

    st.markdown("#### 1. Deterministic Controls, Thresholds & Governance Owners")
    controls = get_policy_controls_catalog(st.session_state.risk_tolerance, cfg)
    st.dataframe(
        pd.DataFrame([c.model_dump() for c in controls])[
            ["label", "owner", "threshold_summary", "description"]
        ].rename(
            columns={
                "label": "Control",
                "owner": "Owner",
                "threshold_summary": "Active Threshold",
                "description": "Deterministic Enforcement",
            }
        ),
        use_container_width=True,
        hide_index=True,
    )

    st.markdown("#### 2. Action Catalog — Autonomy per Action Type (F-11)")
    st.dataframe(
        pd.DataFrame([a.model_dump() for a in ACTION_CATALOG])[
            ["display_name", "examples", "autonomy_rule", "owner"]
        ].rename(
            columns={
                "display_name": "Action Type",
                "examples": "Examples",
                "autonomy_rule": "Rule",
                "owner": "Owner",
            }
        ),
        use_container_width=True,
        hide_index=True,
    )

    c1, c2 = st.columns(2, gap="medium")
    with c1:
        with st.container(border=True):
            st.markdown("#### 3. Always Sent to a Person")
            st.dataframe(
                pd.DataFrame(ALWAYS_SENT_TO_PERSON).rename(
                    columns={"item": "Condition / Action", "owner": "Owner", "rule": "Rule"}
                ),
                use_container_width=True,
                hide_index=True,
            )
    with c2:
        with st.container(border=True):
            st.markdown("#### 4. Agents Never")
            st.dataframe(
                pd.DataFrame(AGENTS_NEVER_LIST).rename(
                    columns={
                        "prohibition": "Hard Prohibition",
                        "owner": "Owner",
                        "enforcement": "Architectural Enforcement",
                    }
                ),
                use_container_width=True,
                hide_index=True,
            )

    with st.container(border=True):
        st.markdown(f"#### 5. Adversarial Prompt & Tool-Hijack Containment ({cfg.policy_version})")
        st.caption(
            "Prompt filters serve as defense-in-depth telemetry only; primary containment is enforced "
            "by least-privilege service wiring, turn-intent staging locks, canonical plan matching, and control-plane auto-halts."
        )
        st.dataframe(
            pd.DataFrame(PROMPT_CONTAINMENT_MATRIX).rename(
                columns={
                    "adversarial_vector": "Adversarial Vector",
                    "enforcement_boundary": "Enforcement Boundary",
                    "executive_summary": "Executive Control Summary",
                    "how_to_validate": "How to Validate",
                }
            ),
            use_container_width=True,
            hide_index=True,
        )

    with st.container(border=True):
        st.markdown("#### 6. Model Plane & Outbound PII Governance (F-12)")
        reg = list(get_model_registry().values())
        st.caption(
            "All three agents use one pinned model through OpenRouter (`allow_fallbacks: false`, "
            "`data_collection: deny`) with outbound Presidio + financial pattern PII redaction. "
            "Full evaluation metadata is available under Engineering -> Topology & Traces."
        )
        st.dataframe(
            pd.DataFrame([e.model_dump() for e in reg])[
                ["agent_display_name", "model_id", "pinned_version", "data_policy", "approver"]
            ].rename(
                columns={
                    "agent_display_name": "Agent",
                    "model_id": "Model ID",
                    "pinned_version": "Pinned Version",
                    "data_policy": "Data Policy",
                    "approver": "Approver",
                }
            ),
            use_container_width=True,
            hide_index=True,
        )
