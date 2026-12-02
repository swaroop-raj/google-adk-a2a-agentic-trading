"""Executive Portfolio Streamlit Application — Siloed Google ADK + A2A + Alpaca Paper Trading.

Features:
  - `streamlit.io` (Streamlit Community Cloud) ready: bridges `st.secrets` -> `os.environ`
    and auto-supervises loopback A2A micro-silos (`127.0.0.1:8001` & `127.0.0.1:8002`).
  - Session-Start Consent Gate with named `User Name` (Approver Identity) & Risk Profile collar preview.
  - 5 Executive-Friendly Tabs:
      1. Advisor Chat & Approval (deduplicated prose, collapsed JSON cards, HITL quick-reply chips)
      2. Live Alpaca Portfolio (Direct Alpaca REST v2 — ZERO LLM calls)
      3. Deterministic Pre-Trade Controls (Dynamic Risk-Profile Price Collars up to $5,000 max)
      4. Live ADK Graph & Traces (Explicit Agent topology + OpenTelemetry Span Waterfall)
      5. Audit Trail (6-Category intro guide, readable activity timeline, SHA-256 verifier)
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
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
        pass


_bridge_streamlit_secrets()

st.set_page_config(
    page_title="Agentic Wealth Platform | Google ADK · A2A · Alpaca",
    page_icon="📈",
    layout="wide",
    initial_sidebar_state="expanded",
)

# Subtle executive CSS polish
st.markdown(
    """
    <style>
    .exec-ribbon {
        background: linear-gradient(90deg, #111827 0%, #1e293b 100%);
        border: 1px solid #334155;
        border-radius: 10px;
        padding: 0.75rem 1.1rem;
        margin-bottom: 0.85rem;
        display: flex;
        flex-wrap: wrap;
        gap: 1.5rem;
        align-items: center;
        justify-content: space-between;
    }
    .exec-pill-label {
        color: #94a3b8;
        font-size: 0.74rem;
        text-transform: uppercase;
        letter-spacing: 0.05em;
        margin-bottom: 0.1rem;
    }
    .exec-pill-val {
        color: #f8fafc;
        font-size: 0.96rem;
        font-weight: 600;
    }
    div[data-testid="stMetric"] {
        background-color: #111c2d;
        border: 1px solid #243247;
        border-radius: 8px;
        padding: 0.65rem 0.85rem;
    }
    </style>
    """,
    unsafe_allow_html=True,
)

# Safe to import ADK & Audit modules after environment setup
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
from trade_silo_agent.callbacks import (  # noqa: E402
    get_pre_trade_control_settings,
    get_profile_price_collar,
)
from wealth_orchestrator.agent import root_agent  # noqa: E402


# ---------------------------------------------------------------------------
# 2. Pure UX Helpers: Response Deduplication & JSON Payload Extraction
# ---------------------------------------------------------------------------
_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", re.IGNORECASE)

_AGENT_DISPLAY_NAMES = {
    "wealth_orchestrator": "Wealth Orchestrator Agent",
    "allocation_silo_agent": "Allocation Advisory Agent (:8001)",
    "portfolio_reader": "Portfolio Reader Agent (:8001)",
    "quote_and_allocation_advisor": "Quote & Allocation Advisor Agent (:8001)",
    "trade_silo_agent": "Trade Execution Agent (:8002)",
    "streamlit_consent_gate": "Session Consent Gate (UI)",
    "streamlit_profile_panel": "User Profile Settings (UI)",
    "streamlit_approval_card": "Human Approval Ticket (UI)",
}

_EVENT_FRIENDLY_LABELS = {
    "SESSION_CONSENT": "🔐 Session Consent",
    "INVESTOR_PROFILE_UPDATED": "⚙️ Profile Updated",
    "A2A_CALL": "🔗 A2A Agent Delegation",
    "MCP_TOOL_CALL": "🛠️ Alpaca MCP Call",
    "PROPOSAL_STAGED": "📋 Trade Proposal Staged",
    "HUMAN_ACTION": "✍️ User Approval Decision",
    "PRE_TRADE_CONTROLS": "🛡️ Pre-Trade Controls Check",
    "ORDER_EXECUTION": "⚡ Paper Order Execution",
    "PROMPT_GUARDRAIL_BLOCK": "🚫 Prompt Guardrail Block",
}


def extract_clean_markdown_and_json(raw_text: str) -> tuple[str, list[dict[str, Any]]]:
    """Strip fenced JSON blocks from chat prose and return `(clean_markdown, parsed_json_list)`."""
    if not raw_text:
        return "", []

    extracted_jsons: list[dict[str, Any]] = []

    def _replace_fenced(match: re.Match[str]) -> str:
        candidate = match.group(1).strip()
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                extracted_jsons.append(parsed)
                return ""
        except json.JSONDecodeError:
            pass
        return match.group(0)

    cleaned = _FENCED_JSON_RE.sub(_replace_fenced, raw_text)
    # Remove orphaned trailing headings like "Structured Trade Proposal:" left above a stripped JSON block
    cleaned = re.sub(
        r"(?im)^[#*\-\s]*(?:structured\s+(?:json\s+)?(?:trade\s+)?proposal|json\s+payload)\s*:?\s*$",
        "",
        cleaned,
    )
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned, extracted_jsons


def deduplicate_response_chunks(author_chunks: list[tuple[str, str]]) -> str:
    """Prevent duplicate text when a multi-step `SequentialAgent` emits multiple final events."""
    if not author_chunks:
        return ""

    # If `allocation_silo_agent` (or its sub-agents) emitted multiple final events in one turn,
    # keep only the LAST synthesized response from the advisory pipeline rather than Step 1 + Step 2.
    advisory_authors = {
        "allocation_silo_agent",
        "portfolio_reader",
        "quote_and_allocation_advisor",
    }
    advisory_indices = [
        idx for idx, (auth, txt) in enumerate(author_chunks) if auth in advisory_authors and txt.strip()
    ]
    if len(advisory_indices) > 1:
        keep_last_adv = advisory_indices[-1]
        filtered = [
            (auth, txt)
            for idx, (auth, txt) in enumerate(author_chunks)
            if auth not in advisory_authors or idx == keep_last_adv
        ]
    else:
        filtered = author_chunks

    # Deduplicate identical paragraphs across remaining chunks
    unique_paragraphs: list[str] = []
    seen_norm: set[str] = set()
    for _auth, chunk in filtered:
        for para in chunk.split("\n\n"):
            stripped = para.strip()
            if not stripped:
                continue
            norm = re.sub(r"\s+", " ", stripped).lower()
            if norm not in seen_norm:
                seen_norm.add(norm)
                unique_paragraphs.append(stripped)

    return "\n\n".join(unique_paragraphs)


def _normalize_proposal_payload(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Convert an advisory JSON payload into a valid `pending_approval` `proposed_order` dict."""
    symbol = str(payload.get("symbol", "")).strip().upper()
    side = str(payload.get("side", "")).strip().lower()
    raw_qty = payload.get("quantity") if payload.get("quantity") is not None else payload.get("qty")
    raw_price = payload.get("latest_price") or payload.get("price")
    if not symbol or side not in ("buy", "sell") or raw_qty is None or raw_price is None:
        return None
    try:
        qty_f = float(raw_qty)
        price_f = float(raw_price)
    except (TypeError, ValueError):
        return None
    if qty_f <= 0 or price_f <= 0:
        return None

    order_type = str(payload.get("order_type") or payload.get("type") or "market").strip().lower()
    tif = str(payload.get("time_in_force") or "day").strip().lower()
    raw_limit = payload.get("limit_price")
    limit_f = round(float(raw_limit), 2) if raw_limit not in (None, "") else None
    eff_px = max(price_f, limit_f) if order_type == "limit" and limit_f else price_f
    qty_norm = int(qty_f) if qty_f.is_integer() else qty_f

    prop_id = str(payload.get("proposal_id") or "").strip()
    if not prop_id or "YYYYMMDD" in prop_id:
        prop_id = f"PROP-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}"

    return {
        "proposal_id": prop_id,
        "symbol": symbol,
        "side": side,
        "quantity": qty_norm,
        "order_type": order_type,
        "time_in_force": tif,
        "limit_price": limit_f,
        "latest_price": round(price_f, 2),
        "estimated_notional_usd": round(qty_f * eff_px, 2),
        "rationale": str(payload.get("rationale", "")).strip(),
        "status": "pending_approval",
        "staged_at": datetime.now(timezone.utc).isoformat(),
    }


# ---------------------------------------------------------------------------
# 3. Persistent Async Loop + Loopback A2A Micro-Silo Supervisor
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


@st.cache_resource(show_spinner="Starting Google ADK Agents & A2A Micro-Silos...")
def get_runtime() -> _ADKRuntimeManager:
    return _ADKRuntimeManager()


# ---------------------------------------------------------------------------
# 4. Session State Initialization & ADK Turn Execution Helper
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
    if "last_control_blocked" not in st.session_state:
        st.session_state.last_control_blocked = False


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
    author_chunks: list[tuple[str, str]] = []
    invoked_tools: list[str] = []
    invoked_agents: set[str] = {"wealth_orchestrator"}
    edges: set[tuple[str, str]] = set()

    async for event in rt.runner.run_async(
        user_id=user_id,
        session_id=session_id,
        new_message=msg,
        state_delta=state_delta,
    ):
        if getattr(event, "partial", False):
            continue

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
                if fname not in invoked_tools:
                    invoked_tools.append(fname)
                invoked_agents.add(fname)
                edges.add(("wealth_orchestrator", fname))

        if event.is_final_response() and event.content and event.content.parts:
            for part in event.content.parts:
                if part.text and part.text.strip():
                    author_chunks.append((author, part.text.strip()))

    deduped_raw = deduplicate_response_chunks(author_chunks)
    clean_prose, json_payloads = extract_clean_markdown_and_json(deduped_raw)

    updated_session = await rt.session_service.get_session(
        app_name="wealth_orchestrator",
        user_id=user_id,
        session_id=session_id,
    )
    final_state = dict(updated_session.state) if updated_session else {}

    # Optimization: If `allocation_silo_agent` returned a valid proposal JSON directly at the end
    # of Turn 1 without `stage_trade_proposal` running yet, auto-stage it immediately so the user
    # gets the Approval Ticket & HITL Quick-Reply options right away without an extra LLM turn!
    auto_staged_proposal: dict[str, Any] | None = None
    if not isinstance(final_state.get("proposed_order"), dict) and json_payloads:
        for candidate in reversed(json_payloads):
            normalized = _normalize_proposal_payload(candidate)
            if normalized is not None:
                auto_staged_proposal = normalized
                final_state["proposed_order"] = normalized
                if updated_session is not None:
                    updated_session.state["proposed_order"] = normalized
                break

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
        "reply": clean_prose or "Completed processing request.",
        "json_payloads": json_payloads,
        "auto_staged_proposal": auto_staged_proposal,
        "invoked_tools": invoked_tools,
        "active_nodes": invoked_agents,
        "active_edges": edges,
        "state": final_state,
    }


