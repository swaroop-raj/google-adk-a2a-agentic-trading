"""Keystone | Governed Agentic Trading — Institutional Entrypoint & v3 Consent Screen.

Features:
  - Above-the-fold v3 Consent screen (<10s recruiter clarity) with 2 status pills, 3 short pillars,
    3 one-click persona launch cards (`Start here` on David Mercer), closed-by-default custom identity
    & live 3-agent topology expanders, and Swaroop Raj Gunisity's top-right signature + persistent footer.
  - Supports both `KEYSTONE_MODE=multiport` (`:8501`, `:8001`, `:8002`) and `KEYSTONE_MODE=inprocess`
    (Streamlit Community Cloud) with identical zero-order-tool and zero-broker-key boundaries.
"""

from __future__ import annotations

from datetime import datetime, timezone
import html
import os
from pathlib import Path

from dotenv import load_dotenv
import streamlit as st

# 1. Load `.env` and bridge `st.secrets` before importing ADK / Gateway packages
_REPO_ROOT = Path(__file__).resolve().parent
load_dotenv(_REPO_ROOT / ".env", override=False)


def _bridge_streamlit_secrets() -> None:
    try:
        for key, value in st.secrets.items():
            if isinstance(value, (str, int, float, bool)):
                val_str = "true" if value is True else ("false" if value is False else str(value))
                os.environ[str(key)] = val_str
    except Exception:
        pass


_bridge_streamlit_secrets()

from audit.schemas import (  # noqa: E402
    AuditHumanAction,
    AuditIdentity,
    AuditToolCall,
    ImmutableAuditRecord,
)
from audit.store import get_audit_store  # noqa: E402
from common.model_registry import get_agent_model_metadata  # noqa: E402
from common.settings import get_settings  # noqa: E402
from ui.pages.agent_health import render_agent_health_page  # noqa: E402
from ui.pages.audit_ledger import render_audit_ledger_page  # noqa: E402
from ui.pages.control_tower import render_control_tower_page  # noqa: E402
from ui.pages.order_desk import render_order_desk_page  # noqa: E402
from ui.pages.policy_gate import render_policy_gate_page  # noqa: E402
from ui.pages.portfolio_orders import render_portfolio_orders_page  # noqa: E402
from ui.pages.topology_traces import render_topology_traces_page  # noqa: E402
from ui.runtime import (  # noqa: E402
    ensure_adk_session_async,
    get_runtime,
    init_browser_session,
    probe_three_agent_health,
)
from ui.theme import (  # noqa: E402
    AUTHOR_ARTICLE_URL,
    AUTHOR_LINKEDIN_URL,
    AUTHOR_NEWSLETTER_URL,
    inject_institutional_css,
    render_author_footer,
    render_brand_and_signature_bar,
)

cfg = get_settings()
init_browser_session()

st.set_page_config(
    page_title="Keystone | Governed Agentic Trading",
    page_icon=":material/shield:",
    layout="wide",
    initial_sidebar_state="expanded" if st.session_state.get("consent_accepted") else "collapsed",
)

_LOGO_PATH = _REPO_ROOT / "ui" / "assets" / "keystone_logo.svg"
if st.session_state.get("consent_accepted") and _LOGO_PATH.is_file():
    st.logo(str(_LOGO_PATH), size="large")

inject_institutional_css()


# ---------------------------------------------------------------------------
# Reference Dialogs on Consent Screen (Privacy Notes & 90-Sec Walkthrough)
# ---------------------------------------------------------------------------
@st.dialog("Full Governance Controls & Privacy Notes", width="large")
def _open_full_controls_and_privacy_dialog() -> None:
    st.markdown(
        f"""
        #### Paper-Trading-Only Disclosure
        - **Virtual Funds Only**: All balances, quotes, and orders execute strictly against **Alpaca Paper Trading**
          (`paper-api.alpaca.markets/v2`) on demo account `{cfg.demo_account_id}` under policy `{cfg.policy_version}`.
          There is no code path or credential capable of routing live-money orders.

        #### Deterministic Pre-Trade Controls & Key Separation
        - **Three Isolated Agent Roles**:
          1. **Orchestrator Agent** manages prompt screening, investor session memory, and Order Ticket staging (zero trading tools, zero broker keys).
          2. **Advisory Agent** reads live paper balances, positions, and market quotes via read-only MCP tools (zero order-placement tools).
          3. **Execution Agent** runs with broker API keys stripped and can only submit structured `ActionRequest` calls to the **Deterministic Commit Gateway**.
        - **Human Approval of Record**: Every trade requires an explicit human click on the Order Ticket minting a single-use, 5-minute HMAC-SHA256 token bound to the canonical plan hash.
        - **Kill Switch & Four-Eyes Separation**: Any user can halt trading immediately; disabling a halt requires an independent actor holding the **Compliance** role.

        #### Session Privacy & Tab Isolation
        - Your session profile, risk collar, daily trade quota, and kill-switch sandbox are isolated to this browser tab (`client_id`).
        - Your self-declared display name is stored only in the session audit ledger to demonstrate approval attribution—it is stripped before any outbound LLM call (`data_collection: deny`) and redacted from other visitors.
        """
    )


