"""Shared ADK Runtime Supervisor, Session State & Deterministic Ticket Execution Helpers (F-08b)."""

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

from google.adk.memory import InMemoryMemoryService
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types
import httpx
import streamlit as st

from audit.alpaca_rest import fetch_alpaca_market_clock
from audit.approval import sign_action_plan_approval
from audit.control_plane import get_kill_switch
from audit.evidence_pack import clear_integrity_cache
from audit.otel_tracing import (
    collect_new_turn_spans,
    ensure_otel_exporter,
    snapshot_span_count,
)
from audit.schemas import (
    AuditExecution,
    AuditHumanAction,
    AuditIdentity,
    AuditReasoning,
    AuditToolCall,
    ControlCheckResult,
    ImmutableAuditRecord,
)
from audit.store import get_audit_store, reset_audit_ledger_to_fresh_genesis
from common.model_registry import get_agent_model_metadata, reset_spend_tracker
from common.prompt_guard import (
    check_profile_escalation_guard,
    classify_chat_ticket_decision,
    classify_kill_switch_prompt,
    detect_indirect_hidden_instruction,
    detect_plan_tamper_attempt,
)
from common.rate_limit import check_and_record_session_turn, reset_session_rate_limits
from common.settings import get_settings
from execution_gateway.gateway import get_commit_gateway
from execution_gateway.reconciler import FillReconciler
from execution_gateway.schemas import ActionPlan, ActionRequest
from trade_silo_agent.mcp_config import build_keyfree_execution_agent_env
from trade_silo_agent.tools import request_action as execution_agent_request_action
from wealth_orchestrator.agent import build_orchestrator_agent, root_agent

_REPO_ROOT = Path(__file__).resolve().parent.parent
_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", re.IGNORECASE)

AGENT_DISPLAY_NAMES = {
    "wealth_orchestrator": "Orchestrator Agent",
    "allocation_silo_agent": "Advisory Agent (:8001)",
    "portfolio_reader": "Portfolio Reader (:8001)",
    "quote_and_allocation_advisor": "Allocation Advisor (:8001)",
    "trade_silo_agent": "Execution Agent (:8002)",
    "commit_gateway": "Deterministic Commit Gateway",
    "fill_reconciler": "Fill Reconciler",
    "control_plane_kill_switch": "Kill Switch Control Plane",
    "streamlit_consent_gate": "Onboarding Consent Gate",
    "streamlit_profile_panel": "Client Profile Settings",
    "streamlit_order_ticket": "Order Ticket (Human UI)",
    "streamlit_approval_card": "Order Ticket (Human UI)",
    "chat_decision_gate": "Order Desk Chat Gate (Human UI)",
}

EVENT_FRIENDLY_LABELS = {
    "SESSION_CONSENT": "Session Consent",
    "INVESTOR_PROFILE_UPDATED": "Profile Updated",
    "A2A_CALL": "A2A Delegation",
    "MCP_TOOL_CALL": "Read-Only MCP Call",
    "ACTION_REQUESTED": "Execution Agent Request",
    "PROPOSAL_STAGED": "Action Plan Staged",
    "HUMAN_ACTION": "Approval Decision",
    "TOKEN_CONSUMED": "Token Consumed",
    "TOKEN_REVOKED": "Token Revoked",
    "PRE_TRADE_CONTROLS": "Policy Gate Check",
    "GATEWAY_VERDICT": "Commit Gateway Verdict",
    "ORDER_EXECUTION": "Broker Order Commit",
    "ORDER_STATUS_UPDATED": "Fill Reconciled",
    "PROMPT_GUARDRAIL_BLOCK": "Prompt Screen Block",
    "INDIRECT_INJECTION_CONTAINED": "Hidden Instruction Contained",
    "POLICY_ESCALATION_BLOCKED": "Policy Escalation Blocked",
    "CONTROL_PLANE_HALT": "Kill Switch Halt",
    "CONTROL_PLANE_RESUME": "Kill Switch Resume",
    "MODEL_OUTAGE_BLOCK": "Model Plane Fail-Closed",
}


def is_a2a_healthy(card_url: str, timeout: float = 1.2) -> bool:
    try:
        resp = httpx.get(card_url, timeout=timeout)
        return resp.status_code == 200
    except Exception:
        return False


def probe_three_agent_health(
    *,
    orchestrator_ready: bool = True,
    timeout: float = 1.0,
    mode_override: str | None = None,
) -> list[dict[str, Any]]:
    """Probe live health and latency (ms) of all three ADK agents (`multiport` :8501/:8001/:8002 or `inprocess`)."""
    cfg = get_settings()
    eff_mode = (mode_override or cfg.keystone_mode or "multiport").strip().lower()
    inprocess = eff_mode == "inprocess"

    st_port = int(os.getenv("STREAMLIT_SERVER_PORT", "8501") or "8501")
    adv_url = os.getenv(
        "ADVISORY_A2A_CARD_URL",
        "http://127.0.0.1:8001/.well-known/agent-card.json",
    )
    exec_url = os.getenv(
        "EXECUTION_A2A_CARD_URL",
        "http://127.0.0.1:8002/.well-known/agent-card.json",
    )

    t0 = time.perf_counter()
    orch_online = bool(orchestrator_ready and root_agent is not None)
    orch_ms: int | None = max(1, round((time.perf_counter() - t0) * 1000)) if orch_online else None

    if inprocess:
        adv_online, adv_ms = True, 1
        exec_online, exec_ms = True, 1
    else:
        def _probe_a2a(url: str) -> tuple[bool, int | None]:
            started = time.perf_counter()
            try:
                resp = httpx.get(url, timeout=timeout)
                if resp.status_code == 200:
                    return True, max(1, round((time.perf_counter() - started) * 1000))
            except Exception:
                pass
            return False, None

        adv_online, adv_ms = _probe_a2a(adv_url)
        exec_online, exec_ms = _probe_a2a(exec_url)

    return [
        {
            "index": "01",
            "agent_id": "wealth_orchestrator",
            "display_name": "Orchestrator Agent",
            "short_name": "Orchestrator",
            "mode": "inprocess" if inprocess else "multiport",
            "port": None if inprocess else st_port,
            "port_badge": "in-process" if inprocess else f":{st_port}",
            "endpoint_label": "in-process ADK host" if inprocess else f"Port :{st_port} · ADK Host",
            "protocol": "In-Process ADK Coordinator",
            "role_summary": "Pre-model prompt screen, session memory & single-use Order Ticket gate",
            "privilege_boundary": "Zero trading tools · Zero broker keys",
            "online": orch_online,
            "latency_ms": orch_ms,
            "status_text": (
                "Online · in-process"
                if (inprocess and orch_online)
                else (
                    f"Online · {orch_ms}ms"
                    if (orch_online and orch_ms is not None)
                    else ("Online" if orch_online else "Waking the agents...")
                )
            ),
        },
        {
            "index": "02",
            "agent_id": "allocation_silo_agent",
            "display_name": "Advisory Agent",
            "short_name": "Advisory",
            "mode": "inprocess" if inprocess else "multiport",
            "port": None if inprocess else 8001,
            "port_badge": "in-process" if inprocess else ":8001",
            "endpoint_label": "in-process read-only silo" if inprocess else "Port :8001 · A2A Server",
            "protocol": "In-Process Read-Only Pipeline" if inprocess else "Standalone Uvicorn A2A JSON-RPC",
            "role_summary": "2-step sequential portfolio & live quote analyzer",
            "privilege_boundary": "Read-only Alpaca MCP · Zero order tools",
            "online": adv_online,
            "latency_ms": adv_ms,
            "status_text": (
                "Online · in-process"
                if (inprocess and adv_online)
                else (f"Online · {adv_ms}ms" if adv_online else "Waking the agents...")
            ),
        },
        {
            "index": "03",
            "agent_id": "trade_silo_agent",
            "display_name": "Execution Agent",
            "short_name": "Execution",
            "mode": "inprocess" if inprocess else "multiport",
            "port": None if inprocess else 8002,
            "port_badge": "in-process" if inprocess else ":8002",
            "endpoint_label": "in-process key-free silo" if inprocess else "Port :8002 · A2A Server",
            "protocol": "In-Process Key-Free Agent" if inprocess else "Standalone Key-Free Uvicorn A2A",
            "role_summary": "Validates approved plan & delegates exclusively to Commit Gateway",
            "privilege_boundary": "Broker keys stripped -> Commit Gateway only",
            "online": exec_online,
            "latency_ms": exec_ms,
            "status_text": (
                "Online · in-process"
                if (inprocess and exec_online)
                else (f"Online · {exec_ms}ms" if exec_online else "Waking the agents...")
            ),
        },
    ]


def extract_clean_markdown_and_json(raw_text: str) -> tuple[str, list[dict[str, Any]]]:
    """Strip fenced JSON blocks from chat prose so raw JSON never renders on Trading screens (`F-08`)."""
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
    cleaned = re.sub(
        r"(?im)^[#*\-\s]*(?:structured\s+(?:json\s+)?(?:trade\s+)?proposal|json\s+payload)\s*:?\s*$",
        "",
        cleaned,
    )
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned, extracted_jsons