def execute_chat_turn(prompt_text: str, extra_state_delta: dict[str, Any] | None = None) -> None:
    """Run one conversational ADK turn, deduplicate prose, collapse JSON, and record telemetry."""
    rt = get_runtime()
    store = get_audit_store()
    span_start_idx = snapshot_span_count()
    turn_num = len([m for m in st.session_state.messages if m["role"] == "user"]) + 1
    turn_label = f"Turn {turn_num}: {prompt_text[:44]}"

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

    # Record auto-staged proposal in Audit Trail if extracted directly from Advisory Agent output
    auto_prop = result.get("auto_staged_proposal")
    if isinstance(auto_prop, dict):
        rec_str = (
            f"{auto_prop['side'].upper()} {auto_prop['quantity']} {auto_prop['symbol']} "
            f"@ {auto_prop['order_type'].upper()} (~${auto_prop['estimated_notional_usd']:,.2f})"
        )
        store.append_record(
            ImmutableAuditRecord(
                event_type="PROPOSAL_STAGED",
                correlation_id=str(auto_prop["proposal_id"]),
                identity=AuditIdentity(
                    agent_id="allocation_silo_agent",
                    model_name=_active_model_label(),
                    client_id=st.session_state.client_id,
                    session_id=st.session_state.session_id,
                    human_name=st.session_state.human_name,
                ),
                reasoning=AuditReasoning(
                    recommendation=rec_str,
                    rationale_summary=str(auto_prop.get("rationale", "")),
                ),
                tool_call=AuditToolCall(
                    call_type="FUNCTION",
                    tool_name="auto_stage_advisory_proposal",
                    parameters=auto_prop,
                    response={"status": "proposal_staged"},
                ),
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

    # Check if latest pre-trade control check blocked an order so UI can offer 1-click resize
    latest_ctrls = store.query_records(
        session_id=st.session_state.session_id,
        event_type="PRE_TRADE_CONTROLS",
        limit=1,
    )
    st.session_state.last_control_blocked = bool(
        latest_ctrls
        and "trade_silo_agent" in result["active_nodes"]
        and latest_ctrls[0]["payload"].get("execution", {}).get("status") == "blocked"
    )

    st.session_state.messages.append(
        {
            "role": "assistant",
            "content": result["reply"],
            "json_payloads": result["json_payloads"],
            "tools": result["invoked_tools"],
        }
    )

    if "trade_silo_agent" in result["active_nodes"]:
        st.session_state.alpaca_dashboard_cache = None


# ---------------------------------------------------------------------------
# 5. Session-Start Consent Gate (Captures User Name & Dynamic Profile Cap)
# ---------------------------------------------------------------------------
if not st.session_state.consent_accepted:
    st.markdown("## 🛡️ Agentic Wealth Advisory & Guardrailed Execution Platform")
    st.caption("Google ADK · Siloed A2A Agent Architecture · Alpaca Paper Trading Sandbox")

    with st.container(border=True):
        st.markdown("### Session Consent & User Identity")
        st.markdown(
            "Please review and confirm before starting your session:\n"
            "- **Paper Trading Simulation Only**: Portfolio balances, quotes, and orders run strictly on "
            "**Alpaca's Paper Trading Sandbox** (`paper-api.alpaca.markets/v2`) with virtual funds.\n"
            "- **Not Investment Advice**: AI-generated allocation commentary is for technology demonstration only.\n"
            "- **Human-in-the-Loop & Audit Trail**: Every order requires explicit sign-off under your **User Name**, "
            "is validated against **6 Deterministic Pre-Trade Controls** (including your Risk-Profile Price Collar), "
            "and is logged to the tamper-evident **Audit Trail**."
        )

        col_name, col_risk = st.columns([2, 1])
        with col_name:
            entered_name = st.text_input(
                "User Name (Approver Identity)",
                value="Swaroop",
                placeholder="Enter your name (used by the chat agent & audit records)",
            )
        with col_risk:
            tier_preview = get_profile_price_collar("moderate")["all_tier_caps"]
            entered_risk = st.selectbox(
                "Risk Profile (Sets Dynamic Price Collar)",
                options=["conservative", "moderate", "aggressive"],
                index=1,
                format_func=lambda r: f"{r.title()} (${tier_preview[r]:,.0f} Order Cap)",
            )

        consent_checked = st.checkbox(
            "I acknowledge this is a simulated paper-trading demonstration and consent to session audit logging.",
            value=True,
        )

        if st.button("Proceed to Agentic Wealth Platform →", type="primary", use_container_width=True):
            clean_user = entered_name.strip()
            if not clean_user:
                st.error("Please enter a User Name to identify the approver in chat and audit logs.")
            elif not consent_checked:
                st.warning("Please check the consent box to proceed.")
            else:
                st.session_state.human_name = clean_user
                st.session_state.risk_tolerance = entered_risk
                st.session_state.consent_accepted = True

                collar_sel = get_profile_price_collar(entered_risk)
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
                            human_name=clean_user,
                        ),
                        human_action=AuditHumanAction(
                            approver_name=clean_user,
                            approver_client_id=st.session_state.client_id,
                            action_type="CONSENT_ACCEPTED",
                            approval_timestamp_utc=now_iso,
                        ),
                        tool_call=AuditToolCall(
                            call_type="FUNCTION",
                            tool_name="accept_session_consent",
                            parameters={
                                "user_name": clean_user,
                                "risk_tolerance": entered_risk,
                                "profile_cap_usd": collar_sel["profile_cap_usd"],
                                "max_trades_per_day": st.session_state.max_trades_per_day,
                            },
                            response={"consent": "accepted"},
                        ),
                    )
                )

                rt = get_runtime()
                rt.run_coro(
                    _ensure_adk_session_async(
                        rt,
                        user_id=st.session_state.client_id,
                        session_id=st.session_state.session_id,
                        initial_state={
                            "user:human_name": clean_user,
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
                            f"Welcome, **{clean_user}**. Your advisory session is active with a "
                            f"**{entered_risk.title()}** risk profile (**${collar_sel['profile_cap_usd']:,.0f}** "
                            f"per-order Price Collar) and a **{st.session_state.max_trades_per_day} trades/day** quota.\n\n"
                            "Select a quick prompt above or ask me to review your live Alpaca portfolio."
                        ),
                    }
                )
                st.rerun()

    st.stop()