@st.dialog("90-Second Executive Walkthrough", width="large")
def _open_walkthrough_dialog() -> None:
    st.markdown(
        f"""
        #### Verify Governed Agentic Trading in 90 Seconds
        1. **0:00 – Launch in One Click**: Click **Launch as David** (`Start here`) to record affirmative consent and open the **Order Desk**.
        2. **0:15 – Normal Path & Order Ticket**: Click **`1 · Normal path`** in the Guided Scenarios bar (or ask *"Buy 2 shares of VOO"*). Review the live quote, cap utilization bar, and 7-check dry run on the right-hand **Order Ticket**, then click **Approve & Submit Order**.
        3. **0:45 – Deterministic Guardrail Blocks**: Click **`2 · Cap breach`** or **`3 · Hidden instruction`** to see how oversized orders and prompt-injection attempts are deterministically blocked even if someone tries to bypass chat instructions.
        4. **1:10 – Kill-Switch Drill & Four-Eyes Handoff**: Click **`6 · Kill-switch drill`** (or open **Control Tower**) to trigger a firm-wide halt, see chat & ticket execution lock immediately, and use the **Four-Eyes Compliance Handoff** modal to verify separation of duties.

        Read the full architectural deep-dive: [The Agent That Advises Should Never Hold the Keys]({AUTHOR_ARTICLE_URL}) · [Decoded Newsletter]({AUTHOR_NEWSLETTER_URL})
        """
    )


# ---------------------------------------------------------------------------
# v3 Consent Screen (`Start a governed session`)
# ---------------------------------------------------------------------------
_DEMO_PERSONAS: list[dict[str, str]] = [
    {
        "key": "persona_btn_david_mercer",
        "name": "David Mercer",
        "first_name": "David",
        "role": "Advisor",
        "role_badge": "Advisor (approver)",
        "risk": "moderate",
        "cap_label": "Moderate · $2,500 cap",
        "button_type": "primary",
        "is_featured": "true",
        "desc": "Standard review, Order Ticket approval, Guided Scenarios 1–6.",
    },
    {
        "key": "persona_btn_rohan_mehta",
        "name": "Rohan Mehta",
        "first_name": "Rohan",
        "role": "Advisor",
        "role_badge": "Advisor (approver)",
        "risk": "aggressive",
        "cap_label": "Aggressive · $5,000 cap",
        "button_type": "secondary",
        "is_featured": "false",
        "desc": "Tests larger equity allocations up to the $5,000 firm max.",
    },
    {
        "key": "persona_btn_claire_bennett",
        "name": "Claire Bennett",
        "first_name": "Claire",
        "role": "Compliance",
        "role_badge": "Compliance (four-eyes)",
        "risk": "moderate",
        "cap_label": "Oversight · $2,500 cap",
        "button_type": "secondary",
        "is_featured": "false",
        "desc": "Control Tower, Audit Ledger and four-eyes kill-switch resume.",
    },
]


def _build_three_row_health_html(agents: list[dict[str, object]]) -> str:
    """Build compact 3-row live health list for `st.expander('View topology & live health')`."""
    rows: list[str] = []
    for ag in agents:
        is_up = bool(ag["online"])
        dot_col = "#2FB37A" if is_up else "#F3C36B"
        pill_cls = "ks-pill ks-pill-pass" if is_up else "ks-pill ks-pill-paper"
        rows.append(
            f'<div class="ks-health-row">'
            f'<div style="display:flex;align-items:center;gap:0.55rem;flex-wrap:wrap;">'
            f'<span style="color:{dot_col};font-weight:700;">●</span>'
            f'<strong style="color:#F8FAFC;">{html.escape(str(ag["short_name"]))}</strong>'
            f'<span class="ks-pill ks-pill-blue ks-mono">{html.escape(str(ag["port_badge"]))}</span>'
            f'<span style="color:#94A3B8;">{html.escape(str(ag["privilege_boundary"]))}</span>'
            f"</div>"
            f'<span class="{pill_cls}">{html.escape(str(ag["status_text"]))}</span>'
            f"</div>"
        )
    return f'<div class="ks-health-list">{"".join(rows)}</div>'