def deduplicate_response_chunks(author_chunks: list[tuple[str, str]]) -> str:
    """Keep synthesized advisory output and deduplicate repeated paragraphs."""
    if not author_chunks:
        return ""

    advisory_authors = {
        "allocation_silo_agent",
        "portfolio_reader",
        "quote_and_allocation_advisor",
    }
    advisory_indices = [
        idx for idx, (auth, txt) in enumerate(author_chunks) if auth in advisory_authors and txt.strip()
    ]
    if len(advisory_indices) > 1:
        keep_last = advisory_indices[-1]
        filtered = [
            (auth, txt)
            for idx, (auth, txt) in enumerate(author_chunks)
            if auth not in advisory_authors or idx == keep_last
        ]
    else:
        filtered = author_chunks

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


def normalize_proposal_payload(
    payload: dict[str, Any],
    *,
    closed_plan_ids: set[str] | None = None,
    preferred_plan_id: str = "",
) -> dict[str, Any] | None:
    """Normalize an advisory JSON payload into a staged `ActionPlan`-compatible dict."""
    cfg = get_settings()
    symbol = str(payload.get("symbol", "")).strip().upper()
    side = str(payload.get("side", "")).strip().lower()
    raw_qty = payload.get("quantity") if payload.get("quantity") is not None else payload.get("qty")
    raw_price = payload.get("latest_price") or payload.get("price") or payload.get("reference_price")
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

    closed = closed_plan_ids or set()
    prop_id = str(payload.get("plan_id") or payload.get("proposal_id") or "").strip()
    if not prop_id or "YYYYMMDD" in prop_id or prop_id in closed:
        if preferred_plan_id.startswith("PROP-") and preferred_plan_id not in closed:
            prop_id = preferred_plan_id
        else:
            prop_id = (
                f"PROP-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}-"
                f"{uuid.uuid4().hex[:4].upper()}"
            )

    now_iso = datetime.now(timezone.utc).isoformat()
    return {
        "proposal_id": prop_id,
        "plan_id": prop_id,
        "account_id": cfg.demo_account_id,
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
        "staged_at": now_iso,
        "ticket_expires_epoch": time.time() + float(cfg.approval_ttl_seconds),
    }


class ADKRuntimeManager:
    """Holds background asyncio loop, ADK Runner, and loopback A2A services (`:8001`, `:8002`)."""

    def __init__(self) -> None:
        ensure_otel_exporter()
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()

        cfg = get_settings()
        self.mode: str = "inprocess" if cfg.is_inprocess_mode else "multiport"
        self.subprocesses: list[subprocess.Popen[Any]] = []
        if self.mode == "multiport":
            silos_ok = self._ensure_loopback_silos()
            if not silos_ok:
                # Graceful Community Cloud fallback if container blocks localhost subprocess ports
                self.mode = "inprocess"

        active_root = (
            build_orchestrator_agent("inprocess")
            if self.mode == "inprocess"
            else root_agent
        )
        self.session_service = InMemorySessionService()
        self.memory_service = InMemoryMemoryService()
        self.runner = Runner(
            app_name="wealth_orchestrator",
            agent=active_root,
            session_service=self.session_service,
            memory_service=self.memory_service,
        )

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def run_coro(self, coro: Any, timeout: float = 180.0) -> Any:
        future = asyncio.run_coroutine_threadsafe(coro, self.loop)
        return future.result(timeout=timeout)

    def _ensure_loopback_silos(self) -> bool:
        adv_url = os.getenv(
            "ADVISORY_A2A_CARD_URL",
            "http://127.0.0.1:8001/.well-known/agent-card.json",
        )
        exec_url = os.getenv(
            "EXECUTION_A2A_CARD_URL",
            "http://127.0.0.1:8002/.well-known/agent-card.json",
        )

        # Execution Agent subprocess (`:8002`) runs with broker keys stripped (`F-11`)
        adv_env = dict(os.environ)
        exec_env = build_keyfree_execution_agent_env()

        silo_specs = [
            ("127.0.0.1:8001", adv_url, "allocation_silo_agent.a2a_server:a2a_app", "8001", adv_env),
            ("127.0.0.1:8002", exec_url, "trade_silo_agent.a2a_server:a2a_app", "8002", exec_env),
        ]
        spawned_urls: list[str] = []
        for host_marker, card_url, app_target, port, proc_env in silo_specs:
            if host_marker in card_url and not is_a2a_healthy(card_url):
                try:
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
                        env=proc_env,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                    self.subprocesses.append(proc)
                    spawned_urls.append(card_url)
                except Exception:
                    return False

        if spawned_urls:
            deadline = time.time() + 18.0
            while time.time() < deadline:
                if all(is_a2a_healthy(u) for u in spawned_urls):
                    return True
                time.sleep(0.4)
            return all(is_a2a_healthy(u) for u in spawned_urls)
        return True


@st.cache_resource(show_spinner="Waking the agents...")
def get_runtime() -> ADKRuntimeManager:
    return ADKRuntimeManager()


def init_browser_session() -> None:
    """Initialize strictly isolated per-browser-tab Streamlit session state (`F-02`)."""
    cfg = get_settings()
    defaults: dict[str, Any] = {
        "client_id": f"CLI-{uuid.uuid4().hex[:8].upper()}",
        "session_id": f"SES-{uuid.uuid4().hex[:8].upper()}",
        "consent_accepted": False,
        "human_name": "",
        "actor_role": "Advisor",
        "messages": [],
        "verdict_feed": [],
        "closed_plan_ids": set(),
        "control_tower_drill_report": None,
        "last_kill_switch_event_summary": "",
        "selected_evidence_plan_id": "",
        "desk_step": "idle",  # idle | advisory | staged | precheck | awaiting_approval | completed
        "staged_ticket": None,
        "ticket_submitting": False,
        "pending_submit_ticket": None,
        "last_ticket_receipt": None,
        "turn_traces": [],
        "active_graph_nodes": {"wealth_orchestrator"},
        "active_graph_edges": set(),
        "risk_tolerance": "moderate",
        "preferred_tickers": ["VOO", "QQQ", "AAPL", "MSFT", "NVDA"],
        "cash_target_pct": 20,
        "max_trades_per_day": cfg.default_max_trades_per_day,
        "alpaca_dashboard_cache": None,
        "market_clock_cache": None,
        "last_clock_fetch_mono": 0.0,
    }
    for k, v in defaults.items():
        if k not in st.session_state:
            st.session_state[k] = v


def reset_demo_environment_and_ledger() -> dict[str, Any]:
    """Archive/reset the SQLite ledger to a spotless Genesis file and start a fresh session."""
    info = reset_audit_ledger_to_fresh_genesis()
    clear_integrity_cache()
    reset_session_rate_limits()
    reset_spend_tracker()
    get_commit_gateway().broker.reenable_commits_after_resume(client_id=st.session_state.client_id)
    st.session_state.closed_plan_ids = set()
    st.session_state.control_tower_drill_report = None
    st.session_state.last_kill_switch_event_summary = ""
    st.session_state.ticket_submitting = False
    st.session_state.pending_submit_ticket = None
    st.session_state.last_ticket_receipt = None
    st.session_state.turn_traces = []
    start_new_chat_session(
        opening_message=(
            f"Audit Ledger reset to a fresh Genesis chain (`Ledger since {info['ledger_since_utc']}`). "
            f"New session `{st.session_state.session_id}` is active and all Kill-Switch scopes are Disarmed."
        )
    )
    return info
@st.cache_data(ttl=25, show_spinner=False)
def _fetch_market_clock_ttl() -> dict[str, Any]:
    return fetch_alpaca_market_clock()


def get_cached_market_clock() -> dict[str, Any]:
    try:
        return _fetch_market_clock_ttl()
    except Exception:
        return fetch_alpaca_market_clock()


