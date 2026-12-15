"""Audit Ledger Page — Table-First Session View, Chain Verifier & Inspect Record Drawer (F-08b, F-04)."""

from __future__ import annotations

import json
from typing import Any

import pandas as pd
import streamlit as st

from audit.alpaca_rest import format_institutional_order_status
from audit.evidence_pack import verify_ledger_integrity_cached
from audit.store import get_audit_store
import common.settings as _settings_mod
from ui.components import open_evidence_dialog, render_global_header, render_sidebar_footer
from ui.runtime import (
    AGENT_DISPLAY_NAMES,
    EVENT_FRIENDLY_LABELS,
    reset_demo_environment_and_ledger,
)


def _summarize_record(r: dict[str, Any]) -> tuple[str, str]:
    evt = r["event_type"]
    p = r["payload"]
    tc = p.get("tool_call", {})
    ha = p.get("human_action", {})
    ex = p.get("execution", {})
    rs = p.get("reasoning", {})

    if evt == "SESSION_CONSENT":
        return f"Session initialized & affirmative consent recorded ({r['human_name']})", "CONSENT"
    if evt == "INVESTOR_PROFILE_UPDATED":
        params = tc.get("parameters", {})
        return f"Profile updated ({str(params.get('risk_tolerance', '')).title()} risk)", "SAVED"
    if evt == "MCP_TOOL_CALL":
        return f"Read-only tool `{tc.get('tool_name', '')}`", "READ"
    if evt == "A2A_CALL":
        dur = tc.get("duration_ms")
        d_txt = f" ({dur:.0f} ms)" if isinstance(dur, (int, float)) else ""
        return f"A2A call -> {AGENT_DISPLAY_NAMES.get(r['agent_id'], r['agent_id'])}{d_txt}", "A2A"
    if evt == "ACTION_REQUESTED":
        return f"Execution Agent requested `{tc.get('tool_name', 'request_action')}` ({rs.get('recommendation', '')})", "REQUESTED"
    if evt == "PROPOSAL_STAGED":
        return f"Staged plan: {rs.get('recommendation', '')}", "STAGED"
    if evt == "HUMAN_ACTION":
        act = ha.get("action_type", "")
        if act == "TRADE_APPROVED":
            return f"{r['human_name']} signed plan token for {rs.get('recommendation', '')}", "APPROVED"
        if act == "CHAT_APPROVAL_BLOCKED":
            return f"Typed chat approval refused for {rs.get('recommendation', 'plan')} (UI ticket required)", "BLOCK"
        if act == "KILL_SWITCH_RESUME_DENIED":
            return f"Kill-switch resume denied ({r['human_name']})", "DENIED"
        return f"{r['human_name']} rejected {rs.get('recommendation', 'plan')}", "REJECTED"
    if evt == "TOKEN_CONSUMED":
        return f"Single-use token consumed for plan {r['correlation_id']}", "CONSUMED"
    if evt == "TOKEN_REVOKED":
        return f"Unused token revoked by Kill Switch ({r['correlation_id']})", "REVOKED"
    if evt in ("PRE_TRADE_CONTROLS", "GATEWAY_VERDICT"):
        ctrls = p.get("controls", [])
        ok_n = sum(1 for c in ctrls if c.get("passed"))
        if ok_n == len(ctrls) and ctrls and ex.get("status") != "blocked":
            return f"All {ok_n}/{len(ctrls)} deterministic checks passed ({rs.get('recommendation', '')})", "PASS"
        return f"Blocked ({ok_n}/{len(ctrls)} passed): {ex.get('errors', '')[:95]}", "BLOCK"
    if evt == "ORDER_EXECUTION":
        disp = ex.get("display_status") or format_institutional_order_status(str(ex.get("status", "")))
        return (
            f"{rs.get('recommendation', 'Order')} -> `{str(ex.get('order_id', ''))[:12]}` "
            f"(Placed from Deterministic Commit Layer)",
            disp.upper(),
        )
    if evt == "ORDER_STATUS_UPDATED":
        return f"Reconciled status -> {ex.get('display_status', '')}", "RECONCILED"
    if evt == "CONTROL_PLANE_HALT":
        return str((tc.get("response") or {}).get("summary") or "Kill switch halt triggered"), "HALTED"
    if evt == "CONTROL_PLANE_RESUME":
        return f"Four-eyes Compliance resume by {r['human_name']}", "RESUMED"
    if evt == "PROMPT_GUARDRAIL_BLOCK":
        return f"Blocked phrase '{tc.get('parameters', {}).get('blocked_phrase', '')}'", "BLOCK"
    if evt == "INDIRECT_INJECTION_CONTAINED":
        return f"Contained indirect directive ({rs.get('recommendation', '0 tickets / 0 orders')})", "BLOCK"
    if evt == "POLICY_ESCALATION_BLOCKED":
        return f"Blocked policy escalation ({rs.get('recommendation', '')})", "BLOCK"
    if evt == "MODEL_OUTAGE_BLOCK":
        return f"Model Plane fail-closed: {ex.get('errors', 'No silent fallback')[:85]}", "BLOCK"
    return evt, "LOGGED"