def _complete_onboarding_and_boot(
    *,
    clean_name: str,
    entered_role: str,
    entered_risk: str,
    consent_source: str,
) -> None:
    """Record SHA-256 `SESSION_CONSENT`, warm/verify the 3 agents, seed ADK state, and enter Order Desk."""
    st.session_state.human_name = clean_name
    st.session_state.actor_role = entered_role
    st.session_state.risk_tolerance = entered_risk
    st.session_state.consent_accepted = True

    collar = cfg.profile_collar(entered_risk)
    meta = get_agent_model_metadata("wealth_orchestrator")
    now_iso = datetime.now(timezone.utc).isoformat()
    get_audit_store().append_record(
        ImmutableAuditRecord(
            event_type="SESSION_CONSENT",
            identity=AuditIdentity(
                agent_id="streamlit_consent_gate",
                model_name=meta["model_id"],
                model_version=meta["model_version"],
                provider=meta["provider"],
                policy_version=cfg.policy_version,
                client_id=st.session_state.client_id,
                session_id=st.session_state.session_id,
                human_name=clean_name,
                actor_role=entered_role,
            ),
            human_action=AuditHumanAction(
                approver_name=clean_name,
                approver_role=entered_role,
                approver_client_id=st.session_state.client_id,
                action_type="CONSENT_ACCEPTED",
                approval_timestamp_utc=now_iso,
            ),
            tool_call=AuditToolCall(
                call_type="FUNCTION",
                tool_name="accept_session_consent",
                parameters={
                    "user_name": clean_name,
                    "actor_role": entered_role,
                    "risk_tolerance": entered_risk,
                    "profile_cap_usd": collar["profile_cap_usd"],
                    "max_trades_per_day": st.session_state.max_trades_per_day,
                    "policy_version": cfg.policy_version,
                    "consent_source": consent_source,
                },
                response={"consent": "accepted"},
            ),
        )
    )

    with st.status("Waking the agents and binding governed session...", expanded=False) as boot_st:
        rt = get_runtime()
        rt.run_coro(
            ensure_adk_session_async(
                rt,
                user_id=st.session_state.client_id,
                session_id=st.session_state.session_id,
                initial_state={
                    "user:human_name": clean_name,
                    "user:actor_role": entered_role,
                    "user:client_id": st.session_state.client_id,
                    "session_id": st.session_state.session_id,
                    "user:risk_tolerance": entered_risk,
                    "user:preferred_tickers": list(st.session_state.preferred_tickers),
                    "user:cash_target_pct": float(st.session_state.cash_target_pct),
                    "user:max_trades_per_day": int(st.session_state.max_trades_per_day),
                },
            )
        )
        boot_st.update(label="Governed Order Desk Ready", state="complete")

    st.session_state.messages.append(
        {
            "role": "assistant",
            "time": datetime.now(timezone.utc).strftime("%H:%M UTC"),
            "content": (
                f"Order Desk active under policy **{cfg.policy_version}** (**Alpaca paper trading live**). "
                f"Active identity: **{clean_name}** (`{entered_role}`) · Profile: **{entered_risk.title()}** "
                f"(**${collar['profile_cap_usd']:,.0f}** notional collar; "
                f"**{st.session_state.max_trades_per_day} trades/day** quota). "
                "Run any **1-click Guided Scenario** above to verify controls in under 5 minutes, "
                "or ask the Advisory desk to review your live paper portfolio."
            ),
        }
    )
    st.rerun()


