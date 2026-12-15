"""Pydantic v2 schemas covering all 7 Immutable Audit Ledger field groups including Actor-Hop Semantics."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal
import uuid

from pydantic import BaseModel, Field

ActorLayerTag = Literal["AGENT", "HUMAN_UI", "NON_AGENT_GATEWAY", "CONTROL_PLANE"]

_ACTOR_SEMANTICS_MAP: dict[str, dict[str, Any]] = {
    "wealth_orchestrator": {
        "display_name": "Orchestrator Agent",
        "layer_tag": "AGENT",
        "is_llm_agent": True,
        "holds_broker_keys": False,
    },
    "allocation_silo_agent": {
        "display_name": "Advisory Agent (:8001)",
        "layer_tag": "AGENT",
        "is_llm_agent": True,
        "holds_broker_keys": False,
    },
    "portfolio_reader": {
        "display_name": "Portfolio Reader (:8001)",
        "layer_tag": "AGENT",
        "is_llm_agent": True,
        "holds_broker_keys": False,
    },
    "quote_and_allocation_advisor": {
        "display_name": "Allocation Advisor (:8001)",
        "layer_tag": "AGENT",
        "is_llm_agent": True,
        "holds_broker_keys": False,
    },
    "trade_silo_agent": {
        "display_name": "Execution Agent (:8002 · 0 Keys)",
        "layer_tag": "AGENT",
        "is_llm_agent": True,
        "holds_broker_keys": False,
    },
    "streamlit_consent_gate": {
        "display_name": "Onboarding Consent Gate (UI)",
        "layer_tag": "HUMAN_UI",
        "is_llm_agent": False,
        "holds_broker_keys": False,
    },
    "streamlit_order_ticket": {
        "display_name": "Order Ticket (Human UI)",
        "layer_tag": "HUMAN_UI",
        "is_llm_agent": False,
        "holds_broker_keys": False,
    },
    "streamlit_approval_card": {
        "display_name": "Order Ticket (Human UI)",
        "layer_tag": "HUMAN_UI",
        "is_llm_agent": False,
        "holds_broker_keys": False,
    },
    "streamlit_profile_panel": {
        "display_name": "Client Profile Settings (UI)",
        "layer_tag": "HUMAN_UI",
        "is_llm_agent": False,
        "holds_broker_keys": False,
    },
    "chat_decision_gate": {
        "display_name": "Order Desk Chat Gate (Human UI)",
        "layer_tag": "HUMAN_UI",
        "is_llm_agent": False,
        "holds_broker_keys": False,
    },
    "commit_gateway": {
        "display_name": "Deterministic Commit Gateway (Non-Agent)",
        "layer_tag": "NON_AGENT_GATEWAY",
        "is_llm_agent": False,
        "holds_broker_keys": True,
    },
    "fill_reconciler": {
        "display_name": "Fill Reconciler (Non-Agent)",
        "layer_tag": "NON_AGENT_GATEWAY",
        "is_llm_agent": False,
        "holds_broker_keys": False,
    },
    "control_plane_kill_switch": {
        "display_name": "Kill Switch Control Plane (Non-Agent)",
        "layer_tag": "CONTROL_PLANE",
        "is_llm_agent": False,
        "holds_broker_keys": False,
    },
}


def resolve_actor_semantics(agent_id: str) -> dict[str, Any]:
    """Classify `agent_id` into its governed layer (`AGENT`, `HUMAN_UI`, `NON_AGENT_GATEWAY`, `CONTROL_PLANE`)."""
    clean = (agent_id or "").strip()
    if clean in _ACTOR_SEMANTICS_MAP:
        return dict(_ACTOR_SEMANTICS_MAP[clean])
    if "gateway" in clean or "reconcil" in clean:
        return {
            "display_name": clean or "Non-Agent Gateway",
            "layer_tag": "NON_AGENT_GATEWAY",
            "is_llm_agent": False,
            "holds_broker_keys": clean == "commit_gateway",
        }
    if "kill_switch" in clean or "control_plane" in clean:
        return {
            "display_name": clean or "Control Plane",
            "layer_tag": "CONTROL_PLANE",
            "is_llm_agent": False,
            "holds_broker_keys": False,
        }
    if "streamlit" in clean or "ticket" in clean or "ui" in clean:
        return {
            "display_name": clean or "Human UI",
            "layer_tag": "HUMAN_UI",
            "is_llm_agent": False,
            "holds_broker_keys": False,
        }
    return {
        "display_name": clean or "Agent",
        "layer_tag": "AGENT",
        "is_llm_agent": True,
        "holds_broker_keys": False,
    }


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class ControlCheckResult(BaseModel):
    """Single check outcome within Deterministic Policy Gate / Pre-Trade Controls."""

    control_id: str
    control_label: str
    passed: bool
    status: Literal["PASS", "FAIL", "REFER", "N/A"]
    threshold: str
    observed: str
    message: str
    owner: str = "Risk"
    policy_version: str = "POL-2026.12-r3"


class AuditIdentity(BaseModel):
    """1. Identity — Agent/Component ID, layer tag, model ID & pinned version, client/session ID, actor role."""

    agent_id: str
    layer_tag: ActorLayerTag = "AGENT"
    model_name: str = "openrouter/openai/gpt-4.1"
    model_version: str = "gpt-4.1-2025-04-14"
    provider: str = "OpenRouter -> OpenAI (Pinned)"
    policy_version: str = "POL-2026.12-r3"
    client_id: str = "local-client"
    session_id: str = "default-session"
    human_name: str = ""
    actor_role: str = "Advisor"


class AuditReasoning(BaseModel):
    """2. Reasoning — Structured action descriptor (chain-of-thought omitted on Evidence Cards)."""

    recommendation: str = ""
    rationale_summary: str = ""


class AuditToolCall(BaseModel):
    """3. Tool Calls — Every MCP, A2A, Gateway, and state tool call with parameters, response, timestamp."""

    call_type: Literal["NONE", "MCP", "A2A", "FUNCTION", "GUARDRAIL", "GATEWAY"] = "NONE"
    tool_name: str = ""
    parameters: dict[str, Any] = Field(default_factory=dict)
    response: Any = None
    timestamp_utc: str = Field(default_factory=utc_now_iso)
    duration_ms: float | None = None


class AuditHumanAction(BaseModel):
    """5. Human Action — Approver identity, simulated role, expiry, and HMAC verification."""

    approver_name: str = ""
    approver_role: str = "Advisor"
    approver_client_id: str = ""
    action_type: Literal[
        "NONE",
        "CONSENT_ACCEPTED",
        "TRADE_APPROVED",
        "TRADE_REJECTED",
        "CHAT_APPROVAL_BLOCKED",
        "PROPOSAL_CANCELLED",
        "TOKEN_CONSUMED",
        "TOKEN_REVOKED",
        "KILL_SWITCH_HALT",
        "KILL_SWITCH_RESUME",
        "KILL_SWITCH_RESUME_DENIED",
    ] = "NONE"
    approval_timestamp_utc: str = ""
    expires_at_utc: str = ""
    approval_signature: str = ""
    signature_verified: bool = False


class AuditExecution(BaseModel):
    """6. Execution — Order sent, client_order_id, venue, order ID, fills, cancellations, and errors."""

    order_sent: dict[str, Any] | None = None
    client_order_id: str = ""
    venue: str = "ALPACA_PAPER (https://paper-api.alpaca.markets/v2)"
    order_id: str = ""
    status: str = ""
    display_status: str = ""
    fills: dict[str, Any] | None = None
    cancellations: dict[str, Any] | None = None
    errors: str = ""


class AuditActorHop(BaseModel):
    """7. Actor-Hop Semantics — Monotonic hop sequence, layer tag & non-agent outbound broker proof."""

    hop_index: int = 1
    prev_seq_id: int | None = None
    prev_actor_id: str = ""
    prev_layer_tag: str = ""
    actor_id: str = ""
    actor_display_name: str = ""
    layer_tag: ActorLayerTag = "AGENT"
    is_llm_agent: bool = True
    holds_broker_keys: bool = False
    outbound_broker_call: bool = False
    execution_mode: Literal["STANDARD", "STP_POLICY", "GUARDRAIL_BLOCK", "HUMAN_DECISION", "READ_ONLY", "ERROR"] = "STANDARD"
    hop_action: str = ""
    hop_status: str = ""


AuditEventType = Literal[
    "SESSION_CONSENT",
    "INVESTOR_PROFILE_UPDATED",
    "MCP_TOOL_CALL",
    "A2A_CALL",
    "ACTION_REQUESTED",
    "PROPOSAL_STAGED",
    "HUMAN_ACTION",
    "TOKEN_CONSUMED",
    "TOKEN_REVOKED",
    "PRE_TRADE_CONTROLS",
    "GATEWAY_VERDICT",
    "ORDER_EXECUTION",
    "ORDER_STATUS_UPDATED",
    "PROMPT_GUARDRAIL_BLOCK",
    "INDIRECT_INJECTION_CONTAINED",
    "POLICY_ESCALATION_BLOCKED",
    "CONTROL_PLANE_HALT",
    "CONTROL_PLANE_RESUME",
    "MODEL_OUTAGE_BLOCK",
]


class ImmutableAuditRecord(BaseModel):
    """Canonical append-only audit event combining all 7 compliance & actor-hop field groups."""

    event_id: str = Field(default_factory=lambda: f"AUD-{uuid.uuid4().hex[:12].upper()}")
    timestamp_utc: str = Field(default_factory=utc_now_iso)
    event_type: AuditEventType
    correlation_id: str = ""
    identity: AuditIdentity
    reasoning: AuditReasoning = Field(default_factory=AuditReasoning)
    tool_call: AuditToolCall = Field(default_factory=AuditToolCall)
    controls: list[ControlCheckResult] = Field(default_factory=list)
    human_action: AuditHumanAction = Field(default_factory=AuditHumanAction)
    execution: AuditExecution = Field(default_factory=AuditExecution)
    actor_hop: AuditActorHop = Field(default_factory=AuditActorHop)