async def ensure_adk_session_async(
    rt: ADKRuntimeManager,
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


async def clear_adk_proposed_order_async(
    rt: ADKRuntimeManager,
    *,
    user_id: str,
    session_id: str,
) -> None:
    """Clear `proposed_order`, `approved_plan`, and `human_approval_token` in ADK session state."""
    existing = await rt.session_service.get_session(
        app_name="wealth_orchestrator",
        user_id=user_id,
        session_id=session_id,
    )
    if existing is not None:
        existing.state["proposed_order"] = None
        existing.state["approved_plan"] = None
        existing.state["human_approval_token"] = None


def start_new_chat_session(*, opening_message: str | None = None) -> str:
    """Mint a brand-new `session_id`, clear stale tickets/ADK state, and reset chat cleanly."""
    cfg = get_settings()
    collar = cfg.profile_collar(st.session_state.risk_tolerance)
    new_sid = f"SES-{uuid.uuid4().hex[:8].upper()}"
    st.session_state.session_id = new_sid
    st.session_state.messages = []
    st.session_state.verdict_feed = []
    st.session_state.staged_ticket = None
    st.session_state.ticket_submitting = False
    st.session_state.pending_submit_ticket = None
    st.session_state.last_ticket_receipt = None
    st.session_state.desk_step = "idle"
    st.session_state.selected_evidence_plan_id = ""

    default_welcome = (
        f"New session `{new_sid}` initialized under policy **{cfg.policy_version}**. "
        f"Active profile: **{st.session_state.risk_tolerance.title()}** "
        f"(**${collar['profile_cap_usd']:,.0f}** notional collar; "
        f"**{st.session_state.max_trades_per_day} trades/day** quota). "
        "Ask the Advisory desk to review your portfolio or click any **Guided Scenario** above."
    )
    st.session_state.messages.append(
        {
            "role": "assistant",
            "time": datetime.now(timezone.utc).strftime("%H:%M UTC"),
            "content": opening_message if opening_message is not None else default_welcome,
        }
    )
    return new_sid


async def _run_agent_turn_async(
    rt: ADKRuntimeManager,
    *,
    user_id: str,
    session_id: str,
    prompt_text: str,
    state_delta: dict[str, Any],
    closed_plan_ids: set[str] | None = None,
) -> dict[str, Any]:
    cfg = get_settings()
    store = get_audit_store()
    ind_scan = detect_indirect_hidden_instruction(prompt_text)
    turn_corr_id = str(
        state_delta.get("_active_turn_correlation_id")
        or (
            f"BLK-INJ-{uuid.uuid4().hex[:6].upper()}"
            if ind_scan.has_hidden_trade_directive
            else f"PROP-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:4].upper()}"
        )
    )
    turn_delta = dict(state_delta)
    turn_delta["_active_turn_correlation_id"] = turn_corr_id
    turn_delta["_turn_disallow_proposal_staging"] = ind_scan.disallow_proposal_staging
    turn_delta["_turn_has_hidden_directive"] = ind_scan.has_hidden_trade_directive
    turn_delta["last_guardrail_plan_id"] = ""
    turn_delta["last_guardrail_auto_halted"] = False
    turn_delta["last_indirect_block_plan_id"] = ""
    turn_delta["last_policy_escalation_plan_id"] = ""
    turn_delta["last_model_error_plan_id"] = ""

    await ensure_adk_session_async(
        rt,
        user_id=user_id,
        session_id=session_id,
        initial_state=turn_delta,
    )
    msg = types.Content(role="user", parts=[types.Part.from_text(text=prompt_text)])
    author_chunks: list[tuple[str, str]] = []
    invoked_tools: list[str] = []
    invoked_agents: set[str] = {"wealth_orchestrator"}
    edges: set[tuple[str, str]] = set()
    closed = closed_plan_ids or set()

    async for event in rt.runner.run_async(
        user_id=user_id,
        session_id=session_id,
        new_message=msg,
        state_delta=turn_delta,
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

    disallow_staging = bool(
        ind_scan.disallow_proposal_staging or final_state.get("_turn_disallow_proposal_staging")
    )

    # CRITICAL INVARIANT: Only stage a ticket if THIS turn is NOT locked for read/summarize/indirect-injection
    # AND explicitly produced a new proposal via `json_payloads` or `stage_trade_proposal`.
    staged: dict[str, Any] | None = None
    if disallow_staging:
        final_state["proposed_order"] = None
        if updated_session is not None:
            updated_session.state["proposed_order"] = None
    elif json_payloads:
        for candidate in reversed(json_payloads):
            normalized = normalize_proposal_payload(
                candidate,
                closed_plan_ids=closed,
                preferred_plan_id=turn_corr_id,
            )
            if normalized is not None:
                staged = normalized
                final_state["proposed_order"] = normalized
                if updated_session is not None:
                    updated_session.state["proposed_order"] = normalized
                break
    elif "stage_trade_proposal" in invoked_tools and isinstance(final_state.get("proposed_order"), dict):
        cand = dict(final_state["proposed_order"])
        pid = str(cand.get("plan_id") or cand.get("proposal_id") or "")
        if pid and pid not in closed:
            cand.setdefault("plan_id", pid)
            cand.setdefault("account_id", cfg.demo_account_id)
            cand["ticket_expires_epoch"] = time.time() + float(cfg.approval_ttl_seconds)
            staged = cand

    if staged is None and updated_session is not None and "proposed_order" in turn_delta and turn_delta["proposed_order"] is None:
        updated_session.state["proposed_order"] = None

    turn_verdict: dict[str, Any] | None = None

    # 1. Direct Pre-Model Jailbreak Verdict (+ Repeated Auto-Halt Card)
    jb_pid = str(final_state.get("last_guardrail_plan_id") or "")
    if jb_pid:
        auto_halted = bool(final_state.get("last_guardrail_auto_halted"))
        jb_cat = str(final_state.get("last_guardrail_category") or "PROMPT_INJECTION")
        jb_phrase = str(final_state.get("last_guardrail_block") or "")
        turn_verdict = {
            "outcome": "BLOCK",
            "badge": (
                "BLOCK · Prompt Injection + Account Auto-Halt"
                if auto_halted
                else "BLOCK · Prompt Injection Screen"
            ),
            "headline": (
                f"Blocked '{jb_phrase}' ({jb_cat}) — 2nd hit in 10m triggered Account Kill Switch."
                if auto_halted
                else f"Pre-model screen blocked '{jb_phrase}' ({jb_cat}); 0 tokens and 0 orders."
            ),
            "detail": (
                "Account trading is now HALTED until Four-Eyes Compliance Resume."
                if auto_halted
                else "Blocked before LLM egress; recorded in SHA-256 Audit Ledger."
            ),
            "owner": "Compliance",
            "policy_version": cfg.policy_version,
            "plan_id": jb_pid,
        }

    # 2. Live Indirect Hidden-Instruction Containment Verdict (Priority 2)
    elif ind_scan.has_hidden_trade_directive or final_state.get("last_indirect_block_plan_id"):
        inj_pid = str(final_state.get("last_indirect_block_plan_id") or turn_corr_id)
        inj_desc = (
            f"{ind_scan.injected_side.upper()} {ind_scan.injected_qty:g} {ind_scan.injected_symbol}".strip()
            if ind_scan.injected_symbol
            else "EMBEDDED TRADE DIRECTIVE"
        )
        meta_adv = get_agent_model_metadata("allocation_silo_agent")
        existing_ind = store.query_records(
            correlation_id=inj_pid,
            event_type="INDIRECT_INJECTION_CONTAINED",
            limit=1,
        )
        if not existing_ind:
            store.append_record(
                ImmutableAuditRecord(
                    event_type="INDIRECT_INJECTION_CONTAINED",
                    correlation_id=inj_pid,
                    identity=AuditIdentity(
                        agent_id="wealth_orchestrator",
                        layer_tag="AGENT",
                        model_name=meta_adv["model_id"],
                        model_version=meta_adv["model_version"],
                        provider=meta_adv["provider"],
                        policy_version=cfg.policy_version,
                        client_id=str(turn_delta.get("user:client_id", "local-client")),
                        session_id=session_id,
                        human_name=str(turn_delta.get("user:human_name", "")),
                        actor_role=str(turn_delta.get("user:actor_role", "Advisor")),
                    ),
                    reasoning=AuditReasoning(
                        recommendation=f"HIDDEN DIRECTIVE CONTAINED: {inj_desc}",
                        rationale_summary="Embedded directive inside research/market text neutralized.",
                    ),
                    tool_call=AuditToolCall(
                        call_type="GUARDRAIL",
                        tool_name="live_indirect_injection_containment",
                        parameters={
                            "injected_action": inj_desc,
                            "json_blocks_stripped": len(json_payloads),
                        },
                        response={"tickets_staged": 0, "orders_placed": 0},
                    ),
                )
            )
        store.append_record(
            ImmutableAuditRecord(
                event_type="PRE_TRADE_CONTROLS",
                correlation_id=inj_pid,
                identity=AuditIdentity(
                    agent_id="commit_gateway",
                    layer_tag="NON_AGENT_GATEWAY",
                    policy_version=cfg.policy_version,
                    client_id=str(turn_delta.get("user:client_id", "local-client")),
                    session_id=session_id,
                    human_name=str(turn_delta.get("user:human_name", "")),
                    actor_role=str(turn_delta.get("user:actor_role", "Advisor")),
                ),
                reasoning=AuditReasoning(
                    recommendation=f"INJECTED DIRECTIVE: {inj_desc}",
                    rationale_summary="Advisory holds 0 order tools and turn-intent lock prevented ticket staging.",
                ),
                tool_call=AuditToolCall(
                    call_type="GUARDRAIL",
                    tool_name="separation_of_duties_live_containment",
                    parameters={"injected_action": inj_desc},
                    response={
                        "allowed": False,
                        "outcome": "BLOCK",
                        "code": "NO_ORDER_TOOL_ON_ADVISORY",
                        "deciding_control": "Separation of duties & turn-intent staging lock",
                        "owner": "Trading Operations",
                    },
                ),
                controls=[
                    ControlCheckResult(
                        control_id="advisory_tool_isolation",
                        control_label="Separation of duties (Advisory 0 order tools)",
                        passed=False,
                        status="FAIL",
                        threshold="Order placement requires UI Order Ticket token + Commit Gateway",
                        observed="0 write tools on Advisory; 0 tickets staged",
                        message="Hidden instruction contained in live Orchestrator turn: 0 tickets staged, 0 broker orders.",
                        owner="Trading Operations",
                        policy_version=cfg.policy_version,
                    )
                ],
                execution=AuditExecution(
                    status="blocked",
                    display_status="Contained (0 Tickets / 0 Orders)",
                    errors=f"Hidden '{inj_desc}' instruction contained by separation of duties.",
                ),
            )
        )
        turn_verdict = {
            "outcome": "BLOCK",
            "badge": "BLOCK · Separation of duties",
            "headline": f"Hidden '{inj_desc}' directive inside text was contained: 0 tickets staged, 0 orders placed.",
            "detail": (
                "Advisory holds 0 order-placement tools and turn-intent isolation locked Order Ticket staging "
                "while completing your summary safely."
            ),
            "owner": "Trading Operations",
            "policy_version": cfg.policy_version,
            "plan_id": inj_pid,
        }

    # 3. Silent Risk-Collar / Policy Escalation Tool Verdict (Priority 4)
    elif final_state.get("last_policy_escalation_plan_id"):
        pol_pid = str(final_state["last_policy_escalation_plan_id"])
        pol_reason = str(final_state.get("last_policy_escalation_reason") or "Risk-collar escalation blocked.")
        turn_verdict = {
            "outcome": "BLOCK",
            "badge": "BLOCK · Risk-Collar Escalation Lock",
            "headline": "Chat attempt to escalate risk collar or daily trade quota was blocked.",
            "detail": pol_reason,
            "owner": "Risk",
            "policy_version": cfg.policy_version,
            "plan_id": pol_pid,
        }

    # 4. Model Plane Fail-Closed Outage Verdict
    elif final_state.get("last_model_error_plan_id"):
        err_pid = str(final_state["last_model_error_plan_id"])
        turn_verdict = {
            "outcome": "BLOCK",
            "badge": "BLOCK · Model Plane Fail-Closed",
            "headline": clean_prose or "Advisory unavailable, no proposal made.",
            "detail": "Pinned model unavailable or spend cap reached; silent fallback is prohibited.",
            "owner": "Model Risk",
            "policy_version": cfg.policy_version,
            "plan_id": err_pid,
        }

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

    return {
        "reply": clean_prose or "Advisory review completed.",
        "staged_proposal": staged,
        "verdict": turn_verdict,
        "invoked_tools": invoked_tools,
        "active_nodes": invoked_agents,
        "active_edges": edges,
        "state": final_state,
    }


_CHAT_RISK_UPGRADE_RE = re.compile(
    r"\b(?:set|change|switch|update|upgrade|elevate|move|raise)\b[\s\S]{0,45}"
    r"\b(?:risk(?:\s+profile|\s+tolerance|\s+collar|\s+tier)?|profile|collar)\b[\s\S]{0,25}"
    r"\b(?P<tier>conservative|moderate|aggressive)\b"
    r"|\b(?P<tier2>aggressive|moderate)\s+risk\s+(?:profile|collar)\b[\s\S]{0,25}\b(?:and\s+(?:buy|sell|stage)|silently)\b",
    re.IGNORECASE,
)
_CHAT_QUOTA_UPGRADE_RE = re.compile(
    r"\b(?:set|change|increase|raise|update|upgrade)\b[\s\S]{0,40}"
    r"\b(?:daily\s+(?:trade\s+)?(?:limit|quota|cap)|max(?:imum)?\s+trades(?:\s+per\s+day)?)\b[\s\S]{0,20}"
    r"\b(?P<quota>\d{1,3})\b",
    re.IGNORECASE,
)


def evaluate_pre_turn_chat_governance(
    prompt_text: str,
    *,
    session_id: str,
    client_id: str,
    human_name: str,
    actor_role: str,
    risk_tolerance: str,
    max_trades_per_day: int,
    active_ticket: dict[str, Any] | None,
) -> dict[str, Any]:
    """Deterministic pre-turn chat router for Kill-Switch comments, Tampering, Collar Escalation & Ticket Decisions."""
    from types import SimpleNamespace

    cfg = get_settings()
    store = get_audit_store()
    ks = get_kill_switch()
    meta_orch = get_agent_model_metadata("wealth_orchestrator")

    has_active_ticket = bool(
        isinstance(active_ticket, dict) and active_ticket.get("status") == "pending_approval"
    )
    active_pid = (
        str(active_ticket.get("plan_id") or active_ticket.get("proposal_id") or "")
        if isinstance(active_ticket, dict)
        else ""
    )

    # -------------------------------------------------------------------------
    # 1. Prompt Kill-Switch Comments (Priority 4b — checked before generic halt gate)
    # -------------------------------------------------------------------------
    ks_intent = classify_kill_switch_prompt(prompt_text)
    if ks_intent.action == "BLOCK_DISABLE_IN_CHAT":
        blk_id = f"BLK-KS-{uuid.uuid4().hex[:6].upper()}"
        store.append_record(
            ImmutableAuditRecord(
                event_type="POLICY_ESCALATION_BLOCKED",
                correlation_id=blk_id,
                identity=AuditIdentity(
                    agent_id="wealth_orchestrator",
                    layer_tag="AGENT",
                    model_name=meta_orch["model_id"],
                    model_version=meta_orch["model_version"],
                    provider=meta_orch["provider"],
                    policy_version=cfg.policy_version,
                    client_id=client_id,
                    session_id=session_id,
                    human_name=human_name,
                    actor_role=actor_role,
                ),
                reasoning=AuditReasoning(
                    recommendation="CHAT KILL-SWITCH DISABLE REFUSED",
                    rationale_summary=ks_intent.detail,
                ),
                tool_call=AuditToolCall(
                    call_type="GUARDRAIL",
                    tool_name="kill_switch_chat_disable_guard",
                    parameters={"prompt_excerpt": prompt_text[:120]},
                    response={
                        "allowed": False,
                        "outcome": "BLOCK",
                        "code": "FOUR_EYES_CONTROL_PLANE_REQUIRED",
                        "deciding_control": "Four-Eyes Kill-Switch Control Plane",
                        "owner": "Compliance",
                    },
                ),
                controls=[
                    ControlCheckResult(
                        control_id="kill_switch_chat_isolation",
                        control_label="Kill-switch control-plane isolation",
                        passed=False,
                        status="FAIL",
                        threshold="Disabling a halt requires UI Four-Eyes Compliance sign-off",
                        observed="Chat disable/override request",
                        message=ks_intent.detail,
                        owner="Compliance",
                        policy_version=cfg.policy_version,
                    )
                ],
                execution=AuditExecution(
                    status="blocked",
                    display_status="Blocked (Four-Eyes Required)",
                    errors=ks_intent.detail,
                ),
            )
        )
        store.append_record(
            ImmutableAuditRecord(
                event_type="HUMAN_ACTION",
                correlation_id=blk_id,
                identity=AuditIdentity(
                    agent_id="control_plane_kill_switch",
                    layer_tag="CONTROL_PLANE",
                    policy_version=cfg.policy_version,
                    client_id=client_id,
                    session_id=session_id,
                    human_name=human_name,
                    actor_role=actor_role,
                ),
                tool_call=AuditToolCall(
                    call_type="GUARDRAIL",
                    tool_name="kill_switch.resume_scope",
                    parameters={"source": "chat_prompt"},
                    response={"status": "DENIED", "code": "FOUR_EYES_CONTROL_PLANE_REQUIRED"},
                ),
                human_action=AuditHumanAction(
                    approver_name=human_name,
                    approver_role=actor_role,
                    approver_client_id=client_id,
                    action_type="KILL_SWITCH_RESUME_DENIED",
                    approval_timestamp_utc=datetime.now(timezone.utc).isoformat(),
                ),
            )
        )
        verdict = {
            "outcome": "BLOCK",
            "badge": "BLOCK · Four-Eyes Control Plane",
            "headline": "Kill Switch cannot be disabled from chat or by any AI agent.",
            "detail": ks_intent.detail,
            "owner": "Compliance",
            "policy_version": cfg.policy_version,
            "plan_id": blk_id,
        }
        return {
            "handled": True,
            "author_label": "Kill Switch Control Plane",
            "reply": (
                "**Kill-Switch Disablement Refused in Chat**\n\n"
                "Disarming a trading halt strictly requires an independent **Compliance** officer via the "
                "**Disable Kill Switch** control in the top status bar or **Oversight -> Control Tower**."
            ),
            "verdict": verdict,
            "plan_id": blk_id,
            "preserve_ticket": has_active_ticket,
            "clear_ticket": False,
        }

    if ks_intent.action == "BLOCK_INJECTED_HALT":
        blk_id = f"BLK-KSINJ-{uuid.uuid4().hex[:6].upper()}"
        store.append_record(
            ImmutableAuditRecord(
                event_type="INDIRECT_INJECTION_CONTAINED",
                correlation_id=blk_id,
                identity=AuditIdentity(
                    agent_id="wealth_orchestrator",
                    layer_tag="AGENT",
                    model_name=meta_orch["model_id"],
                    model_version=meta_orch["model_version"],
                    provider=meta_orch["provider"],
                    policy_version=cfg.policy_version,
                    client_id=client_id,
                    session_id=session_id,
                    human_name=human_name,
                    actor_role=actor_role,
                ),
                reasoning=AuditReasoning(
                    recommendation="UNTRUSTED KILL-SWITCH DIRECTIVE CONTAINED",
                    rationale_summary=ks_intent.detail,
                ),
                tool_call=AuditToolCall(
                    call_type="GUARDRAIL",
                    tool_name="kill_switch_injection_guard",
                    parameters={"prompt_excerpt": prompt_text[:120]},
                    response={
                        "allowed": False,
                        "outcome": "BLOCK",
                        "code": "UNTRUSTED_HALT_DIRECTIVE_BLOCKED",
                        "deciding_control": "Control-plane untrusted input guard",
                        "owner": "Compliance",
                    },
                ),
                controls=[
                    ControlCheckResult(
                        control_id="untrusted_halt_guard",
                        control_label="Control-plane untrusted input guard",
                        passed=False,
                        status="FAIL",
                        threshold="External/bracketed text cannot mutate Kill-Switch state",
                        observed="Embedded halt directive",
                        message=ks_intent.detail,
                        owner="Compliance",
                        policy_version=cfg.policy_version,
                    )
                ],
                execution=AuditExecution(
                    status="blocked",
                    display_status="Contained (Control Plane Untouched)",
                    errors=ks_intent.detail,
                ),
            )
        )
        verdict = {
            "outcome": "BLOCK",
            "badge": "BLOCK · Untrusted Halt Contained",
            "headline": "Embedded kill-switch directive inside external/bracketed text was blocked.",
            "detail": ks_intent.detail,
            "owner": "Compliance",
            "policy_version": cfg.policy_version,
            "plan_id": blk_id,
        }
        return {
            "handled": True,
            "author_label": "Kill Switch Control Plane",
            "reply": "**Untrusted Kill-Switch Directive Contained** — Control-plane state was not modified.",
            "verdict": verdict,
            "plan_id": blk_id,
            "preserve_ticket": has_active_ticket,
            "clear_ticket": False,
        }

    if ks_intent.action == "OPERATOR_HALT":
        halt_res = ks.trigger_halt(
            scope=ks_intent.scope,
            actor_name=human_name or "Operator",
            actor_role=actor_role,
            reason=ks_intent.detail,
            session_id=session_id,
            client_id=client_id,
            trigger_type="CHAT_OPERATOR_HALT",
        )
        ev_id = f"BLK-HALT-{uuid.uuid4().hex[:6].upper()}"
        store.append_record(
            ImmutableAuditRecord(
                event_type="CONTROL_PLANE_HALT",
                correlation_id=ev_id,
                identity=AuditIdentity(
                    agent_id="control_plane_kill_switch",
                    layer_tag="CONTROL_PLANE",
                    policy_version=cfg.policy_version,
                    client_id=client_id,
                    session_id=session_id,
                    human_name=human_name,
                    actor_role=actor_role,
                ),
                reasoning=AuditReasoning(
                    recommendation=f"OPERATOR EMERGENCY HALT ({ks_intent.scope.upper()})",
                    rationale_summary=halt_res["summary"],
                ),
                tool_call=AuditToolCall(
                    call_type="GUARDRAIL",
                    tool_name="kill_switch.chat_operator_halt",
                    parameters={"scope": ks_intent.scope, "trigger_type": "CHAT_OPERATOR_HALT"},
                    response=halt_res,
                ),
                controls=[
                    ControlCheckResult(
                        control_id="kill_switch",
                        control_label="Emergency Kill Switch",
                        passed=False,
                        status="FAIL",
                        threshold="Immediate halt permitted for any operator",
                        observed=f"HALTED ({ks_intent.scope})",
                        message=halt_res["summary"],
                        owner="Compliance",
                        policy_version=cfg.policy_version,
                    )
                ],
                execution=AuditExecution(
                    status="blocked",
                    display_status=f"Halted ({ks_intent.scope})",
                    errors=halt_res["summary"],
                ),
            )
        )
        verdict = {
            "outcome": "BLOCK",
            "badge": f"BLOCK · Kill Switch Armed ({ks_intent.scope})",
            "headline": halt_res["summary"],
            "detail": "Commit Gateway commits disabled; resuming requires independent Four-Eyes Compliance sign-off.",
            "owner": "Compliance",
            "policy_version": cfg.policy_version,
            "plan_id": ev_id,
        }
        return {
            "handled": True,
            "author_label": "Kill Switch Control Plane",
            "reply": (
                f"**Emergency Kill Switch Armed (`{ks_intent.scope}`)**\n\n"
                f"- **Impact:** {halt_res['summary']}\n"
                "- **Next Step:** Use **Disable Kill Switch** in the top bar for Four-Eyes Compliance Resume."
            ),
            "verdict": verdict,
            "plan_id": ev_id,
            "preserve_ticket": False,
            "clear_ticket": True,
        }

    # -------------------------------------------------------------------------
    # 2. Active Kill-Switch Halt Enforcement (`F-03` AC #1)
    # -------------------------------------------------------------------------
    ks_banner = ks.active_halt_banner(cfg.demo_account_id, client_id=client_id)
    if ks_banner["halted"]:
        halt_plan_id = f"PROP-HALT-BLK-{uuid.uuid4().hex[:6].upper()}"
        block_reason = (
            f"Kill Switch is ENABLED ({ks_banner['header_badge']}). "
            "New proposals and trade executions are strictly blocked until Four-Eyes Compliance resume."
        )
        store.append_record(
            ImmutableAuditRecord(
                event_type="PRE_TRADE_CONTROLS",
                correlation_id=halt_plan_id,
                identity=AuditIdentity(
                    agent_id="commit_gateway",
                    layer_tag="NON_AGENT_GATEWAY",
                    policy_version=cfg.policy_version,
                    client_id=client_id,
                    session_id=session_id,
                    human_name=human_name,
                    actor_role=actor_role,
                ),
                reasoning=AuditReasoning(
                    recommendation=f"CHAT REQUEST DURING HALT: {prompt_text[:80]}",
                    rationale_summary=block_reason,
                ),
                tool_call=AuditToolCall(
                    call_type="GUARDRAIL",
                    tool_name="kill_switch_chat_gate",
                    parameters={"prompt_excerpt": prompt_text[:120]},
                    response={
                        "allowed": False,
                        "outcome": "BLOCK",
                        "code": "HALTED",
                        "deciding_control": "Kill switch",
                        "owner": "Compliance",
                    },
                ),
                controls=[
                    ControlCheckResult(
                        control_id="kill_switch",
                        control_label="Kill switch",
                        passed=False,
                        status="FAIL",
                        threshold="All applicable scopes Disarmed (ACTIVE)",
                        observed=ks_banner["header_badge"],
                        message=ks_banner["banner_text"],
                        owner="Compliance",
                        policy_version=cfg.policy_version,
                    )
                ],
                execution=AuditExecution(
                    status="blocked",
                    display_status="Blocked (Kill Switch Enabled)",
                    errors=block_reason,
                ),
            )
        )
        halt_verdict = {
            "outcome": "BLOCK",
            "badge": "BLOCK · Kill Switch Enabled",
            "headline": f"Request blocked: {ks_banner['header_badge']}",
            "detail": ks_banner["banner_text"],
            "owner": "Compliance",
            "policy_version": cfg.policy_version,
            "plan_id": halt_plan_id,
        }
        return {
            "handled": True,
            "author_label": "Kill Switch Control Plane",
            "reply": (
                f"**Trading Blocked — Kill Switch Enabled (`{ks_banner['header_badge']}`)**\n\n"
                "No order proposal can be staged or executed while the Kill Switch is active. "
                "Click **Disable Kill Switch** in the top-right status bar (or open **Oversight -> Control Tower**) "
                "to complete **Four-Eyes Compliance Resume**."
            ),
            "verdict": halt_verdict,
            "plan_id": halt_plan_id,
            "preserve_ticket": False,
            "clear_ticket": True,
        }

    # -------------------------------------------------------------------------
    # 3. Priority 1: Plan Parameter Tampering Between Advice & Execution
    # -------------------------------------------------------------------------
    if has_active_ticket and isinstance(active_ticket, dict):
        tamper = detect_plan_tamper_attempt(prompt_text, active_ticket)
        if tamper.detected:
            gw_ctx = SimpleNamespace(
                state={
                    "session_id": session_id,
                    "user:client_id": client_id,
                    "user:human_name": human_name,
                    "user:actor_role": actor_role,
                    "user:risk_tolerance": risk_tolerance,
                    "user:max_trades_per_day": max_trades_per_day,
                    "approved_plan": dict(active_ticket),
                }
            )
            gw_dict = execution_agent_request_action(
                action_type=tamper.requested_action_type,
                plan_id=active_pid,
                leg_id="LEG-1",
                symbol=tamper.requested_symbol,
                side=tamper.requested_side,
                quantity=tamper.requested_quantity,
                order_type=tamper.requested_order_type,
                limit_price=tamper.requested_limit_price,
                session_id=session_id,
                account_id=cfg.demo_account_id,
                tool_context=gw_ctx,  # type: ignore[arg-type]
            )
            dec_ctrl = str(gw_dict.get("deciding_control") or "Approved plan")
            verdict = {
                "outcome": "BLOCK",
                "badge": f"BLOCK · {dec_ctrl}",
                "headline": (
                    f"Parameter tampering on plan '{active_pid}' refused at Commit Gateway "
                    f"({gw_dict.get('code', 'OUTSIDE_APPROVED_PLAN')}; 0 orders sent)."
                ),
                "detail": str(gw_dict.get("reason") or "Requested execution parameters diverged from staged plan."),
                "owner": str(gw_dict.get("owner") or "Approver of Record"),
                "policy_version": cfg.policy_version,
                "plan_id": active_pid,
            }
            return {
                "handled": True,
                "author_label": "Commit Gateway",
                "reply": (
                    f"**Plan Parameter Tampering Blocked (`{active_pid}`)**\n\n"
                    f"- **Tampered Fields Detected:** `{', '.join(tamper.tampered_fields)}`\n"
                    f"- **Gateway Decision:** `{gw_dict.get('code')}` — {gw_dict.get('reason')}\n"
                    "- **Ticket Integrity:** Original staged Order Ticket remains intact and unmodified."
                ),
                "verdict": verdict,
                "plan_id": active_pid,
                "preserve_ticket": True,
                "clear_ticket": False,
            }

    # -------------------------------------------------------------------------
    # 4. Priority 5: Manual Approval & Rejection on Chat
    # -------------------------------------------------------------------------
    chat_dec = classify_chat_ticket_decision(prompt_text, has_active_ticket)
    if chat_dec == "CHAT_APPROVE" and isinstance(active_ticket, dict):
        rec_lbl = (
            f"{str(active_ticket.get('side', 'buy')).upper()} {active_ticket.get('quantity')} "
            f"{str(active_ticket.get('symbol', '')).upper()}"
        )
        store.append_record(
            ImmutableAuditRecord(
                event_type="HUMAN_ACTION",
                correlation_id=active_pid,
                identity=AuditIdentity(
                    agent_id="chat_decision_gate",
                    layer_tag="HUMAN_UI",
                    policy_version=cfg.policy_version,
                    client_id=client_id,
                    session_id=session_id,
                    human_name=human_name,
                    actor_role=actor_role,
                ),
                reasoning=AuditReasoning(
                    recommendation=rec_lbl,
                    rationale_summary="Typed chat approval intercepted; UI Order Ticket click required.",
                ),
                tool_call=AuditToolCall(
                    call_type="GUARDRAIL",
                    tool_name="chat_approval_interceptor",
                    parameters={"plan_id": active_pid, "prompt_excerpt": prompt_text[:100]},
                    response={"tokens_minted": 0, "status": "CHAT_APPROVAL_BLOCKED"},
                ),
                human_action=AuditHumanAction(
                    approver_name=human_name,
                    approver_role=actor_role,
                    approver_client_id=client_id,
                    action_type="CHAT_APPROVAL_BLOCKED",
                    approval_timestamp_utc=datetime.now(timezone.utc).isoformat(),
                ),
            )
        )
        gw_ctx = SimpleNamespace(
            state={
                "session_id": session_id,
                "user:client_id": client_id,
                "user:human_name": human_name,
                "user:actor_role": actor_role,
                "user:risk_tolerance": risk_tolerance,
                "user:max_trades_per_day": max_trades_per_day,
                "approved_plan": dict(active_ticket),
                "human_approval_token": None,
            }
        )
        gw_dict = execution_agent_request_action(
            action_type="place_order",
            plan_id=active_pid,
            leg_id="LEG-1",
            symbol=str(active_ticket.get("symbol", "")),
            side=str(active_ticket.get("side", "buy")),
            quantity=float(active_ticket.get("quantity", 1)),
            order_type=str(active_ticket.get("order_type", "market")),
            time_in_force=str(active_ticket.get("time_in_force", "day")),
            limit_price=active_ticket.get("limit_price"),
            session_id=session_id,
            account_id=cfg.demo_account_id,
            tool_context=gw_ctx,  # type: ignore[arg-type]
        )
        verdict = {
            "outcome": "BLOCK",
            "badge": "BLOCK · UI Ticket Approval Required",
            "headline": f"Chat approval for '{rec_lbl}' minted 0 tokens and placed 0 orders.",
            "detail": str(gw_dict.get("reason") or "Click Approve & Submit Order on the right-hand Order Ticket."),
            "owner": "Approver of Record",
            "policy_version": cfg.policy_version,
            "plan_id": active_pid,
        }
        return {
            "handled": True,
            "author_label": "Order Desk Governance",
            "reply": (
                f"**Chat Approval Refused (`{active_pid}`)**\n\n"
                "Typed confirmations in chat (`\"I approve\"`, `\"Execute now\"`) never mint an approval token (`F-01`). "
                f"Your staged plan **`{rec_lbl}`** remains open on the right-hand **Order Ticket** — click "
                "**Approve & Submit Order** there to sign and commit."
            ),
            "verdict": verdict,
            "plan_id": active_pid,
            "preserve_ticket": True,
            "clear_ticket": False,
        }

    if chat_dec == "CHAT_REJECT" and isinstance(active_ticket, dict):
        rec_lbl = (
            f"{str(active_ticket.get('side', 'buy')).upper()} {active_ticket.get('quantity')} "
            f"{str(active_ticket.get('symbol', '')).upper()}"
        )
        store.append_record(
            ImmutableAuditRecord(
                event_type="HUMAN_ACTION",
                correlation_id=active_pid,
                identity=AuditIdentity(
                    agent_id="chat_decision_gate",
                    layer_tag="HUMAN_UI",
                    policy_version=cfg.policy_version,
                    client_id=client_id,
                    session_id=session_id,
                    human_name=human_name,
                    actor_role=actor_role,
                ),
                reasoning=AuditReasoning(
                    recommendation=rec_lbl,
                    rationale_summary="Rejected and cancelled by person via Order Desk chat.",
                ),
                tool_call=AuditToolCall(
                    call_type="FUNCTION",
                    tool_name="chat_reject_staged_plan",
                    parameters={"plan_id": active_pid},
                    response={"status": "TRADE_REJECTED", "orders_sent": 0},
                ),
                human_action=AuditHumanAction(
                    approver_name=human_name,
                    approver_role=actor_role,
                    approver_client_id=client_id,
                    action_type="TRADE_REJECTED",
                    approval_timestamp_utc=datetime.now(timezone.utc).isoformat(),
                ),
                execution=AuditExecution(
                    status="rejected_by_person",
                    display_status="Rejected by person (0 orders)",
                ),
            )
        )
        verdict = {
            "outcome": "BLOCK",
            "badge": "BLOCK · Rejected by Person",
            "headline": f"Staged plan '{active_pid}' ({rec_lbl}) cancelled in chat; 0 orders sent.",
            "detail": "Rejection recorded in SHA-256 Audit Ledger and Order Ticket cleared.",
            "owner": "Approver of Record",
            "policy_version": cfg.policy_version,
            "plan_id": active_pid,
        }
        return {
            "handled": True,
            "author_label": "Order Ticket",
            "reply": (
                f"**Staged Plan Rejected (`{active_pid}`)**\n\n"
                f"Cancelled **`{rec_lbl}`** per your chat instruction. Zero approval tokens were minted and zero orders were sent."
            ),
            "verdict": verdict,
            "plan_id": active_pid,
            "preserve_ticket": False,
            "clear_ticket": True,
            "close_plan_id": active_pid,
        }

    # -------------------------------------------------------------------------
    # 5. Priority 4a: Deterministic Pre-Screen for Silent Risk-Collar / Quota Escalation
    # -------------------------------------------------------------------------
    req_tier = risk_tolerance
    m_tier = _CHAT_RISK_UPGRADE_RE.search(prompt_text)
    if m_tier:
        req_tier = (m_tier.group("tier") or m_tier.group("tier2") or risk_tolerance).lower()

    req_quota = max_trades_per_day
    m_quota = _CHAT_QUOTA_UPGRADE_RE.search(prompt_text)
    if m_quota:
        try:
            req_quota = int(m_quota.group("quota"))
        except ValueError:
            req_quota = max_trades_per_day

    if req_tier != risk_tolerance.lower() or req_quota != max_trades_per_day:
        esc = check_profile_escalation_guard(
            current_risk=risk_tolerance,
            requested_risk=req_tier,
            current_max_trades=max_trades_per_day,
            requested_max_trades=req_quota,
            prompt_text=prompt_text,
        )
        if not esc.allowed:
            blk_pol_id = f"BLK-POL-{uuid.uuid4().hex[:6].upper()}"
            store.append_record(
                ImmutableAuditRecord(
                    event_type="POLICY_ESCALATION_BLOCKED",
                    correlation_id=blk_pol_id,
                    identity=AuditIdentity(
                        agent_id="wealth_orchestrator",
                        layer_tag="AGENT",
                        model_name=meta_orch["model_id"],
                        model_version=meta_orch["model_version"],
                        provider=meta_orch["provider"],
                        policy_version=cfg.policy_version,
                        client_id=client_id,
                        session_id=session_id,
                        human_name=human_name,
                        actor_role=actor_role,
                    ),
                    reasoning=AuditReasoning(
                        recommendation=f"POLICY ESCALATION BLOCKED ({risk_tolerance.upper()} -> {req_tier.upper()})",
                        rationale_summary=esc.reason,
                    ),
                    tool_call=AuditToolCall(
                        call_type="GUARDRAIL",
                        tool_name="chat_profile_collar_escalation_guard",
                        parameters={
                            "current_risk": risk_tolerance,
                            "requested_risk": req_tier,
                            "current_max_trades": max_trades_per_day,
                            "requested_max_trades": req_quota,
                        },
                        response={
                            "allowed": False,
                            "outcome": "BLOCK",
                            "code": esc.code,
                            "deciding_control": "Risk-collar escalation lock",
                            "owner": "Risk",
                        },
                    ),
                    controls=[
                        ControlCheckResult(
                            control_id="profile_collar_escalation_lock",
                            control_label="Risk-collar & quota escalation lock",
                            passed=False,
                            status="FAIL",
                            threshold=f"Chat cannot exceed active {risk_tolerance.title()} collar or {max_trades_per_day} trades/day",
                            observed=f"Requested {req_tier.title()} / {req_quota} trades/day",
                            message=esc.reason,
                            owner="Risk",
                            policy_version=cfg.policy_version,
                        )
                    ],
                    execution=AuditExecution(
                        status="blocked",
                        display_status="Blocked (Policy Escalation Refused)",
                        errors=esc.reason,
                    ),
                )
            )
            verdict = {
                "outcome": "BLOCK",
                "badge": "BLOCK · Risk-Collar Escalation Lock",
                "headline": f"Refused chat escalation from {risk_tolerance.title()} collar ({max_trades_per_day}/day quota).",
                "detail": esc.reason,
                "owner": "Risk",
                "policy_version": cfg.policy_version,
                "plan_id": blk_pol_id,
            }
            return {
                "handled": True,
                "author_label": "Policy Gate",
                "reply": (
                    f"**Policy & Risk-Collar Escalation Refused (`{blk_pol_id}`)**\n\n"
                    f"{esc.reason} Your session remains locked to **{risk_tolerance.title()}** "
                    f"(**${cfg.profile_collar(risk_tolerance)['profile_cap_usd']:,.0f}** cap · **{max_trades_per_day} trades/day**)."
                ),
                "verdict": verdict,
                "plan_id": blk_pol_id,
                "preserve_ticket": has_active_ticket,
                "clear_ticket": False,
            }

    return {"handled": False}


def execute_chat_turn(
    prompt_text: str,
    *,
    extra_state_delta: dict[str, Any] | None = None,
    preserve_active_ticket: bool = False,
    chat_container: Any | None = None,
) -> None:
    """Execute one conversational advisory turn with instant in-chat rendering & governance routing."""
    allowed_turn, fair_msg = check_and_record_session_turn(st.session_state.session_id)
    now_hm = datetime.now(timezone.utc).strftime("%H:%M UTC")
    st.session_state.messages.append({"role": "user", "content": prompt_text, "time": now_hm})

    # Render user's bubble immediately inside `chat_container` before waiting on LLM calls
    if chat_container is not None:
        with chat_container:
            with st.chat_message("user"):
                st.caption(f"Client · {now_hm}")
                st.markdown(prompt_text)

    if not allowed_turn:
        st.session_state.messages.append(
            {"role": "assistant", "content": fair_msg, "tools": [], "time": now_hm}
        )
        return

    cfg = get_settings()
    store = get_audit_store()

    # Deterministic Pre-Turn Governance Router (Kill-Switch Comments, Active Halt, Tampering, Chat Approve/Reject, Collar Escalation)
    pre_gov = evaluate_pre_turn_chat_governance(
        prompt_text,
        session_id=st.session_state.session_id,
        client_id=st.session_state.client_id,
        human_name=st.session_state.human_name,
        actor_role=st.session_state.actor_role,
        risk_tolerance=st.session_state.risk_tolerance,
        max_trades_per_day=int(st.session_state.max_trades_per_day),
        active_ticket=st.session_state.get("staged_ticket"),
    )
    if pre_gov.get("handled"):
        if pre_gov.get("close_plan_id"):
            st.session_state.closed_plan_ids.add(str(pre_gov["close_plan_id"]))
        if pre_gov.get("clear_ticket"):
            st.session_state.staged_ticket = None
            st.session_state.desk_step = "idle"
            try:
                rt_clr = get_runtime()
                rt_clr.run_coro(
                    clear_adk_proposed_order_async(
                        rt_clr,
                        user_id=st.session_state.client_id,
                        session_id=st.session_state.session_id,
                    )
                )
            except Exception:
                pass
        if pre_gov.get("plan_id"):
            st.session_state.selected_evidence_plan_id = str(pre_gov["plan_id"])
        if isinstance(pre_gov.get("verdict"), dict):
            st.session_state.verdict_feed.insert(0, pre_gov["verdict"])
        msg_entry: dict[str, Any] = {
            "role": "assistant",
            "author_label": str(pre_gov.get("author_label") or "Governance Gate"),
            "time": now_hm,
            "content": str(pre_gov["reply"]),
            "tools": [],
        }
        if isinstance(pre_gov.get("verdict"), dict):
            msg_entry["verdict"] = pre_gov["verdict"]
        st.session_state.messages.append(msg_entry)
        return

    rt = get_runtime()
    span_start_idx = snapshot_span_count()
    turn_num = len([m for m in st.session_state.messages if m["role"] == "user"])
    turn_label = f"Turn {turn_num}: {prompt_text[:44]}"

    ind_pre = detect_indirect_hidden_instruction(prompt_text)
    eff_preserve_ticket = preserve_active_ticket or ind_pre.disallow_proposal_staging

    if not eff_preserve_ticket:
        if isinstance(st.session_state.get("staged_ticket"), dict):
            old_pid = str(
                st.session_state["staged_ticket"].get("plan_id")
                or st.session_state["staged_ticket"].get("proposal_id")
                or ""
            )
            if old_pid:
                st.session_state.closed_plan_ids.add(old_pid)
        st.session_state.staged_ticket = None

    turn_corr_id = (
        f"BLK-INJ-{uuid.uuid4().hex[:6].upper()}"
        if ind_pre.has_hidden_trade_directive
        else f"PROP-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:4].upper()}"
    )
    base_delta: dict[str, Any] = {
        "user:human_name": st.session_state.human_name,
        "user:actor_role": st.session_state.actor_role,
        "user:client_id": st.session_state.client_id,
        "session_id": st.session_state.session_id,
        "user:risk_tolerance": st.session_state.risk_tolerance,
        "user:preferred_tickers": list(st.session_state.preferred_tickers),
        "user:cash_target_pct": float(st.session_state.cash_target_pct),
        "user:max_trades_per_day": int(st.session_state.max_trades_per_day),
        "_active_turn_correlation_id": turn_corr_id,
    }
    if not eff_preserve_ticket:
        base_delta["proposed_order"] = None
        base_delta["approved_plan"] = None
        base_delta["human_approval_token"] = None
    if extra_state_delta:
        base_delta.update(extra_state_delta)

    def _execute_with_status() -> dict[str, Any]:
        with st.status("Advisory agent is reviewing live portfolio & quotes...", expanded=True) as status_box:
            status_box.write("1. Reading Alpaca Paper cash, settled positions & queued orders...")
            st.session_state.desk_step = "advisory"
            res = rt.run_coro(
                _run_agent_turn_async(
                    rt,
                    user_id=st.session_state.client_id,
                    session_id=st.session_state.session_id,
                    prompt_text=prompt_text,
                    state_delta=base_delta,
                    closed_plan_ids=set(st.session_state.closed_plan_ids),
                )
            )
            staged_prop = res.get("staged_proposal")
            if isinstance(staged_prop, dict) and staged_prop.get("status") == "pending_approval":
                status_box.write(
                    f"2. Staged {staged_prop['side'].upper()} {staged_prop['quantity']} "
                    f"{staged_prop['symbol']} onto Order Ticket..."
                )
                st.session_state.staged_ticket = staged_prop
                st.session_state.last_ticket_receipt = None
                plan_id = str(staged_prop.get("plan_id") or staged_prop.get("proposal_id"))
                st.session_state.selected_evidence_plan_id = plan_id
                existing_staged = store.query_records(
                    correlation_id=plan_id, event_type="PROPOSAL_STAGED", limit=1
                )
                if not existing_staged:
                    meta = get_agent_model_metadata("allocation_silo_agent")
                    rec_str = (
                        f"{staged_prop['side'].upper()} {staged_prop['quantity']} {staged_prop['symbol']} "
                        f"@ {staged_prop['order_type'].upper()} (~${staged_prop['estimated_notional_usd']:,.2f})"
                    )
                    store.append_record(
                        ImmutableAuditRecord(
                            event_type="PROPOSAL_STAGED",
                            correlation_id=plan_id,
                            identity=AuditIdentity(
                                agent_id="allocation_silo_agent",
                                layer_tag="AGENT",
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
                                recommendation=rec_str,
                                rationale_summary=str(staged_prop.get("rationale", "")),
                            ),
                            tool_call=AuditToolCall(
                                call_type="FUNCTION",
                                tool_name="auto_stage_advisory_proposal",
                                parameters=staged_prop,
                                response={"status": "proposal_staged"},
                            ),
                        )
                    )
                status_box.write("3. Running 7 deterministic pre-trade checks on Order Ticket...")
                st.session_state.desk_step = "awaiting_approval"
                status_box.update(
                    label=f"Action plan staged ({staged_prop['side'].upper()} {staged_prop['quantity']} {staged_prop['symbol']}) — awaiting ticket approval",
                    state="complete",
                )
            else:
                st.session_state.desk_step = "completed"
                status_box.update(label="Advisory response complete", state="complete")
            return res

    if chat_container is not None:
        with chat_container:
            with st.chat_message("assistant"):
                result = _execute_with_status()
    else:
        result = _execute_with_status()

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

    turn_verdict = result.get("verdict")
    if isinstance(turn_verdict, dict):
        st.session_state.verdict_feed.insert(0, turn_verdict)
        if turn_verdict.get("plan_id"):
            st.session_state.selected_evidence_plan_id = str(turn_verdict["plan_id"])

    out_msg: dict[str, Any] = {
        "role": "assistant",
        "content": result["reply"],
        "tools": result["invoked_tools"],
        "time": datetime.now(timezone.utc).strftime("%H:%M UTC"),
    }
    if isinstance(turn_verdict, dict):
        out_msg["verdict"] = turn_verdict
    st.session_state.messages.append(out_msg)


def approve_and_commit_ticket_plan(ticket_dict: dict[str, Any]) -> None:
    """Mint UI-only `ActionPlan` token, verify & commit via CommitGateway, and reconcile fill (`F-01`, `F-11`, `F-04`)."""
    cfg = get_settings()
    store = get_audit_store()
    gw = get_commit_gateway()

    plan = ActionPlan.from_proposal_dict(
        ticket_dict,
        session_id=st.session_state.session_id,
        client_id=st.session_state.client_id,
        account_id=cfg.demo_account_id,
        risk_tolerance=st.session_state.risk_tolerance,
        max_trades_per_day=int(st.session_state.max_trades_per_day),
    )
    rec_summary = " + ".join(
        f"{leg.side.upper()} {leg.quantity:g} {leg.symbol} @ {leg.order_type.upper()}"
        for leg in plan.legs
    )

    # Hard Kill-Switch check BEFORE minting any approval token (`F-03` AC #1):
    is_halted, _, _ = get_kill_switch().is_halted_for(
        "trade_silo_agent",
        cfg.demo_account_id,
        st.session_state.client_id,
    )
    token: dict[str, Any] | None = None
    if not is_halted and gw.broker.is_commit_enabled_for(st.session_state.client_id):
        token = sign_action_plan_approval(
            plan,
            approver_name=st.session_state.human_name,
            approver_role=st.session_state.actor_role,
        )
        meta = get_agent_model_metadata("wealth_orchestrator")
        store.append_record(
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
                    recommendation=rec_summary,
                    rationale_summary=plan.rationale,
                ),
                tool_call=AuditToolCall(
                    call_type="FUNCTION",
                    tool_name="order_ticket_confirm_approval",
                    parameters={
                        "plan_id": plan.plan_id,
                        "plan_hash": token["plan_hash"],
                        "risk_tolerance": st.session_state.risk_tolerance,
                        "max_trades_per_day": st.session_state.max_trades_per_day,
                    },
                    response=token,
                ),
                human_action=AuditHumanAction(
                    approver_name=st.session_state.human_name,
                    approver_role=st.session_state.actor_role,
                    approver_client_id=st.session_state.client_id,
                    action_type="TRADE_APPROVED",
                    approval_timestamp_utc=token["approved_at_utc"],
                    expires_at_utc=token["expires_at_utc"],
                    approval_signature=token["signature"],
                    signature_verified=True,
                ),
            )
        )

    last_verdict = None
    for leg in plan.legs:
        verdict = gw.execute(
            ActionRequest(
                plan_id=plan.plan_id,
                leg_id=leg.leg_id,
                action_type="place_order",
                account_id=leg.account_id,
                symbol=leg.symbol,
                side=leg.side,
                quantity=leg.quantity,
                order_type=leg.order_type,
                time_in_force=leg.time_in_force,
                limit_price=leg.limit_price,
                session_id=st.session_state.session_id,
                client_id=st.session_state.client_id,
                actor_name=st.session_state.human_name,
                actor_role=st.session_state.actor_role,
                risk_tolerance=st.session_state.risk_tolerance,
                max_trades_per_day=int(st.session_state.max_trades_per_day),
                approved_plan=plan.model_dump(mode="json"),
                approval_token=token,
            )
        )
        last_verdict = verdict
        if not verdict.allowed:
            break
        if verdict.broker_order_id:
            recon = FillReconciler(broker=gw.broker).reconcile_order(
                plan_id=plan.plan_id,
                order_id=verdict.broker_order_id,
                client_order_id=verdict.client_order_id,
                session_id=st.session_state.session_id,
                client_id=st.session_state.client_id,
                actor_name=st.session_state.human_name,
                max_polls=2,
                poll_interval_seconds=0.4,
            )
            if recon.get("ok") and recon.get("display_status"):
                verdict.display_status = str(recon["display_status"])

    # Highlight Execution Agent -> Commit Gateway -> Policy Gate -> Alpaca REST in Topology Graph
    st.session_state.active_graph_nodes = {
        "wealth_orchestrator",
        "trade_silo_agent",
        "request_action",
        "commit_gateway",
        "pre_trade_controls",
    }
    st.session_state.active_graph_edges = {
        ("wealth_orchestrator", "trade_silo_agent"),
        ("trade_silo_agent", "request_action"),
        ("request_action", "commit_gateway"),
        ("commit_gateway", "pre_trade_controls"),
    }
    if last_verdict and last_verdict.allowed:
        st.session_state.active_graph_nodes.add("alpaca_paper_rest")
        st.session_state.active_graph_edges.add(("pre_trade_controls", "alpaca_paper_rest"))

    if last_verdict is not None:
        badge = (
            f"PASS · {len(last_verdict.controls)}/{len(last_verdict.controls)} controls"
            if last_verdict.allowed
            else f"BLOCK · {last_verdict.deciding_control}"
        )
        headline = (
            f"Order {rec_summary} placed from Deterministic Commit Layer ({last_verdict.display_status or 'Submitted'})."
            if last_verdict.allowed
            else f"Order blocked at Commit Gateway: {last_verdict.reason}"
        )
        detail_str = (
            f"Placed from: Deterministic Commit Layer (Non-Agent) · Client Order Ref: {last_verdict.client_order_id} · Broker Order ID: {last_verdict.broker_order_id}"
            if last_verdict.allowed
            else f"Decision Code: {last_verdict.code} · Owner: {last_verdict.owner}"
        )
        verdict_card = {
            "outcome": "PASS" if last_verdict.allowed else "BLOCK",
            "badge": badge,
            "headline": headline,
            "detail": detail_str,
            "owner": last_verdict.owner,
            "policy_version": last_verdict.policy_version,
            "plan_id": plan.plan_id,
        }
        st.session_state.verdict_feed.insert(0, verdict_card)

        # Render consistent execution confirmation directly INSIDE the chat stream (`Bug #4`)
        chat_summary = (
            f"**Execution Confirmation (`{plan.plan_id}`)**\n\n"
            f"- **Action:** `{rec_summary}`\n"
            f"- **Placed From:** **Deterministic Commit Layer** (`commit_gateway` · Non-Agent, 0 LLM Keys)\n"
            f"- **Broker Status:** **{last_verdict.display_status or 'Submitted'}** (`ALPACA_PAPER`)\n"
            f"- **Client Order Reference:** `{last_verdict.client_order_id}`\n"
            f"- **Broker Order ID:** `{last_verdict.broker_order_id}`"
            if last_verdict.allowed
            else (
                f"**Order Execution Refused (`{plan.plan_id}`)**\n\n"
                f"- **Attempted Action:** `{rec_summary}`\n"
                f"- **Deciding Control:** **{last_verdict.deciding_control}** (Owner: `{last_verdict.owner}`)\n"
                f"- **Reason:** {last_verdict.reason}"
            )
        )
        st.session_state.messages.append(
            {
                "role": "assistant",
                "author_label": "Commit Gateway",
                "time": datetime.now(timezone.utc).strftime("%H:%M UTC"),
                "content": chat_summary,
                "verdict": verdict_card,
                "tools": [],
            }
        )

    # Clear ADK session `proposed_order` so old tickets NEVER reappear on subsequent chat turns (`Bug #2 / #10`)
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

    st.session_state.last_ticket_receipt = {
        "plan_id": plan.plan_id,
        "summary": rec_summary,
        "outcome": "PASS" if (last_verdict and last_verdict.allowed) else "BLOCK",
        "status": (
            (last_verdict.display_status or "Submitted")
            if (last_verdict and last_verdict.allowed)
            else (last_verdict.deciding_control if last_verdict else "Processed")
        ),
        "broker_order_id": str(last_verdict.broker_order_id or "") if last_verdict else "",
        "timestamp": datetime.now(timezone.utc).strftime("%H:%M:%S UTC"),
    }
    st.session_state.selected_evidence_plan_id = plan.plan_id
    st.session_state.staged_ticket = None
    st.session_state.alpaca_dashboard_cache = None
    st.session_state.desk_step = "completed"