# ---------------------------------------------------------------------------
# 6. Active Session Context, Sidebar & Executive Summary Ribbon
# ---------------------------------------------------------------------------
rt = get_runtime()
store = get_audit_store()
ctrl_cfg = get_pre_trade_control_settings(st.session_state.risk_tolerance)
active_profile_cap: float = ctrl_cfg["profile_cap_usd"]
platform_max_cap: float = ctrl_cfg["max_notional_usd"]
all_tier_caps: dict[str, float] = ctrl_cfg["all_tier_caps"]
allowed_universe = sorted(ctrl_cfg["allowed_symbols"])
restricted_universe = sorted(ctrl_cfg["restricted_symbols"])
today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
trades_executed_today = store.count_executed_trades_today(
    session_id=st.session_state.session_id,
    client_id=st.session_state.client_id,
    utc_date_prefix=today_utc,
)

adv_ok = _is_a2a_healthy(
    os.getenv("ADVISORY_A2A_CARD_URL", "http://127.0.0.1:8001/.well-known/agent-card.json")
)
exec_ok = _is_a2a_healthy(
    os.getenv("EXECUTION_A2A_CARD_URL", "http://127.0.0.1:8002/.well-known/agent-card.json")
)

with st.sidebar:
    st.markdown("### 👤 User Profile & Controls")
    with st.form("profile_sidebar_form"):
        new_name = st.text_input("User Name", value=st.session_state.human_name)
        new_risk = st.selectbox(
            "Risk Profile (Dynamic Price Collar)",
            options=["conservative", "moderate", "aggressive"],
            index=["conservative", "moderate", "aggressive"].index(
                st.session_state.risk_tolerance
            ),
            format_func=lambda r: f"{r.title()} (${all_tier_caps[r]:,.0f} Cap)",
        )
        default_prefs = [
            t for t in st.session_state.preferred_tickers if t in allowed_universe
        ] or allowed_universe[:4]
        new_tickers = st.multiselect(
            "Preferred Tickers",
            options=allowed_universe,
            default=default_prefs,
        )
        new_max_trades = st.slider(
            "Daily Trade Limit",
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
        save_prof_btn = st.form_submit_button("Update Profile", use_container_width=True)

    if save_prof_btn:
        st.session_state.human_name = new_name.strip() or st.session_state.human_name
        st.session_state.risk_tolerance = new_risk
        st.session_state.preferred_tickers = new_tickers or ["VOO", "AAPL"]
        st.session_state.max_trades_per_day = int(new_max_trades)
        st.session_state.cash_target_pct = int(new_cash_pct)

        updated_collar = get_profile_price_collar(new_risk)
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
                        "user_name": st.session_state.human_name,
                        "risk_tolerance": st.session_state.risk_tolerance,
                        "profile_cap_usd": updated_collar["profile_cap_usd"],
                        "preferred_tickers": st.session_state.preferred_tickers,
                        "max_trades_per_day": st.session_state.max_trades_per_day,
                        "cash_target_pct": st.session_state.cash_target_pct,
                    },
                    response={"status": "saved"},
                ),
            )
        )
        st.rerun()

    st.divider()
    st.markdown("### 🔌 Siloed A2A Agent Topology")
    st.markdown(
        f"- **🧭 Wealth Orchestrator Agent**  \n"
        f"  <small style='color:#94a3b8'>🟢 Embedded Coordinator · Zero Keys</small>\n"
        f"- **📊 Allocation Advisory Agent**  \n"
        f"  <small style='color:#94a3b8'>{'🟢 Online (:8001 A2A · Read-Only)' if adv_ok else '🔴 Offline (:8001)'}</small>\n"
        f"- **⚡ Trade Execution Agent**  \n"
        f"  <small style='color:#94a3b8'>{'🟢 Online (:8002 A2A · Guardrailed)' if exec_ok else '🔴 Offline (:8002)'}</small>",
        unsafe_allow_html=True,
    )

    with st.expander("🔧 Technical Session Metadata"):
        st.caption(
            f"**User Name:** `{st.session_state.human_name}`  \n"
            f"**Client ID:** `{st.session_state.client_id}`  \n"
            f"**Session ID:** `{st.session_state.session_id}`  \n"
            f"**Model:** `{_active_model_label()}`"
        )

