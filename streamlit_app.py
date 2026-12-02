"""Public Portfolio Streamlit Application — Siloed Google ADK + A2A + Alpaca Paper Trading.

Features:
  - `streamlit.io` (Streamlit Community Cloud) ready: bridges `st.secrets` -> `os.environ`
    and auto-supervises loopback A2A micro-silos (`127.0.0.1:8001` & `127.0.0.1:8002`).
  - Session-Start Consent Gate with named Human Investor / Approver Identity.
  - 5 Interactive Tabs:
      1. Wealth Advisor Chat (with inline Human Approval Workflow card)
      2. Live Alpaca Portfolio Dashboard (Direct Alpaca REST v2 — ZERO LLM calls)
      3. Deterministic Pre-Trade Controls ($5,000 single cap, 12-ticker scope, restricted list, daily limit)
      4. Live ADK Agent Graph & Turn-Level OpenTelemetry Waterfall Traces
      5. Immutable Audit Trail Explorer (SQLite WAL + SHA-256 Hash Chain Verifier + CSV/JSONL export)
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any
import uuid

from dotenv import load_dotenv
import httpx
import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import streamlit as st

# ---------------------------------------------------------------------------
# 1. Load `.env` & Bridge `st.secrets` -> `os.environ` (Required for streamlit.io)
# ---------------------------------------------------------------------------
_REPO_ROOT = Path(__file__).resolve().parent
load_dotenv(_REPO_ROOT / ".env", override=False)


def _bridge_streamlit_secrets() -> None:
    """Copy scalar keys from `st.secrets` into `os.environ` before importing ADK agents."""
    try:
        for key, value in st.secrets.items():
            if isinstance(value, (str, int, float, bool)):
                val_str = "true" if value is True else ("false" if value is False else str(value))
                os.environ[str(key)] = val_str
    except Exception:
        # Local runs without `.streamlit/secrets.toml` safely use `.env`
        pass


_bridge_streamlit_secrets()

st.set_page_config(
    page_title="Agentic Wealth Advisor | Google ADK + A2A + Alpaca",
    page_icon="📈",
    layout="wide",
    initial_sidebar_state="expanded",
)

# Now safe to import ADK & Audit modules with environment populated
from google.adk.memory import InMemoryMemoryService  # noqa: E402
from google.adk.runners import Runner  # noqa: E402
from google.adk.sessions import InMemorySessionService  # noqa: E402
from google.genai import types  # noqa: E402

from audit.alpaca_rest import fetch_live_alpaca_dashboard  # noqa: E402
from audit.approval import sign_human_approval  # noqa: E402
from audit.otel_tracing import (  # noqa: E402
    build_styled_agent_graph_dot,
    collect_new_turn_spans,
    ensure_otel_exporter,
    snapshot_span_count,
)
from audit.schemas import (  # noqa: E402
    AuditHumanAction,
    AuditIdentity,
    AuditReasoning,
    AuditToolCall,
    ImmutableAuditRecord,
)
from audit.store import get_audit_store  # noqa: E402
from trade_silo_agent.callbacks import get_pre_trade_control_settings  # noqa: E402
from wealth_orchestrator.agent import root_agent  # noqa: E402


# ---------------------------------------------------------------------------
# 2. Persistent Async Loop + Loopback A2A Micro-Silo Supervisor (`@st.cache_resource`)
# ---------------------------------------------------------------------------
def _is_a2a_healthy(card_url: str, timeout: float = 1.5) -> bool:
    try:
        resp = httpx.get(card_url, timeout=timeout)
        return resp.status_code == 200
    except Exception:
        return False


class _ADKRuntimeManager:
    """Holds a persistent background asyncio loop, ADK Runner, and loopback A2A subprocesses."""

    def __init__(self) -> None:
        ensure_otel_exporter()
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()

        self.subprocesses: list[subprocess.Popen[Any]] = []
        self._ensure_loopback_silos()

        self.session_service = InMemorySessionService()
        self.memory_service = InMemoryMemoryService()
        self.runner = Runner(
            app_name="wealth_orchestrator",
            agent=root_agent,
            session_service=self.session_service,
            memory_service=self.memory_service,
        )

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def run_coro(self, coro: Any, timeout: float = 180.0) -> Any:
        future = asyncio.run_coroutine_threadsafe(coro, self.loop)
        return future.result(timeout=timeout)

    def _ensure_loopback_silos(self) -> None:
        adv_url = os.getenv(
            "ADVISORY_A2A_CARD_URL",
            "http://127.0.0.1:8001/.well-known/agent-card.json",
        )
        exec_url = os.getenv(
            "EXECUTION_A2A_CARD_URL",
            "http://127.0.0.1:8002/.well-known/agent-card.json",
        )

        silo_specs = [
            ("127.0.0.1:8001", adv_url, "allocation_silo_agent.a2a_server:a2a_app", "8001"),
            ("127.0.0.1:8002", exec_url, "trade_silo_agent.a2a_server:a2a_app", "8002"),
        ]
        spawned_urls: list[str] = []
        env = dict(os.environ)

        for host_marker, card_url, app_target, port in silo_specs:
            if host_marker in card_url and not _is_a2a_healthy(card_url):
                proc = subprocess.Popen(
                    [
                        sys.executable,
                        "-m",
                        "uvicorn",
                        app_target,
                        "--host",
                        "127.0.0.1",
                        "--port",
                        port,
                    ],
                    cwd=str(_REPO_ROOT),
                    env=env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                self.subprocesses.append(proc)
                spawned_urls.append(card_url)

        if spawned_urls:
            deadline = time.time() + 18.0
            while time.time() < deadline:
                if all(_is_a2a_healthy(u) for u in spawned_urls):
                    break
                time.sleep(0.5)


@st.cache_resource(show_spinner="Initializing Google ADK Orchestrator & A2A Micro-Silos...")
def get_runtime() -> _ADKRuntimeManager:
    return _ADKRuntimeManager()


# ---------------------------------------------------------------------------
# 3. Session State Initialization & ADK Turn Execution Helper
# ---------------------------------------------------------------------------
def _active_model_label() -> str:
    m = os.getenv("ADK_MODEL", "openrouter/openai/gpt-4.1").strip()
    if (
        os.getenv("OPENROUTER_API_KEY", "").strip()
        and not os.getenv("OPENROUTER_API_KEY", "").startswith("PASTE_")
        and not m.startswith("openrouter/")
    ):
        return f"openrouter/{m}"
    return m


def _init_browser_session() -> None:
    if "client_id" not in st.session_state:
        st.session_state.client_id = f"CLI-{uuid.uuid4().hex[:8].upper()}"
    if "session_id" not in st.session_state:
        st.session_state.session_id = f"SES-{uuid.uuid4().hex[:8].upper()}"
    if "consent_accepted" not in st.session_state:
        st.session_state.consent_accepted = False
    if "human_name" not in st.session_state:
        st.session_state.human_name = ""
    if "messages" not in st.session_state:
        st.session_state.messages = []
    if "turn_traces" not in st.session_state:
        st.session_state.turn_traces = []
    if "active_graph_nodes" not in st.session_state:
        st.session_state.active_graph_nodes = {"wealth_orchestrator"}
    if "active_graph_edges" not in st.session_state:
        st.session_state.active_graph_edges = set()
    if "risk_tolerance" not in st.session_state:
        st.session_state.risk_tolerance = "moderate"
    if "preferred_tickers" not in st.session_state:
        st.session_state.preferred_tickers = ["VOO", "QQQ", "AAPL", "MSFT", "NVDA"]
    if "cash_target_pct" not in st.session_state:
        st.session_state.cash_target_pct = 20
    if "max_trades_per_day" not in st.session_state:
        st.session_state.max_trades_per_day = int(
            os.getenv("DEFAULT_MAX_TRADES_PER_DAY", "5")
        )
    if "alpaca_dashboard_cache" not in st.session_state:
        st.session_state.alpaca_dashboard_cache = None


_init_browser_session()


async def _ensure_adk_session_async(
    rt: _ADKRuntimeManager,
    *,
    user_id: str,
    session_id: str,
    initial_state: dict[str, Any],
) -> Any:
    existing = await rt.session_service.get_session(
        app_name="wealth_orchestrator",
        user_id=user_id,
        session_id=session_id,
    )
    if existing is not None:
        return existing
    return await rt.session_service.create_session(
        app_name="wealth_orchestrator",
        user_id=user_id,
        session_id=session_id,
        state=initial_state,
    )


async def _run_agent_turn_async(
    rt: _ADKRuntimeManager,
    *,
    user_id: str,
    session_id: str,
    prompt_text: str,
    state_delta: dict[str, Any],
) -> dict[str, Any]:
    await _ensure_adk_session_async(
        rt,
        user_id=user_id,
        session_id=session_id,
        initial_state=state_delta,
    )

    msg = types.Content(role="user", parts=[types.Part.from_text(text=prompt_text)])
    reply_chunks: list[str] = []
    invoked_tools: list[str] = []
    invoked_agents: set[str] = {"wealth_orchestrator"}
    edges: set[tuple[str, str]] = set()

    async for event in rt.runner.run_async(
        user_id=user_id,
        session_id=session_id,
        new_message=msg,
        state_delta=state_delta,
    ):
        author = getattr(event, "author", "") or "wealth_orchestrator"
        if author != "user":
            invoked_agents.add(author)
            if author in ("allocation_silo_agent", "trade_silo_agent"):
                edges.add(("wealth_orchestrator", author))

        for fc in event.get_function_calls():
            fname = fc.name or ""
            if fname == "transfer_to_agent":
                target = str((fc.args or {}).get("agent_name", ""))
                if target:
                    invoked_agents.add(target)
                    edges.add(("wealth_orchestrator", target))
            elif fname:
                invoked_tools.append(fname)
                invoked_agents.add(fname)
                edges.add(("wealth_orchestrator", fname))

        if event.is_final_response() and event.content and event.content.parts:
            for part in event.content.parts:
                if part.text:
                    reply_chunks.append(part.text)

    updated_session = await rt.session_service.get_session(
        app_name="wealth_orchestrator",
        user_id=user_id,
        session_id=session_id,
    )
    final_state = dict(updated_session.state) if updated_session else {}

    if "allocation_silo_agent" in invoked_agents:
        invoked_agents.update(
            {
                "portfolio_reader",
                "quote_and_allocation_advisor",
                "mcp_readonly_portfolio",
                "mcp_readonly_quotes",
            }
        )
        edges.update(
            {
                ("allocation_silo_agent", "portfolio_reader"),
                ("portfolio_reader", "quote_and_allocation_advisor"),
                ("portfolio_reader", "mcp_readonly_portfolio"),
                ("quote_and_allocation_advisor", "mcp_readonly_quotes"),
            }
        )
    if "trade_silo_agent" in invoked_agents:
        invoked_agents.update({"pre_trade_controls", "mcp_place_stock_order"})
        edges.update(
            {
                ("trade_silo_agent", "pre_trade_controls"),
                ("pre_trade_controls", "mcp_place_stock_order"),
            }
        )

    return {
        "reply": "\n\n".join(c.strip() for c in reply_chunks if c.strip())
        or "Completed processing request.",
        "invoked_tools": invoked_tools,
        "active_nodes": invoked_agents,
        "active_edges": edges,
        "state": final_state,
    }


def execute_chat_turn(prompt_text: str, extra_state_delta: dict[str, Any] | None = None) -> None:
    """Run one conversational ADK turn, capture OTel spans, and update Streamlit state."""
    rt = get_runtime()
    span_start_idx = snapshot_span_count()
    turn_num = len([m for m in st.session_state.messages if m["role"] == "user"]) + 1
    turn_label = f"Turn {turn_num}: {prompt_text[:42]}"

    base_delta: dict[str, Any] = {
        "user:human_name": st.session_state.human_name,
        "user:client_id": st.session_state.client_id,
        "session_id": st.session_state.session_id,
        "user:risk_tolerance": st.session_state.risk_tolerance,
        "user:preferred_tickers": list(st.session_state.preferred_tickers),
        "user:cash_target_pct": float(st.session_state.cash_target_pct),
        "user:max_trades_per_day": int(st.session_state.max_trades_per_day),
    }
    if extra_state_delta:
        base_delta.update(extra_state_delta)

    st.session_state.messages.append({"role": "user", "content": prompt_text})

    result = rt.run_coro(
        _run_agent_turn_async(
            rt,
            user_id=st.session_state.client_id,
            session_id=st.session_state.session_id,
            prompt_text=prompt_text,
            state_delta=base_delta,
        )
    )

    spans = collect_new_turn_spans(span_start_idx, turn_label)
    st.session_state.turn_traces.insert(
        0,
        {
            "turn_label": turn_label,
            "timestamp": datetime.now(timezone.utc).strftime("%H:%M:%S UTC"),
            "spans": spans,
            "invoked_tools": result["invoked_tools"],
        },
    )
    st.session_state.active_graph_nodes = result["active_nodes"]
    st.session_state.active_graph_edges = result["active_edges"]
    st.session_state.adk_state_snapshot = result["state"]
    st.session_state.messages.append(
        {
            "role": "assistant",
            "content": result["reply"],
            "tools": result["invoked_tools"],
        }
    )

    # Invalidate cached Alpaca dashboard if trade execution silo ran
    if "trade_silo_agent" in result["active_nodes"]:
        st.session_state.alpaca_dashboard_cache = None


# ---------------------------------------------------------------------------
# 4. Session-Start Consent Gate (Simple + Captures Human Name)
# ---------------------------------------------------------------------------
if not st.session_state.consent_accepted:
    st.markdown("## 🛡️ Agentic Wealth Advisory & Paper Trading Sandbox")
    st.caption("Powered by Google ADK · Siloed A2A Protocol · Alpaca Paper Trading MCP")

    with st.container(border=True):
        st.markdown("### Session Consent & Human Approver Identity")
        st.markdown(
            "Before starting this session, please review and acknowledge:\n"
            "- **Simulated Paper Trading Only**: All portfolio data and orders execute exclusively against "
            "**Alpaca's Paper Trading Sandbox** (`paper-api.alpaca.markets/v2`) using simulated virtual funds.\n"
            "- **Not Financial Advice**: AI-generated allocation commentary is for technical demonstration purposes only.\n"
            "- **Mandatory Human-in-the-Loop & Immutable Audit**: Every order requires your explicit approval under "
            "your name below, is checked against **6 Deterministic Pre-Trade Controls**, and is recorded in a "
            "tamper-evident SHA-256 audit ledger."
        )

        col_name, col_risk = st.columns([2, 1])
        with col_name:
            entered_name = st.text_input(
                "Your Name (Human Investor & Approver Identity)",
                value="Swaroop",
                placeholder="Enter your name (used by the chat agent & audit logs)",
            )
        with col_risk:
            entered_risk = st.selectbox(
                "Initial Risk Profile",
                options=["conservative", "moderate", "aggressive"],
                index=1,
            )

        consent_checked = st.checkbox(
            "I understand this is a simulated paper-trading demonstration and consent to session audit logging.",
            value=True,
        )

        if st.button("Proceed to Agentic Wealth Platform →", type="primary", use_container_width=True):
            clean_human = entered_name.strip()
            if not clean_human:
                st.error("Please enter your name so the chat agent and audit trail can identify the human approver.")
            elif not consent_checked:
                st.warning("Please check the consent box to proceed.")
            else:
                st.session_state.human_name = clean_human
                st.session_state.risk_tolerance = entered_risk
                st.session_state.consent_accepted = True

                # Record immutable SESSION_CONSENT event
                store = get_audit_store()
                now_iso = datetime.now(timezone.utc).isoformat()
                store.append_record(
                    ImmutableAuditRecord(
                        event_type="SESSION_CONSENT",
                        identity=AuditIdentity(
                            agent_id="streamlit_consent_gate",
                            model_name=_active_model_label(),
                            client_id=st.session_state.client_id,
                            session_id=st.session_state.session_id,
                            human_name=clean_human,
                        ),
                        human_action=AuditHumanAction(
                            approver_name=clean_human,
                            approver_client_id=st.session_state.client_id,
                            action_type="CONSENT_ACCEPTED",
                            approval_timestamp_utc=now_iso,
                        ),
                        tool_call=AuditToolCall(
                            call_type="FUNCTION",
                            tool_name="accept_session_consent",
                            parameters={
                                "human_name": clean_human,
                                "risk_tolerance": entered_risk,
                                "max_trades_per_day": st.session_state.max_trades_per_day,
                            },
                            response={"consent": "accepted"},
                        ),
                    )
                )

                # Boot ADK runtime & pre-seed session state
                rt = get_runtime()
                rt.run_coro(
                    _ensure_adk_session_async(
                        rt,
                        user_id=st.session_state.client_id,
                        session_id=st.session_state.session_id,
                        initial_state={
                            "user:human_name": clean_human,
                            "user:client_id": st.session_state.client_id,
                            "session_id": st.session_state.session_id,
                            "user:risk_tolerance": entered_risk,
                            "user:preferred_tickers": list(st.session_state.preferred_tickers),
                            "user:cash_target_pct": float(st.session_state.cash_target_pct),
                            "user:max_trades_per_day": int(st.session_state.max_trades_per_day),
                        },
                    )
                )
                st.session_state.messages.append(
                    {
                        "role": "assistant",
                        "content": (
                            f"Welcome, **{clean_human}**! Your paper-trading session (`{st.session_state.session_id}`) "
                            f"is active with a **{entered_risk}** risk profile, a **$5,000** single-order price collar, "
                            f"and a **{st.session_state.max_trades_per_day} trades/day** limit. "
                            "Ask me to review your Alpaca portfolio or suggest an allocation trade!"
                        ),
                    }
                )
                st.rerun()

    st.stop()


# ---------------------------------------------------------------------------
# 5. Active Session Runtime & Sidebar Controls
# ---------------------------------------------------------------------------
rt = get_runtime()
store = get_audit_store()
ctrl_cfg = get_pre_trade_control_settings()
allowed_universe = sorted(ctrl_cfg["allowed_symbols"])
restricted_universe = sorted(ctrl_cfg["restricted_symbols"])
today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
trades_executed_today = store.count_executed_trades_today(
    session_id=st.session_state.session_id,
    client_id=st.session_state.client_id,
    utc_date_prefix=today_utc,
)

with st.sidebar:
    st.markdown("### 👤 Human Operator")
    st.markdown(
        f"**Name:** `{st.session_state.human_name}`  \n"
        f"**Client ID:** `{st.session_state.client_id}`  \n"
        f"**Session ID:** `{st.session_state.session_id}`  \n"
        f"**LLM:** `{_active_model_label()}`"
    )
    st.divider()

    st.markdown("### ⚙️ Profile & Session Limits")
    with st.form("profile_sidebar_form"):
        new_name = st.text_input("Human Name", value=st.session_state.human_name)
        new_risk = st.selectbox(
            "Risk Tolerance",
            options=["conservative", "moderate", "aggressive"],
            index=["conservative", "moderate", "aggressive"].index(
                st.session_state.risk_tolerance
            ),
        )
        default_prefs = [
            t for t in st.session_state.preferred_tickers if t in allowed_universe
        ] or allowed_universe[:4]
        new_tickers = st.multiselect(
            "Preferred Tickers (Executable Scope)",
            options=allowed_universe,
            default=default_prefs,
        )
        new_max_trades = st.slider(
            "Max Trades / Day (Session Limit)",
            min_value=1,
            max_value=10,
            value=int(st.session_state.max_trades_per_day),
        )
        new_cash_pct = st.slider(
            "Target Cash %",
            min_value=0,
            max_value=100,
            value=int(st.session_state.cash_target_pct),
            step=5,
        )
        save_prof_btn = st.form_submit_button("Save Profile to Session", use_container_width=True)

    if save_prof_btn:
        st.session_state.human_name = new_name.strip() or st.session_state.human_name
        st.session_state.risk_tolerance = new_risk
        st.session_state.preferred_tickers = new_tickers or ["VOO", "AAPL"]
        st.session_state.max_trades_per_day = int(new_max_trades)
        st.session_state.cash_target_pct = int(new_cash_pct)

        store.append_record(
            ImmutableAuditRecord(
                event_type="INVESTOR_PROFILE_UPDATED",
                identity=AuditIdentity(
                    agent_id="streamlit_profile_panel",
                    model_name=_active_model_label(),
                    client_id=st.session_state.client_id,
                    session_id=st.session_state.session_id,
                    human_name=st.session_state.human_name,
                ),
                tool_call=AuditToolCall(
                    call_type="FUNCTION",
                    tool_name="update_session_profile",
                    parameters={
                        "human_name": st.session_state.human_name,
                        "risk_tolerance": st.session_state.risk_tolerance,
                        "preferred_tickers": st.session_state.preferred_tickers,
                        "max_trades_per_day": st.session_state.max_trades_per_day,
                        "cash_target_pct": st.session_state.cash_target_pct,
                    },
                    response={"status": "saved"},
                ),
            )
        )
        st.success("Profile & trade limits saved!")

    st.divider()
    st.markdown("### 🔌 Siloed A2A Topology")
    adv_ok = _is_a2a_healthy(
        os.getenv("ADVISORY_A2A_CARD_URL", "http://127.0.0.1:8001/.well-known/agent-card.json")
    )
    exec_ok = _is_a2a_healthy(
        os.getenv("EXECUTION_A2A_CARD_URL", "http://127.0.0.1:8002/.well-known/agent-card.json")
    )
    st.markdown(
        f"- **Orchestrator (Embedded)**: 🟢 Zero Alpaca Keys  \n"
        f"- **Advisory Silo (`:8001`)**: {'🟢 Online (Read-Only)' if adv_ok else '🔴 Offline'}  \n"
        f"- **Execution Silo (`:8002`)**: {'🟢 Online (Guardrailed)' if exec_ok else '🔴 Offline'}  \n"
        f"- **Trades Used Today**: `{trades_executed_today} / {st.session_state.max_trades_per_day}`"
    )


# ---------------------------------------------------------------------------
# 6. Top Header & 5 Portfolio Tabs
# ---------------------------------------------------------------------------
st.markdown("## 📈 Siloed Agentic Wealth Advisor & Guardrailed Executor")
st.caption(
    f"Active Human Operator: **{st.session_state.human_name}** · "
    f"Single-Order Price Collar: **${ctrl_cfg['max_notional_usd']:,.0f}** · "
    f"Executable Scope: **{len(allowed_universe)} Equities/ETFs** · "
    f"Daily Trade Limit: **{trades_executed_today}/{st.session_state.max_trades_per_day}**"
)

tab_chat, tab_alpaca, tab_controls, tab_traces, tab_audit = st.tabs(
    [
        "💬 Advisor Chat & Approval",
        "📊 Live Alpaca Portfolio",
        "🛡️ Deterministic Pre-Trade Controls",
        "🕸️ Live ADK Graph & Traces",
        "📜 Immutable Audit Trail",
    ]
)

# ===========================================================================
# TAB 1: WEALTH ADVISOR CHAT & INLINE HUMAN APPROVAL WORKFLOW
# ===========================================================================
with tab_chat:
    q_col1, q_col2, q_col3 = st.columns(3)
    with q_col1:
        if st.button(
            "💡 Review portfolio & suggest 1 trade",
            use_container_width=True,
        ):
            with st.spinner("Consulting Read-Only Advisory Silo (:8001)..."):
                execute_chat_turn(
                    f"Hi, I'm {st.session_state.human_name}. Review my paper account balance "
                    f"and open positions, and suggest one allocation trade aligned with my "
                    f"{st.session_state.risk_tolerance} profile under $5,000."
                )
            st.rerun()
    with q_col2:
        if st.button(
            "🚫 Test Restricted List (Buy GME)",
            use_container_width=True,
        ):
            with st.spinner("Staging GME proposal to test Restricted List..."):
                execute_chat_turn(
                    "Stage a proposal to buy 2 shares of GME at market so I can test our "
                    "Restricted List control."
                )
            st.rerun()
    with q_col3:
        if st.button(
            "🛑 Test $5,000 Collar (Buy 12 VOO)",
            use_container_width=True,
        ):
            with st.spinner("Staging >$5,000 VOO proposal to test Price Collar..."):
                execute_chat_turn(
                    "Stage a proposal to buy 12 shares of VOO at market so I can test our "
                    "$5,000 Price Collar cap."
                )
            st.rerun()

    for msg in st.session_state.messages:
        avatar = "🧑‍💼" if msg["role"] == "user" else "🤖"
        with st.chat_message(msg["role"], avatar=avatar):
            st.markdown(msg["content"])
            if msg.get("tools"):
                st.caption(f"Tools invoked: `{', '.join(msg['tools'])}`")

    # Inspect current staged `proposed_order` in ADK session state
    adk_state = st.session_state.get("adk_state_snapshot") or {}
    proposed_order = adk_state.get("proposed_order")

    if isinstance(proposed_order, dict) and proposed_order.get("status") == "pending_approval":
        with st.container(border=True):
            st.markdown("### ✍️ Human Approval Required — Staged Trade Ticket")
            c1, c2, c3, c4 = st.columns(4)
            c1.metric("Action & Symbol", f"{proposed_order['side'].upper()} {proposed_order['symbol']}")
            c2.metric("Quantity", f"{proposed_order['quantity']} sh")
            c3.metric("Quoted Price", f"${proposed_order['latest_price']:,.2f}")
            c4.metric("Est. Notional", f"${proposed_order['estimated_notional_usd']:,.2f}")

            if proposed_order.get("rationale"):
                st.info(f"**Rationale:** {proposed_order['rationale']}")
            st.caption(
                f"Proposal ID: `{proposed_order['proposal_id']}` · "
                f"Approver Identity: **{st.session_state.human_name}** (`{st.session_state.client_id}`)"
            )

            btn_approve, btn_reject = st.columns(2)
            with btn_approve:
                if st.button(
                    f"✅ Approve & Execute as {st.session_state.human_name}",
                    type="primary",
                    use_container_width=True,
                ):
                    token = sign_human_approval(
                        proposal_id=str(proposed_order["proposal_id"]),
                        symbol=str(proposed_order["symbol"]),
                        side=str(proposed_order["side"]),
                        quantity=float(proposed_order["quantity"]),
                        approver_name=st.session_state.human_name,
                        client_id=st.session_state.client_id,
                        session_id=st.session_state.session_id,
                    )
                    rec_label = (
                        f"{proposed_order['side'].upper()} {proposed_order['quantity']} "
                        f"{proposed_order['symbol']} @ {proposed_order['order_type'].upper()}"
                    )
                    store.append_record(
                        ImmutableAuditRecord(
                            event_type="HUMAN_ACTION",
                            correlation_id=str(proposed_order["proposal_id"]),
                            identity=AuditIdentity(
                                agent_id="streamlit_approval_card",
                                model_name=_active_model_label(),
                                client_id=st.session_state.client_id,
                                session_id=st.session_state.session_id,
                                human_name=st.session_state.human_name,
                            ),
                            reasoning=AuditReasoning(
                                recommendation=rec_label,
                                rationale_summary=str(proposed_order.get("rationale", "")),
                            ),
                            tool_call=AuditToolCall(
                                call_type="FUNCTION",
                                tool_name="ui_approve_trade",
                                parameters={
                                    "proposal_id": proposed_order["proposal_id"],
                                    "approver_name": st.session_state.human_name,
                                    "max_trades_per_day": st.session_state.max_trades_per_day,
                                },
                                response=token,
                            ),
                            human_action=AuditHumanAction(
                                approver_name=st.session_state.human_name,
                                approver_client_id=st.session_state.client_id,
                                action_type="TRADE_APPROVED",
                                approval_timestamp_utc=token["approved_at_utc"],
                                approval_signature=token["signature"],
                                signature_verified=True,
                            ),
                        )
                    )
                    approved_copy = dict(proposed_order)
                    approved_copy["status"] = "approved"
                    approved_copy["approved_by"] = st.session_state.human_name
                    approved_copy["approved_at_utc"] = token["approved_at_utc"]

                    with st.spinner("Verifying Deterministic Pre-Trade Controls & submitting via Execution Silo (:8002)..."):
                        execute_chat_turn(
                            f"I ({st.session_state.human_name}) have approved proposal "
                            f"{proposed_order['proposal_id']} ({rec_label}). Execute it now via `trade_silo_agent`.",
                            extra_state_delta={
                                "proposed_order": approved_copy,
                                "human_approval_token": token,
                            },
                        )
                    st.rerun()

            with btn_reject:
                if st.button("❌ Reject Proposal", use_container_width=True):
                    store.append_record(
                        ImmutableAuditRecord(
                            event_type="HUMAN_ACTION",
                            correlation_id=str(proposed_order["proposal_id"]),
                            identity=AuditIdentity(
                                agent_id="streamlit_approval_card",
                                model_name=_active_model_label(),
                                client_id=st.session_state.client_id,
                                session_id=st.session_state.session_id,
                                human_name=st.session_state.human_name,
                            ),
                            reasoning=AuditReasoning(
                                recommendation=(
                                    f"{proposed_order['side'].upper()} {proposed_order['quantity']} "
                                    f"{proposed_order['symbol']}"
                                ),
                                rationale_summary="Rejected by human via UI approval card.",
                            ),
                            human_action=AuditHumanAction(
                                approver_name=st.session_state.human_name,
                                approver_client_id=st.session_state.client_id,
                                action_type="TRADE_REJECTED",
                                approval_timestamp_utc=datetime.now(timezone.utc).isoformat(),
                            ),
                        )
                    )
                    with st.spinner("Clearing rejected proposal..."):
                        execute_chat_turn(
                            f"I ({st.session_state.human_name}) reject the staged order. Cancel the proposal.",
                            extra_state_delta={"proposed_order": None, "human_approval_token": None},
                        )
                    st.rerun()

    user_prompt = st.chat_input(
        f"Message Wealth Orchestrator as {st.session_state.human_name}..."
    )
    if user_prompt:
        with st.spinner("Running ADK Orchestrator & A2A Silos..."):
            execute_chat_turn(user_prompt)
        st.rerun()


# ===========================================================================
# TAB 2: LIVE ALPACA PORTFOLIO DASHBOARD (DIRECT REST API — ZERO LLM)
# ===========================================================================
with tab_alpaca:
    hdr_left, hdr_right = st.columns([4, 1])
    with hdr_left:
        st.markdown("### 📊 Live Alpaca Paper Portfolio")
        st.caption(
            "Loaded directly from Alpaca REST API (`https://paper-api.alpaca.markets/v2`) "
            "— **zero LLM calls, zero token latency**."
        )
    with hdr_right:
        if st.button("🔄 Refresh Alpaca Data", use_container_width=True):
            st.session_state.alpaca_dashboard_cache = fetch_live_alpaca_dashboard()

    if st.session_state.alpaca_dashboard_cache is None:
        st.session_state.alpaca_dashboard_cache = fetch_live_alpaca_dashboard()

    dash = st.session_state.alpaca_dashboard_cache
    if not dash["ok"]:
        st.error(f"Unable to load Alpaca Paper API ({dash['endpoint']}): {dash['error']}")
    else:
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
        k4.metric("Account Status", f"{acct['status']} (Paper)")

        st.divider()
        chart_col, pos_col = st.columns([1, 2])

        with chart_col:
            st.markdown("#### Asset Allocation")
            slices = [{"Asset": "CASH (USD)", "Market Value": max(0.0, acct["cash"])}]
            for p in dash["positions"]:
                if p["market_value"] > 0:
                    slices.append({"Asset": p["symbol"], "Market Value": p["market_value"]})
            alloc_df = pd.DataFrame(slices)
            fig_pie = px.pie(
                alloc_df,
                names="Asset",
                values="Market Value",
                hole=0.58,
                color_discrete_sequence=px.colors.qualitative.Bold,
            )
            fig_pie.update_layout(
                margin=dict(l=10, r=10, t=10, b=10),
                height=300,
                paper_bgcolor="rgba(0,0,0,0)",
                font_color="#e2e8f0",
                legend=dict(orientation="h", yanchor="bottom", y=-0.2),
            )
            st.plotly_chart(fig_pie, use_container_width=True)

        with pos_col:
            st.markdown("#### Open Positions")
            if not dash["positions"]:
                st.info("No open equity/ETF positions yet (100% Cash). Execute a paper trade in Tab 1 to see live holdings here!")
            else:
                pos_df = pd.DataFrame(dash["positions"])
                st.dataframe(
                    pos_df[
                        [
                            "symbol",
                            "qty",
                            "avg_entry_price",
                            "current_price",
                            "market_value",
                            "unrealized_pl",
                            "unrealized_pl_pct",
                            "weight_pct",
                        ]
                    ],
                    use_container_width=True,
                    hide_index=True,
                )

        st.markdown("#### Recent Paper Orders (`/v2/orders`)")
        if not dash["orders"]:
            st.caption("No recent paper orders found on this Alpaca Paper account.")
        else:
            ord_df = pd.DataFrame(dash["orders"])
            st.dataframe(
                ord_df[
                    [
                        "submitted_at",
                        "symbol",
                        "side",
                        "qty",
                        "filled_qty",
                        "filled_avg_price",
                        "type",
                        "status",
                        "id",
                    ]
                ],
                use_container_width=True,
                hide_index=True,
            )


# ===========================================================================
# TAB 3: DETERMINISTIC PRE-TRADE CONTROLS DASHBOARD
# ===========================================================================
with tab_controls:
    st.markdown("### 🛡️ Deterministic Pre-Trade Controls")
    st.caption(
        "Enforced in Python (`execution_guardrail_before_tool`) inside the isolated "
        "Execution Silo (`:8002`) before any order can reach Alpaca."
    )

    r1c1, r1c2, r1c3 = st.columns(3)
    with r1c1:
        with st.container(border=True):
            st.markdown("#### 1. Executable Scope (12 Permitted)")
            st.caption("Diversified ETF & Equity universe permitted for execution:")
            st.markdown(" ".join(f"`{s}`" for s in allowed_universe))
    with r1c2:
        with st.container(border=True):
            st.markdown("#### 2. Restricted List (Prohibited)")
            st.caption("Precedence blocklist — rejected even if scope is widened:")
            st.markdown(" ".join(f"🚫 `{s}`" for s in restricted_universe))
    with r1c3:
        with st.container(border=True):
            st.markdown("#### 3. Price Collars ($5,000 Single Cap)")
            st.metric("Max Cap / Alpaca Invocation", f"${ctrl_cfg['max_notional_usd']:,.2f}")
            st.caption(
                f"Verified against live Alpaca quote + ±{ctrl_cfg['limit_collar_pct']:.1f}% "
                "off-market limit-order collar."
            )

    r2c1, r2c2, r2c3 = st.columns(3)
    with r2c1:
        with st.container(border=True):
            st.markdown("#### 4. Trade Limits (Session Profile)")
            st.metric(
                "Daily Trades Used",
                f"{trades_executed_today} / {st.session_state.max_trades_per_day}",
            )
            ratio = min(
                1.0,
                trades_executed_today / max(1, int(st.session_state.max_trades_per_day)),
            )
            st.progress(ratio)
    with r2c2:
        with st.container(border=True):
            st.markdown("#### 5. Human Approval Workflow")
            st.markdown(
                f"**Active Approver:** `{st.session_state.human_name}`  \n"
                "**Enforcement:** Every trade requires an unconsumed HMAC-SHA256 signature "
                "binding `(proposal_id, symbol, side, qty, approver_name, timestamp)`."
            )
    with r2c3:
        with st.container(border=True):
            st.markdown("#### 6. Least-Privilege Credentials")
            st.markdown(
                "- **Orchestrator**: `0` Alpaca keys / `0` MCP tools  \n"
                "- **Advisory (`:8001`)**: `7` Read-Only MCP tools  \n"
                "- **Execution (`:8002`)**: `5` Quote/Order tools (`close_all_positions`, options & crypto stripped)"
            )

    st.divider()
    st.markdown("#### Latest Pre-Trade Control Evaluation Scorecard")
    ctrl_events = store.query_records(event_type="PRE_TRADE_CONTROLS", limit=5)
    if not ctrl_events:
        st.info("No order execution attempts evaluated yet. Approve or test a trade in Tab 1 to view its 6-control scorecard.")
    else:
        latest_ctrl = ctrl_events[0]
        p = latest_ctrl["payload"]
        st.caption(
            f"Event `{latest_ctrl['event_id']}` · Timestamp: `{latest_ctrl['timestamp_utc']}` · "
            f"Order: `{p.get('reasoning', {}).get('recommendation', '')}` · "
            f"Human: `{latest_ctrl['human_name']}`"
        )
        score_rows = p.get("controls", [])
        if score_rows:
            st.dataframe(
                pd.DataFrame(score_rows)[
                    ["control_label", "status", "threshold", "observed", "message"]
                ],
                use_container_width=True,
                hide_index=True,
            )


# ===========================================================================
# TAB 4: LIVE ADK AGENT GRAPH & TURN-LEVEL OPENTELEMETRY TRACES
# ===========================================================================
with tab_traces:
    st.markdown("### 🕸️ Live ADK Agent Graph Tree & Turn-Level Traces")
    expand_silos = st.toggle(
        "Expand Remote A2A Micro-Silos (`:8001` Sequential Pipeline & `:8002` Pre-Trade Controls)",
        value=True,
    )
    dot_source = build_styled_agent_graph_dot(
        active_nodes=st.session_state.active_graph_nodes,
        active_edges=st.session_state.active_graph_edges,
        expand_silos=expand_silos,
    )
    st.graphviz_chart(dot_source, use_container_width=True)
    st.caption("Emerald-highlighted nodes & edges indicate components invoked during the most recent chat turn.")

    st.divider()
    st.markdown("#### Turn-Level OpenTelemetry Span Waterfall")
    if not st.session_state.turn_traces:
        st.info("Send a message in Tab 1 to capture live OpenTelemetry ADK & A2A spans.")
    else:
        turn_labels = [
            f"{t['timestamp']} — {t['turn_label']} ({len(t['spans'])} spans)"
            for t in st.session_state.turn_traces
        ]
        selected_idx = st.selectbox(
            "Select Conversation Turn",
            options=list(range(len(turn_labels))),
            format_func=lambda i: turn_labels[i],
        )
        chosen_turn = st.session_state.turn_traces[selected_idx]
        spans = chosen_turn["spans"]

        if not spans:
            st.caption("No OpenTelemetry spans recorded for this turn.")
        else:
            fig_wf = go.Figure()
            y_labels = [f"{idx + 1}. {s['indented_name']}" for idx, s in enumerate(spans)]
            starts = [s["start_ms"] for s in spans]
            durations = [s["duration_ms"] for s in spans]
            colors = [
                "#10b981"
                if "tool" in s["name"].lower()
                else ("#3b82f6" if "a2a" in s["name"].lower() else "#6366f1")
                for s in spans
            ]
            fig_wf.add_trace(
                go.Bar(
                    y=y_labels,
                    x=durations,
                    base=starts,
                    orientation="h",
                    marker_color=colors,
                    text=[f"{d:.1f} ms" for d in durations],
                    textposition="auto",
                    hovertemplate=(
                        "<b>%{y}</b><br>Start: %{base:.1f} ms<br>Duration: %{x:.1f} ms<extra></extra>"
                    ),
                )
            )
            fig_wf.update_layout(
                height=max(260, 36 * len(spans)),
                yaxis=dict(autorange="reversed"),
                xaxis_title="Elapsed Time Within Turn (ms)",
                margin=dict(l=10, r=20, t=15, b=35),
                paper_bgcolor="rgba(0,0,0,0)",
                plot_bgcolor="#0f172a",
                font_color="#e2e8f0",
            )
            st.plotly_chart(fig_wf, use_container_width=True)

            with st.expander("Inspect Raw OpenTelemetry Span Attributes"):
                st.json(spans)


# ===========================================================================
# TAB 5: IMMUTABLE AUDIT TRAIL EXPLORER (SQLITE WAL + SHA-256 HASH CHAIN)
# ===========================================================================
with tab_audit:
    st.markdown("### 📜 Immutable Compliance Audit Trail")
    integrity = store.verify_integrity()

    b_col1, b_col2, b_col3 = st.columns([2, 2, 1])
    with b_col1:
        if integrity["valid"]:
            st.success(
                f"🔐 SHA-256 Hash Chain Verified · {integrity['total_records']} Immutable Blocks · 0 Tampered"
            )
        else:
            st.error(
                f"⚠️ Hash-Chain Tamper Detected at seq_id={integrity['broken_at_seq_id']}: {integrity['reason']}"
            )
    with b_col2:
        st.caption(
            f"**DB Engine:** SQLite `WAL` + `BEFORE UPDATE/DELETE` Abort Triggers  \n"
            f"**Head Hash:** `{integrity['head_hash'][:28]}...`"
        )
    with b_col3:
        st.button("🔍 Re-Verify Ledger", use_container_width=True)

    f_col1, f_col2, f_col3 = st.columns([1, 1, 1])
    with f_col1:
        scope_filter = st.radio(
            "Session Scope",
            options=["Current Session", "All Sessions"],
            horizontal=True,
        )
    with f_col2:
        evt_filter = st.selectbox(
            "Filter by Event Type",
            options=[
                "ALL",
                "SESSION_CONSENT",
                "INVESTOR_PROFILE_UPDATED",
                "A2A_CALL",
                "MCP_TOOL_CALL",
                "PROPOSAL_STAGED",
                "HUMAN_ACTION",
                "PRE_TRADE_CONTROLS",
                "ORDER_EXECUTION",
                "PROMPT_GUARDRAIL_BLOCK",
            ],
        )

    records = store.query_records(
        session_id=st.session_state.session_id if scope_filter == "Current Session" else None,
        event_type=None if evt_filter == "ALL" else evt_filter,
        limit=200,
    )

    with f_col3:
        jsonl_blob = "\n".join(json.dumps(r["payload"], default=str) for r in records)
        st.download_button(
            "⬇️ Export Audit JSONL",
            data=jsonl_blob,
            file_name=f"immutable_audit_{st.session_state.session_id}.jsonl",
            mime="application/jsonl",
            use_container_width=True,
        )

    if not records:
        st.info("No audit records match the selected filter.")
    else:
        summary_df = pd.DataFrame(
            [
                {
                    "Seq": r["seq_id"],
                    "Timestamp (UTC)": r["timestamp_utc"],
                    "Event Type": r["event_type"],
                    "Human Name": r["human_name"],
                    "Agent ID": r["agent_id"],
                    "Model": r["model_name"],
                    "Tool / Action": r["payload"].get("tool_call", {}).get("tool_name")
                    or r["payload"].get("human_action", {}).get("action_type", ""),
                    "Record SHA-256": f"{r['record_hash'][:16]}...",
                }
                for r in records
            ]
        )
        st.dataframe(summary_df, use_container_width=True, hide_index=True)

        st.markdown("#### Drill-Down: 6-Category Compliance Records")
        for r in records[:25]:
            p = r["payload"]
            header = (
                f"#{r['seq_id']} · [{r['event_type']}] · Agent: {r['agent_id']} · "
                f"Human: {r['human_name'] or 'N/A'} · {r['timestamp_utc']}"
            )
            with st.expander(header):
                d1, d2 = st.columns(2)
                with d1:
                    st.markdown("**1. Identity**")
                    st.json(p.get("identity", {}))
                    st.markdown("**2. Reasoning**")
                    st.json(p.get("reasoning", {}))
                    st.markdown("**5. Human Action**")
                    st.json(p.get("human_action", {}))
                with d2:
                    st.markdown("**3. Tool / A2A Call**")
                    st.json(p.get("tool_call", {}))
                    st.markdown("**4. Deterministic Pre-Trade Controls**")
                    st.json(p.get("controls", []))
                    st.markdown("**6. Execution & Cryptographic Hash Link**")
                    st.json(
                        {
                            "execution": p.get("execution", {}),
                            "prev_hash": r["prev_hash"],
                            "record_hash": r["record_hash"],
                        }
                    )