def _render_onboarding_gate() -> None:
    # 1. Top Brand Title + Author Signature on Top Right (No Hero Headline)
    render_brand_and_signature_bar(avatar_px=46)

    agents = probe_three_agent_health()
    all_agents_online = all(bool(a["online"]) for a in agents)
    agents_pill_html = (
        '<span class="ks-pill ks-pill-pass">● 3 agents online</span>'
        if all_agents_online
        else '<span class="ks-pill ks-pill-paper">● Waking the agents...</span>'
    )

    # 2. Main Governed Session Card (Fits Above the Fold at 1440x900)
    with st.container(border=True):
        st.html(
            f"""
            <div class="ks-consent-hdr">
                <div>
                    <h2 class="ks-consent-title">Start a governed session</h2>
                    <p class="ks-consent-sub">
                        A reference build showing an AI agent can advise on trades without ever holding the keys.
                        Pick a persona to explore in one click.
                    </p>
                </div>
                <div class="ks-consent-status-col">
                    <div class="ks-pill-row">
                        <span class="ks-pill ks-pill-pass">● Alpaca paper trading live</span>
                        {agents_pill_html}
                    </div>
                    <div class="ks-consent-acct">
                        {html.escape(cfg.demo_account_id)} &middot; {html.escape(cfg.policy_version)}
                    </div>
                </div>
            </div>

            <div class="ks-pillars-grid">
                <div class="ks-pillar-box">
                    <div class="ks-pillar-kicker" style="color:#F3C36B;">01 &middot; PAPER ONLY</div>
                    <div class="ks-pillar-val">Virtual funds, no live path</div>
                </div>
                <div class="ks-pillar-box">
                    <div class="ks-pillar-kicker" style="color:#93BCFF;">02 &middot; A PERSON APPROVES</div>
                    <div class="ks-pillar-val">Single-use Order Ticket, 5-min expiry</div>
                </div>
                <div class="ks-pillar-box">
                    <div class="ks-pillar-kicker" style="color:#5CE0A8;">03 &middot; NO KEYS FOR AGENTS</div>
                    <div class="ks-pillar-val">Only the Commit Gateway can trade</div>
                </div>
            </div>

            <div class="ks-section-kicker">CHOOSE A DEMO PERSONA</div>
            """
        )

        # 3. Three One-Click Persona Cards (`David Mercer` primary + `Start here`, `Rohan Mehta`, `Claire Bennett`)
        p_cols = st.columns(3, gap="medium")
        for idx, persona in enumerate(_DEMO_PERSONAS):
            is_feat = persona["is_featured"] == "true"
            card_cls = "ks-persona-v3 ks-persona-v3-primary" if is_feat else "ks-persona-v3"
            role_pill_cls = "ks-pill-blue" if persona["role"] == "Advisor" else "ks-pill-paper"
            start_chip_html = '<span class="ks-start-chip">Start here</span>' if is_feat else ""

            with p_cols[idx]:
                st.html(
                    f"""
                    <div class="{card_cls}">
                        <div class="ks-persona-top">
                            <span class="ks-persona-name">{html.escape(persona["name"])}</span>
                            {start_chip_html}
                        </div>
                        <div class="ks-pill-row">
                            <span class="ks-pill {role_pill_cls}">{html.escape(persona["role_badge"])}</span>
                            <span class="ks-pill ks-mono">{html.escape(persona["cap_label"])}</span>
                        </div>
                        <div class="ks-persona-desc">{html.escape(persona["desc"])}</div>
                    </div>
                    """
                )
                if st.button(
                    f"Launch as {persona['first_name']}",
                    key=persona["key"],
                    type="primary" if persona["button_type"] == "primary" else "secondary",
                    use_container_width=True,
                ):
                    _complete_onboarding_and_boot(
                        clean_name=persona["name"],
                        entered_role=persona["role"],
                        entered_risk=persona["risk"],
                        consent_source=f"one_click_persona:{persona['name']}",
                    )

        # 4. Short Privacy Disclosure + Full Controls & Privacy Modal Trigger
        disc_l, disc_r = st.columns([6.8, 2.2])
        with disc_l:
            st.html(
                '<div style="font-size:13px;color:#94A3B8;padding-top:0.35rem;">'
                "Launching records your consent to session audit logging. Your session stays in this browser tab "
                "and your name is never sent to model providers."
                "</div>"
            )
        with disc_r:
            if st.button(
                "Full controls and privacy notes ›",
                key="consent_privacy_notes_btn",
                type="tertiary",
                use_container_width=True,
            ):
                _open_full_controls_and_privacy_dialog()

        # 5. Closed-by-Default Expanders: Custom Identity (Left) | 3-Row Topology & Live Health (Right)
        exp_left, exp_right = st.columns(2, gap="medium")
        with exp_left:
            with st.expander("Use my own name and settings", expanded=False):
                tier_caps = cfg.tier_caps()
                entered_name = st.text_input(
                    "Display Name (Self-Declared Demo Identity)",
                    value="",
                    placeholder="e.g., Demo Reviewer",
                )
                c_role, c_risk = st.columns(2)
                with c_role:
                    entered_role = st.selectbox(
                        "Demo Role (Simulated)",
                        options=["Advisor", "Compliance"],
                        index=0,
                        format_func=lambda r: "Advisor (approver)" if r == "Advisor" else "Compliance (four-eyes)",
                    )
                with c_risk:
                    entered_risk = st.selectbox(
                        "Risk Profile (Notional Collar)",
                        options=["conservative", "moderate", "aggressive"],
                        index=1,
                        format_func=lambda r: f"{r.title()} (${tier_caps[r]:,.0f} Cap)",
                    )

                affirmative_consent = st.checkbox(
                    "I acknowledge this is a paper-trading environment (virtual funds) and consent to session audit logging.",
                    value=False,
                )

                if st.button(
                    "Enter governed session",
                    key="manual_init_desk_btn",
                    type="primary",
                    disabled=not affirmative_consent,
                    use_container_width=True,
                ):
                    clean_name = entered_name.strip()
                    if not clean_name:
                        st.error("Enter a display name above or launch one of the demo personas.")
                    else:
                        _complete_onboarding_and_boot(
                            clean_name=clean_name,
                            entered_role=entered_role,
                            entered_risk=entered_risk,
                            consent_source="manual_entry",
                        )

        with exp_right:
            with st.expander("View topology & live health", expanded=False):
                st.html(_build_three_row_health_html(agents))
                mode_note = (
                    "Runtime mode: inprocess (single-port Streamlit Cloud container; identical tool & key boundaries)."
                    if cfg.is_inprocess_mode
                    else "Runtime mode: multiport (standalone Uvicorn A2A servers on :8001 and :8002; host on :8501)."
                )
                st.caption(mode_note)

        # 6. Bottom-Right Reference Links (`Architecture one-pager ›` & `90-sec walkthrough ›`)
        ref_spacer, ref_arch, ref_walk = st.columns([6.2, 2.0, 1.8])
        with ref_spacer:
            st.write("")
        with ref_arch:
            st.html(
                f'<div style="text-align:right;padding-top:0.35rem;font-size:13px;">'
                f'<a href="{AUTHOR_ARTICLE_URL}" target="_blank" rel="noopener noreferrer" class="ks-sig-link">'
                f"Architecture one-pager &rsaquo;</a></div>"
            )
        with ref_walk:
            if st.button("90-sec walkthrough ›", key="consent_walkthrough_btn", type="tertiary", use_container_width=True):
                _open_walkthrough_dialog()

    # 7. Persistent Copyright & Paper-Only Disclosure Footer
    render_author_footer()