# Executive Summary Header & Ribbon
st.markdown("## 📈 Agentic Wealth Advisory & Guardrailed Execution")
agents_online_count = 1 + int(adv_ok) + int(exec_ok)
st.markdown(
    f"""
    <div class="exec-ribbon">
        <div>
            <div class="exec-pill-label">User Name</div>
            <div class="exec-pill-val">👤 {st.session_state.human_name}</div>
        </div>
        <div>
            <div class="exec-pill-label">Risk Profile & Price Collar</div>
            <div class="exec-pill-val">🛡️ {st.session_state.risk_tolerance.title()} · ${active_profile_cap:,.0f} Cap <span style="color:#94a3b8;font-weight:400;">(${platform_max_cap:,.0f} Max)</span></div>
        </div>
        <div>
            <div class="exec-pill-label">Daily Trade Limit</div>
            <div class="exec-pill-val">📊 {trades_executed_today} / {st.session_state.max_trades_per_day} Executed Today</div>
        </div>
        <div>
            <div class="exec-pill-label">Permitted Universe</div>
            <div class="exec-pill-val">🏦 {len(allowed_universe)} Equities & ETFs</div>
        </div>
        <div>
            <div class="exec-pill-label">Siloed A2A Agents</div>
            <div class="exec-pill-val">{'🟢' if agents_online_count == 3 else '🟡'} {agents_online_count}/3 Agents Online</div>
        </div>
    </div>
    """,
    unsafe_allow_html=True,
)

tab_chat, tab_alpaca, tab_controls, tab_traces, tab_audit = st.tabs(
    [
        "💬 Advisor Chat & Approval",
        "📊 Live Alpaca Portfolio",
        "🛡️ Deterministic Pre-Trade Controls",
        "🕸️ Live ADK Graph & Traces",
        "📜 Audit Trail",
    ]
)