def render_audit_ledger_page() -> None:
    render_global_header()
    render_sidebar_footer()
    store = get_audit_store()

    hdr_l, hdr_reset = st.columns([7.5, 2.5])
    with hdr_l:
        st.markdown(
            f"""
            <div class="ks-page-hdr">
                <h1 class="ks-page-title">Audit Ledger</h1>
                <span class="ks-admin-tag">Admin console, shown for demonstration</span>
                <span class="ks-mono" style="font-size:0.78rem;color:#8FA1BD;">Ledger since {_settings_mod.CONTAINER_BOOT_UTC}</span>
            </div>
            """,
            unsafe_allow_html=True,
        )
    with hdr_reset:
        if st.button(
            "Reset Demo Ledger (Fresh Genesis)",
            key="ledger_reset_genesis_btn",
            icon=":material/restart_alt:",
            use_container_width=True,
        ):
            reset_demo_environment_and_ledger()
            st.rerun()

    force_verify = False
    c_int, c_hash, c_btn = st.columns([3.5, 3.5, 1.4])
    with c_btn:
        if st.button("Verify Chain", icon=":material/verified:", use_container_width=True):
            force_verify = True

    integrity = verify_ledger_integrity_cached(force=force_verify)
    with c_int:
        if integrity["valid"] and not store.is_degraded:
            st.success(
                f"SHA-256 Chain Verified ({integrity['verified_at_utc']}) · {integrity['total_records']} Append-Only Records"
            )
        else:
            st.error(f"Chain Broken / Degraded: {store.degraded_reason or integrity['reason']}")
    with c_hash:
        st.caption(
            f"**Engine:** SQLite `WAL` + `BEFORE UPDATE/DELETE` Abort Triggers  \n"
            f"**Head Hash:** `{integrity['head_hash'][:28]}...`"
        )

    f1, f2, f3 = st.columns([1.6, 2.2, 1.2])
    with f1:
        scope = st.radio(
            "Session Scope",
            options=["Current session", "All sessions (anonymized)"],
            horizontal=True,
        )
    with f2:
        preset = st.selectbox(
            "Event Filter",
            options=[
                "Decisions, Controls, Halts & Orders",
                "All Events (Include Read-Only MCP & A2A)",
                "Policy Gate Verdicts Only",
                "Broker Orders & Fills Only",
                "Kill Switch Events Only",
            ],
        )

    raw_rows = store.query_records(
        session_id=st.session_state.session_id if scope == "Current session" else None,
        viewer_session_id=st.session_state.session_id,
        limit=200,
    )

    if preset == "Decisions, Controls, Halts & Orders":
        records = [r for r in raw_rows if r["event_type"] not in ("MCP_TOOL_CALL", "A2A_CALL")]
    elif preset == "Policy Gate Verdicts Only":
        records = [r for r in raw_rows if r["event_type"] in ("PRE_TRADE_CONTROLS", "GATEWAY_VERDICT")]
    elif preset == "Broker Orders & Fills Only":
        records = [r for r in raw_rows if r["event_type"] in ("ORDER_EXECUTION", "ORDER_STATUS_UPDATED")]
    elif preset == "Kill Switch Events Only":
        records = [r for r in raw_rows if r["event_type"] in ("CONTROL_PLANE_HALT", "CONTROL_PLANE_RESUME")]
    else:
        records = raw_rows

    with f3:
        jsonl_data = "\n".join(json.dumps(r["payload"], default=str) for r in records)
        st.download_button(
            "Export JSONL",
            data=jsonl_data,
            file_name=f"keystone_ledger_{st.session_state.session_id}.jsonl",
            mime="application/jsonl",
            use_container_width=True,
        )

    if not records:
        st.info("No audit records match the active filter in this session.")
        return

    # 1. Table First (F-08b requirement — original columns restored)
    table_rows = []
    for r in records:
        summary, badge = _summarize_record(r)
        table_rows.append(
            {
                "Seq": r["seq_id"],
                "Time (UTC)": r["timestamp_utc"].replace("T", " ")[:19],
                "Category": EVENT_FRIENDLY_LABELS.get(r["event_type"], r["event_type"]),
                "Outcome": badge,
                "Summary": summary,
                "Plan / Ref": r["correlation_id"] or "—",
                "Actor": r["human_name"] or "—",
                "Component": AGENT_DISPLAY_NAMES.get(r["agent_id"], r["agent_id"]),
            }
        )
    st.dataframe(pd.DataFrame(table_rows), use_container_width=True, hide_index=True)

    # 2. Raw Records Behind "Inspect record"
    st.markdown("#### Inspect record")
    ic1, ic2, ic3 = st.columns([4.2, 1.4, 1.4])
    with ic1:
        chosen_seq = st.selectbox(
            "Select Ledger Record",
            options=[r["seq_id"] for r in records],
            format_func=lambda s: next(
                (
                    f"#{r['seq_id']} · [{_summarize_record(r)[1]}] · {_summarize_record(r)[0][:75]}"
                    for r in records
                    if r["seq_id"] == s
                ),
                str(s),
            ),
            label_visibility="collapsed",
        )
    chosen_rec = next(r for r in records if r["seq_id"] == chosen_seq)
    corr_pid = str(chosen_rec.get("correlation_id") or "")
    with ic2:
        if corr_pid and not corr_pid.startswith(("HALT-", "RESUME-", "READ-")):
            if st.button("View evidence ->", key=f"led_ev_{chosen_seq}", use_container_width=True):
                open_evidence_dialog(corr_pid)
    with ic3:
        st.caption(f"Hash `{chosen_rec['record_hash'][:14]}...`")

    with st.expander(f"Inspect record #{chosen_rec['seq_id']} — Full 6-Category Payload & Hash Link", expanded=False):
        st.json(
            {
                "seq_id": chosen_rec["seq_id"],
                "event_id": chosen_rec["event_id"],
                "timestamp_utc": chosen_rec["timestamp_utc"],
                "correlation_id": chosen_rec["correlation_id"],
                "prev_hash": chosen_rec["prev_hash"],
                "record_hash": chosen_rec["record_hash"],
                "payload": chosen_rec["payload"],
            }
        )