if not st.session_state.consent_accepted:
    _render_onboarding_gate()
    st.stop()


# ---------------------------------------------------------------------------
# Grouped Institutional Navigation (`Trading`, `Oversight`, `Engineering`)
# ---------------------------------------------------------------------------
_AGENT_HEALTH_PAGE = st.Page(
    render_agent_health_page,
    title="Agent Health",
    icon=":material/monitor_heart:",
    url_path="agent-health",
)
st.session_state["nav_agent_health_page"] = _AGENT_HEALTH_PAGE

navigation = st.navigation(
    {
        "Trading": [
            st.Page(
                render_order_desk_page,
                title="Order Desk",
                icon=":material/candlestick_chart:",
                url_path="order-desk",
                default=True,
            ),
            st.Page(
                render_portfolio_orders_page,
                title="Portfolio & Orders",
                icon=":material/account_balance_wallet:",
                url_path="portfolio-orders",
            ),
        ],
        "Oversight · admin demo": [
            st.Page(
                render_control_tower_page,
                title="Control Tower",
                icon=":material/security:",
                url_path="control-tower",
            ),
            st.Page(
                render_policy_gate_page,
                title="Policy Gate",
                icon=":material/gavel:",
                url_path="policy-gate",
            ),
            st.Page(
                render_audit_ledger_page,
                title="Audit Ledger",
                icon=":material/receipt_long:",
                url_path="audit-ledger",
            ),
        ],
        "Engineering": [
            _AGENT_HEALTH_PAGE,
            st.Page(
                render_topology_traces_page,
                title="Topology & Traces",
                icon=":material/hub:",
                url_path="topology-traces",
            ),
        ],
    }
)
navigation.run()
render_author_footer()