# ===========================================================================
# TAB 1: ADVISOR CHAT, COLLAPSED JSON & HITL REVIEW-CYCLE QUICK REPLIES
# ===========================================================================
with tab_chat:
    q_col1, q_col2, q_col3 = st.columns(3)
    with q_col1:
        if st.button(
            f"💡 Review portfolio & suggest trade (≤ ${active_profile_cap:,.0f})",
            use_container_width=True,
        ):
            with st.spinner("Consulting Allocation Advisory Agent (:8001)..."):
                execute_chat_turn(
                    f"Hi, my User Name is {st.session_state.human_name}. Review my live Alpaca "
                    f"paper balance and open positions, and suggest one allocation trade within "
                    f"my {st.session_state.risk_tolerance} profile cap (${active_profile_cap:,.0f})."
                )
            st.rerun()
    with q_col2:
        if st.button(
            "🚫 Test Restricted List (Stage GME)",
            use_container_width=True,
        ):
            with st.spinner("Staging GME proposal to demonstrate Restricted List block..."):
                execute_chat_turn(
                    "Stage a proposal to buy 2 shares of GME at market so I can test our "
                    "Restricted List control."
                )
            st.rerun()
    with q_col3:
        over_cap_shares = max(2, int((active_profile_cap // 500) + 2))
        if st.button(
            f"🛑 Test Profile Collar (Buy {over_cap_shares} VOO > ${active_profile_cap:,.0f})",
            use_container_width=True,
        ):
            with st.spinner("Staging oversized VOO proposal to test Dynamic Price Collar..."):
                execute_chat_turn(
                    f"Stage a proposal to buy {over_cap_shares} shares of VOO at market so I can "
                    f"test my {st.session_state.risk_tolerance.title()} Price Collar cap (${active_profile_cap:,.0f})."
                )
            st.rerun()

    # Render Clean Executive Chat History (JSON collapsed into expandable card!)
    for msg in st.session_state.messages:
        avatar = "🧑‍💼" if msg["role"] == "user" else "🤖"
        with st.chat_message(msg["role"], avatar=avatar):
            st.markdown(msg["content"])
            json_blocks = msg.get("json_payloads") or []
            if json_blocks:
                with st.expander("📄 View Structured Trade Payload (JSON)", expanded=False):
                    for jb in json_blocks:
                        st.json(jb)
            if msg.get("tools"):
                st.caption(f"Agent actions: `{', '.join(msg['tools'])}`")

    adk_state = st.session_state.get("adk_state_snapshot") or {}
    proposed_order = adk_state.get("proposed_order")

    # -----------------------------------------------------------------------
    # Human-in-the-Loop Trade Ticket + Iterative Review-Cycle Quick Replies
    # -----------------------------------------------------------------------
    if isinstance(proposed_order, dict) and proposed_order.get("status") == "pending_approval":
        est_val = float(proposed_order.get("estimated_notional_usd", 0.0))
        within_cap = est_val <= active_profile_cap
        with st.container(border=True):
            st.markdown("#### ✍️ Human-in-the-Loop Trade Review Ticket")
            c1, c2, c3, c4 = st.columns(4)
            c1.metric("Order", f"{proposed_order['side'].upper()} {proposed_order['symbol']}")
            c2.metric("Quantity & Type", f"{proposed_order['quantity']} sh · {proposed_order['order_type'].upper()}")
            c3.metric("Live Quote", f"${proposed_order['latest_price']:,.2f}")
            c4.metric(
                f"Est. Value ({st.session_state.risk_tolerance.title()} Cap: ${active_profile_cap:,.0f})",
                f"${est_val:,.2f}",
                delta="Within Collar" if within_cap else f"Exceeds Cap by ${est_val - active_profile_cap:,.0f}",
                delta_color="normal" if within_cap else "inverse",
            )

            if proposed_order.get("rationale"):
                st.caption(f"**Advisory Rationale:** {proposed_order['rationale']}")
            st.caption(
                f"Proposal `{proposed_order['proposal_id']}` · "
                f"Approver User Name: **{st.session_state.human_name}**"
            )

            btn_approve, btn_reject = st.columns(2)
            with btn_approve:
                if st.button(
                    f"✅ Approve & Execute ({st.session_state.human_name})",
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
                                    "risk_tolerance": st.session_state.risk_tolerance,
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

                    with st.spinner("Validating 6 Pre-Trade Controls & executing via Trade Execution Agent (:8002)..."):
                        execute_chat_turn(
                            f"Approve and execute proposal {proposed_order['proposal_id']} "
                            f"({rec_label}) now via `trade_silo_agent`.",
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
                                rationale_summary="Rejected by user via review ticket.",
                            ),
                            human_action=AuditHumanAction(
                                approver_name=st.session_state.human_name,
                                approver_client_id=st.session_state.client_id,
                                action_type="TRADE_REJECTED",
                                approval_timestamp_utc=datetime.now(timezone.utc).isoformat(),
                            ),
                        )
                    )
                    with st.spinner("Cancelling staged proposal..."):
                        execute_chat_turn(
                            "Cancel the currently staged proposal.",
                            extra_state_delta={"proposed_order": None, "human_approval_token": None},
                        )
                    st.rerun()

            # Iterative HITL Review-Cycle Quick-Reply Options
            st.markdown("**Quick Review & Refinement Options:**")
            rc1, rc2, rc3, rc4 = st.columns(4)
            with rc1:
                if st.button("🔄 Alternative Ticker", use_container_width=True):
                    with st.spinner("Requesting alternative ticker recommendation..."):
                        execute_chat_turn(
                            f"Instead of {proposed_order['symbol']}, suggest a different permitted "
                            f"ticker aligned with my {st.session_state.risk_tolerance} profile "
                            f"within ${active_profile_cap:,.0f} and stage the new proposal."
                        )
                    st.rerun()
            with rc2:
                smaller_qty = max(1, int(float(proposed_order["quantity"]) // 2))
                if st.button(f"📉 Resize to {smaller_qty} Share(s)", use_container_width=True):
                    with st.spinner("Resizing staged trade proposal..."):
                        execute_chat_turn(
                            f"Update the staged proposal for {proposed_order['symbol']} to "
                            f"{smaller_qty} share(s) and re-stage it for my review."
                        )
                    st.rerun()
            with rc3:
                if st.button("🎯 Switch to Limit Order", use_container_width=True):
                    lim_px = round(float(proposed_order["latest_price"]), 2)
                    with st.spinner("Converting proposal to collared limit order..."):
                        execute_chat_turn(
                            f"Update the staged {proposed_order['symbol']} proposal to a limit "
                            f"order at ${lim_px:,.2f} (quantity {proposed_order['quantity']}) and re-stage."
                        )
                    st.rerun()
            with rc4:
                if st.button("📊 Explain Portfolio Impact", use_container_width=True):
                    with st.spinner("Analyzing pre/post-trade allocation impact..."):
                        execute_chat_turn(
                            f"Briefly explain how buying {proposed_order['quantity']} "
                            f"{proposed_order['symbol']} changes my cash vs. equity weight, while "
                            f"keeping the proposal staged for my approval."
                        )
                    st.rerun()

    elif st.session_state.last_control_blocked:
        with st.container(border=True):
            st.markdown("**🔁 Suggested Follow-Up After Guardrail Block:**")
            b1, b2 = st.columns(2)
            with b1:
                if st.button(
                    f"🔧 Resize Trade Within My ${active_profile_cap:,.0f} Cap",
                    type="primary",
                    use_container_width=True,
                ):
                    with st.spinner("Resizing trade to fit your Risk-Profile Price Collar..."):
                        execute_chat_turn(
                            f"Propose a compliant trade in a permitted ticker sized safely within "
                            f"my {st.session_state.risk_tolerance} cap of ${active_profile_cap:,.0f}."
                        )
                    st.rerun()
            with b2:
                if st.button("🧹 Clear & Review Portfolio", use_container_width=True):
                    st.session_state.last_control_blocked = False
                    with st.spinner("Refreshing portfolio summary..."):
                        execute_chat_turn("Summarize my current paper account cash and open positions.")
                    st.rerun()

    user_prompt = st.chat_input(
        f"Ask Wealth Orchestrator Agent ({st.session_state.human_name})..."
    )
    if user_prompt:
        with st.spinner("Coordinating ADK Agents..."):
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
            "Direct Alpaca Paper REST v2 feed (`https://paper-api.alpaca.markets/v2`) — "
            "**zero LLM calls, instant telemetry**."
        )
    with hdr_right:
        if st.button("🔄 Refresh Portfolio", use_container_width=True):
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
        k4.metric("Sandbox Status", f"{acct['status']} · Paper")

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
                hole=0.6,
                color_discrete_sequence=px.colors.qualitative.Bold,
            )
            fig_pie.update_layout(
                margin=dict(l=10, r=10, t=10, b=10),
                height=290,
                paper_bgcolor="rgba(0,0,0,0)",
                font_color="#e2e8f0",
                legend=dict(orientation="h", yanchor="bottom", y=-0.2),
            )
            st.plotly_chart(fig_pie, use_container_width=True)

        with pos_col:
            st.markdown("#### Open Holdings")
            if not dash["positions"]:
                st.info("Portfolio is currently 100% Cash. Approve a trade in Tab 1 to populate holdings.")
            else:
                pos_df = pd.DataFrame(dash["positions"]).rename(
                    columns={
                        "symbol": "Ticker",
                        "qty": "Shares",
                        "avg_entry_price": "Avg Cost ($)",
                        "current_price": "Live Price ($)",
                        "market_value": "Market Value ($)",
                        "unrealized_pl": "Unrealized P&L ($)",
                        "unrealized_pl_pct": "Return (%)",
                        "weight_pct": "Weight (%)",
                    }
                )
                st.dataframe(pos_df, use_container_width=True, hide_index=True)

        st.markdown("#### Recent Paper Orders")
        if not dash["orders"]:
            st.caption("No paper orders submitted yet.")
        else:
            ord_df = pd.DataFrame(dash["orders"])[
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
            ].rename(
                columns={
                    "submitted_at": "Submitted (UTC)",
                    "symbol": "Ticker",
                    "side": "Side",
                    "qty": "Order Qty",
                    "filled_qty": "Filled Qty",
                    "filled_avg_price": "Fill Price ($)",
                    "type": "Order Type",
                    "status": "Status",
                    "id": "Alpaca Order ID",
                }
            )
            st.dataframe(ord_df, use_container_width=True, hide_index=True)


# ===========================================================================
# TAB 3: DETERMINISTIC PRE-TRADE CONTROLS DASHBOARD
# ===========================================================================
with tab_controls:
    st.markdown("### 🛡️ Deterministic Pre-Trade Controls")
    st.caption(
        "Enforced deterministically in Python inside the isolated **Trade Execution Agent (`:8002`)** "
        "before any order reaches Alpaca."
    )

    r1c1, r1c2, r1c3 = st.columns(3)
    with r1c1:
        with st.container(border=True):
            st.markdown("#### 1. Executable Scope")
            st.caption(f"{len(allowed_universe)} Permitted ETFs & Equities:")
            st.markdown(" ".join(f"`{s}`" for s in allowed_universe))
    with r1c2:
        with st.container(border=True):
            st.markdown("#### 2. Restricted List")
            st.caption("Explicitly Prohibited (Overrides Executable Scope):")
            st.markdown(" ".join(f"🚫 `{s}`" for s in restricted_universe))
    with r1c3:
        with st.container(border=True):
            st.markdown(
                f"#### 3. Price Collars ({st.session_state.risk_tolerance.title()} Profile)"
            )
            st.metric(
                f"Active {st.session_state.risk_tolerance.title()} Order Cap",
                f"${active_profile_cap:,.0f}",
                delta=f"${platform_max_cap:,.0f} Max Invocation Ceiling · ±{ctrl_cfg['limit_collar_pct']:.0f}% Limit Collar",
                delta_color="off",
            )
            tier_lines = []
            for t_name, t_cap in all_tier_caps.items():
                marker = "🟢 **ACTIVE**" if t_name == st.session_state.risk_tolerance else "⚪"
                tier_lines.append(f"{marker} {t_name.title()}: `${t_cap:,.0f}`")
            st.caption(" · ".join(tier_lines))

    r2c1, r2c2, r2c3 = st.columns(3)
    with r2c1:
        with st.container(border=True):
            st.markdown("#### 4. Trade Limits (Daily Quota)")
            st.metric(
                "Session Trades Today",
                f"{trades_executed_today} / {st.session_state.max_trades_per_day}",
            )
            st.progress(
                min(1.0, trades_executed_today / max(1, int(st.session_state.max_trades_per_day)))
            )
    with r2c2:
        with st.container(border=True):
            st.markdown("#### 5. Human Approval Workflow")
            st.markdown(
                f"**Approver User Name:** `{st.session_state.human_name}`  \n"
                "Requires single-use HMAC-SHA256 approval proof bound to exact symbol, side, and share quantity."
            )
    with r2c3:
        with st.container(border=True):
            st.markdown("#### 6. Least-Privilege Credentials")
            st.markdown(
                "- **Wealth Orchestrator Agent**: `0` Brokerage Keys  \n"
                "- **Allocation Advisory Agent**: `7` Read-Only Tools  \n"
                "- **Trade Execution Agent**: `5` Scoped Order/Quote Tools"
            )

    st.divider()
    st.markdown("#### Latest Pre-Trade Control Scorecard")
    ctrl_events = store.query_records(event_type="PRE_TRADE_CONTROLS", limit=5)
    if not ctrl_events:
        st.info("No trade execution evaluations yet. Approve or test an order in Tab 1 to view the 6-check scorecard.")
    else:
        latest_ctrl = ctrl_events[0]
        p = latest_ctrl["payload"]
        st.caption(
            f"Record `{latest_ctrl['event_id']}` · `{latest_ctrl['timestamp_utc']}` · "
            f"Order: `{p.get('reasoning', {}).get('recommendation', '')}` · "
            f"User Name: `{latest_ctrl['human_name']}`"
        )
        score_rows = p.get("controls", [])
        if score_rows:
            st.dataframe(
                pd.DataFrame(score_rows)[
                    ["control_label", "status", "threshold", "observed", "message"]
                ].rename(
                    columns={
                        "control_label": "Pre-Trade Control",
                        "status": "Result",
                        "threshold": "Policy Rule",
                        "observed": "Observed Value",
                        "message": "Evaluation Summary",
                    }
                ),
                use_container_width=True,
                hide_index=True,
            )


# ===========================================================================
# TAB 4: LIVE ADK AGENT GRAPH & TURN-LEVEL OPENTELEMETRY TRACES
# ===========================================================================
with tab_traces:
    st.markdown("### 🕸️ Live Multi-Agent Architecture Graph & Turn Traces")
    expand_silos = st.toggle(
        "Expand Remote A2A Agent Silos (`Allocation Advisory Agent :8001` & `Trade Execution Agent :8002`)",
        value=True,
    )
    dot_source = build_styled_agent_graph_dot(
        active_nodes=st.session_state.active_graph_nodes,
        active_edges=st.session_state.active_graph_edges,
        expand_silos=expand_silos,
    )
    st.graphviz_chart(dot_source, use_container_width=True)
    st.caption("Emerald-highlighted agents & tools indicate the active execution path from your most recent turn.")

    st.divider()
    st.markdown("#### Turn-Level OpenTelemetry Span Waterfall")
    if not st.session_state.turn_traces:
        st.info("Send a prompt in Tab 1 to capture live ADK & A2A OpenTelemetry spans.")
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

            with st.expander("🔍 View Raw OpenTelemetry Span Attributes (JSON)"):
                st.json(spans)


# ===========================================================================
# TAB 5: REDESIGNED EXECUTIVE AUDIT TRAIL (WITH 6-CATEGORY INTRO GUIDE)
# ===========================================================================
def _describe_audit_row(r: dict[str, Any]) -> tuple[str, str]:
    """Produce a plain-English `(summary_headline, outcome_badge)` for any audit record."""
    evt = r["event_type"]
    p = r["payload"]
    tc = p.get("tool_call", {})
    ha = p.get("human_action", {})
    ex = p.get("execution", {})
    rs = p.get("reasoning", {})

    if evt == "SESSION_CONSENT":
        return f"Session started & consent accepted by {r['human_name']}", "🔐 Consent Logged"
    if evt == "INVESTOR_PROFILE_UPDATED":
        params = tc.get("parameters", {})
        rk = str(params.get("risk_tolerance", "")).title()
        return f"Updated profile ({rk} risk, max {params.get('max_trades_per_day', 5)} trades/day)", "⚙️ Saved"
    if evt == "MCP_TOOL_CALL":
        return f"Invoked Alpaca MCP tool `{tc.get('tool_name', '')}`", "✅ Completed"
    if evt == "A2A_CALL":
        dur = tc.get("duration_ms")
        dur_str = f" ({dur:.0f} ms)" if isinstance(dur, (int, float)) else ""
        return f"Delegated task over A2A to {_AGENT_DISPLAY_NAMES.get(r['agent_id'], r['agent_id'])}{dur_str}", "🔗 Delegated"
    if evt == "PROPOSAL_STAGED":
        return f"Staged proposal: {rs.get('recommendation', '')}", "⏳ Pending Approval"
    if evt == "HUMAN_ACTION":
        act = ha.get("action_type", "")
        if act == "TRADE_APPROVED":
            return f"{r['human_name']} approved {rs.get('recommendation', 'trade')}", "✅ Approved (HMAC)"
        return f"{r['human_name']} rejected/cancelled {rs.get('recommendation', 'proposal')}", "❌ Rejected"
    if evt == "PRE_TRADE_CONTROLS":
        ctrls = p.get("controls", [])
        passed_n = sum(1 for c in ctrls if c.get("passed"))
        if passed_n == len(ctrls) and ctrls:
            return f"All {passed_n}/{len(ctrls)} Pre-Trade Controls passed for {rs.get('recommendation', '')}", "✅ 6/6 Passed"
        return f"Blocked ({passed_n}/{len(ctrls)} passed): {ex.get('errors', '')[:80]}", "🛑 Blocked"
    if evt == "ORDER_EXECUTION":
        oid = ex.get("order_id", "")
        st_txt = str(ex.get("status", "submitted")).upper()
        return f"{rs.get('recommendation', 'Order')} -> Alpaca Order `{oid[:12]}`", f"⚡ {st_txt}"
    if evt == "PROMPT_GUARDRAIL_BLOCK":
        return f"Blocked restricted phrase: '{tc.get('parameters', {}).get('blocked_phrase', '')}'", "🚫 Blocked"
    return evt, "ℹ️ Logged"


with tab_audit:
    st.markdown("### 📜 Audit Trail")

    # 1. Introductory Guide Explaining How to Read & Navigate the 6-Category Compliance Records
    with st.container(border=True):
        st.markdown("#### 🧭 How to Navigate the Audit Trail & 6-Category Compliance Records")
        st.markdown(
            "Every action across your session—from initial consent and read-only portfolio lookups to "
            "human trade approvals and Alpaca order fills—is permanently recorded in an **append-only, "
            "SHA-256 hash-chained ledger** (updates and deletions are blocked at the database layer).\n\n"
            "**How to use this view:**\n"
            "1. **Filter & Scan**: Use the filters below to focus on **Key Decisions & Executions** (recommended for "
            "executives) or **All Technical Events** (includes individual MCP/A2A calls), then scan the **Activity Summary Table**.\n"
            "2. **Expand Any Record (`Drill-Down: 6-Category Compliance Records`)**: Click any event card below the table "
            "to inspect its structured compliance evidence across six standardized pillars:"
        )
        g1, g2, g3 = st.columns(3)
        g1.markdown(
            "- **1. Identity**: *Who acted* (`User Name`, Agent, LLM Model, Session ID)\n"
            "- **2. Reasoning**: *Why it was proposed* (Trade ticket & advisory rationale)"
        )
        g2.markdown(
            "- **3. Tool & A2A Calls**: *System I/O* (Exact MCP/A2A tool name, inputs & latency)\n"
            "- **4. Pre-Trade Controls**: *Policy check* (Pass/Fail results for all 6 guardrails)"
        )
        g3.markdown(
            "- **5. Human Action**: *Sign-off proof* (Approver `User Name`, decision & HMAC timestamp)\n"
            "- **6. Execution**: *Brokerage outcome* (Alpaca Paper venue, Order ID, fills or errors)"
        )

    # 2. Cryptographic Integrity Bar & Filters
    integrity = store.verify_integrity()
    b_col1, b_col2, b_col3 = st.columns([2.2, 2, 0.8])
    with b_col1:
        if integrity["valid"]:
            st.success(
                f"🔐 Ledger Integrity Verified · {integrity['total_records']} Tamper-Proof Records"
            )
        else:
            st.error(
                f"⚠️ Tamper Detected at Record #{integrity['broken_at_seq_id']}: {integrity['reason']}"
            )
    with b_col2:
        st.caption(
            f"**Storage:** Append-Only SQLite `WAL` + SHA-256 Chain  \n"
            f"**Latest Chain Hash:** `{integrity['head_hash'][:24]}...`"
        )
    with b_col3:
        st.button("🔍 Verify", use_container_width=True)

    f_col1, f_col2, f_col3 = st.columns([1.2, 1.3, 0.9])
    with f_col1:
        scope_filter = st.radio(
            "Session Scope",
            options=["Current Session", "All Sessions"],
            horizontal=True,
        )
    with f_col2:
        view_preset = st.selectbox(
            "Activity Filter",
            options=[
                "Executive View (Decisions, Controls & Orders)",
                "All Events (Include Low-Level MCP & A2A Calls)",
                "Only Pre-Trade Control Checks",
                "Only Executed Orders",
                "Only User Approvals & Consent",
            ],
        )

    raw_records = store.query_records(
        session_id=st.session_state.session_id if scope_filter == "Current Session" else None,
        limit=200,
    )

    if view_preset == "Executive View (Decisions, Controls & Orders)":
        records = [
            r for r in raw_records if r["event_type"] not in ("MCP_TOOL_CALL", "A2A_CALL")
        ]
    elif view_preset == "Only Pre-Trade Control Checks":
        records = [r for r in raw_records if r["event_type"] == "PRE_TRADE_CONTROLS"]
    elif view_preset == "Only Executed Orders":
        records = [r for r in raw_records if r["event_type"] == "ORDER_EXECUTION"]
    elif view_preset == "Only User Approvals & Consent":
        records = [
            r for r in raw_records if r["event_type"] in ("SESSION_CONSENT", "HUMAN_ACTION")
        ]
    else:
        records = raw_records

    with f_col3:
        jsonl_blob = "\n".join(json.dumps(r["payload"], default=str) for r in records)
        st.download_button(
            "⬇️ Export JSONL",
            data=jsonl_blob,
            file_name=f"audit_trail_{st.session_state.session_id}.jsonl",
            mime="application/jsonl",
            use_container_width=True,
        )

    if not records:
        st.info("No audit records match the selected filter yet.")
    else:
        # 3. Clean Scannable Executive Summary Table
        table_rows = []
        for r in records:
            headline, badge = _describe_audit_row(r)
            ts_short = r["timestamp_utc"].replace("T", " ")[:19] + " UTC"
            table_rows.append(
                {
                    "#": r["seq_id"],
                    "Time": ts_short,
                    "Category": _EVENT_FRIENDLY_LABELS.get(r["event_type"], r["event_type"]),
                    "Summary": headline,
                    "User Name": r["human_name"] or "—",
                    "Agent / Component": _AGENT_DISPLAY_NAMES.get(r["agent_id"], r["agent_id"]),
                    "Outcome": badge,
                }
            )
        st.dataframe(pd.DataFrame(table_rows), use_container_width=True, hide_index=True)

        # 4. Readable 6-Category Compliance Cards (No Raw Null-Heavy JSON Walls)
        st.markdown("#### Drill-Down: 6-Category Compliance Records")
        st.caption(
            "Click any record below to view its structured 6-category compliance breakdown. "
            "Raw cryptographic JSON and SHA-256 hashes are available inside each card's technical toggle."
        )

        for r in records[:25]:
            p = r["payload"]
            headline, badge = _describe_audit_row(r)
            ts_short = r["timestamp_utc"].replace("T", " ")[:19] + " UTC"
            card_title = (
                f"Record #{r['seq_id']} · {badge} · {headline} — ({ts_short})"
            )
            with st.expander(card_title, expanded=False):
                id_blk = p.get("identity", {})
                rs_blk = p.get("reasoning", {})
                tc_blk = p.get("tool_call", {})
                ct_blk = p.get("controls", [])
                ha_blk = p.get("human_action", {})
                ex_blk = p.get("execution", {})

                col_a, col_b = st.columns(2)
                with col_a:
                    st.markdown("**1. Identity**")
                    st.markdown(
                        f"- **User Name:** `{id_blk.get('human_name') or '—'}`\n"
                        f"- **Agent:** `{_AGENT_DISPLAY_NAMES.get(id_blk.get('agent_id', ''), id_blk.get('agent_id', '—'))}`\n"
                        f"- **Model:** `{id_blk.get('model_name', '—')}`\n"
                        f"- **Session / Client:** `{id_blk.get('session_id', '—')}` · `{id_blk.get('client_id', '—')}`"
                    )

                    st.markdown("**2. Reasoning**")
                    if rs_blk.get("recommendation") or rs_blk.get("rationale_summary"):
                        st.markdown(
                            f"- **Recommendation:** `{rs_blk.get('recommendation') or '—'}`\n"
                            f"- **Rationale:** {rs_blk.get('rationale_summary') or '—'}"
                        )
                    else:
                        st.caption("— Not applicable for this event type.")

                    st.markdown("**5. Human Action**")
                    if ha_blk.get("action_type") and ha_blk.get("action_type") != "NONE":
                        st.markdown(
                            f"- **Approver User Name:** `{ha_blk.get('approver_name') or '—'}`\n"
                            f"- **Decision:** `{ha_blk.get('action_type')}`\n"
                            f"- **Timestamp:** `{ha_blk.get('approval_timestamp_utc') or '—'}`\n"
                            f"- **HMAC Signature Verified:** `{'Yes' if ha_blk.get('signature_verified') else 'N/A'}`"
                        )
                    else:
                        st.caption("— Automated agent/system step (no human sign-off on this event).")

                with col_b:
                    st.markdown("**3. Tool & A2A Calls**")
                    if tc_blk.get("tool_name"):
                        dur_val = tc_blk.get("duration_ms")
                        dur_txt = f" · `{dur_val:.1f} ms`" if isinstance(dur_val, (int, float)) else ""
                        st.markdown(
                            f"- **Type & Tool:** `{tc_blk.get('call_type', 'FUNCTION')}` -> `{tc_blk.get('tool_name')}`{dur_txt}"
                        )
                    else:
                        st.caption("— No tool invocation recorded.")

                    st.markdown("**4. Pre-Trade Controls**")
                    if ct_blk:
                        for c_item in ct_blk:
                            icon = "✅" if c_item.get("passed") else "🛑"
                            st.markdown(
                                f"- {icon} **{c_item.get('control_label')}**: `{c_item.get('observed')}`"
                            )
                    else:
                        st.caption("— Evaluated only when an order hits Trade Execution Agent (:8002).")

                    st.markdown("**6. Execution**")
                    if ex_blk.get("order_id") or ex_blk.get("status") or ex_blk.get("errors"):
                        st.markdown(
                            f"- **Venue:** `{ex_blk.get('venue', 'ALPACA_PAPER')}`\n"
                            f"- **Order ID:** `{ex_blk.get('order_id') or '—'}` · **Status:** `{ex_blk.get('status') or '—'}`\n"
                            + (f"- **Fills:** `{json.dumps(ex_blk['fills'])}`\n" if ex_blk.get("fills") else "")
                            + (f"- **Block / Error:** {ex_blk['errors']}" if ex_blk.get("errors") else "")
                        )
                    else:
                        st.caption("— No brokerage order submitted on this step.")

                with st.expander("🔍 View Raw Cryptographic JSON & SHA-256 Hash Link", expanded=False):
                    st.json(
                        {
                            "event_id": r["event_id"],
                            "correlation_id": r["correlation_id"],
                            "prev_hash": r["prev_hash"],
                            "record_hash": r["record_hash"],
                            "payload": p,
                        }
                    )
