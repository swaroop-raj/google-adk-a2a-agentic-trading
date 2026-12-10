"""Pydantic v2 schemas covering all 6 required Immutable Audit Ledger field groups (v1.1)."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal
import uuid

from pydantic import BaseModel, Field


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
    """1. Identity — Agent ID, model ID & pinned version, provider, client/session ID, actor role."""

    agent_id: str
    model_name: str = "openrouter/openai/gpt-4.1"
    model_version: str = "gpt-4.1-2025-04-14"
    provider: str = "OpenRouter -> OpenAI (Pinned)"
    policy_version: str = "POL-2026.12-r3"
    client_id: str = "local-client"
    session_id: str = "default-session"
    human_name: str = ""
    actor_role: str = "Advisor"


class AuditReasoning(BaseModel):
    """2. Reasoning — Structured recommendation and plain-English rationale summary."""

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


AuditEventType = Literal[
    "SESSION_CONSENT",
    "INVESTOR_PROFILE_UPDATED",
    "MCP_TOOL_CALL",
    "A2A_CALL",
    "PROPOSAL_STAGED",
    "HUMAN_ACTION",
    "TOKEN_CONSUMED",
    "TOKEN_REVOKED",
    "PRE_TRADE_CONTROLS",
    "GATEWAY_VERDICT",
    "ORDER_EXECUTION",
    "ORDER_STATUS_UPDATED",
    "PROMPT_GUARDRAIL_BLOCK",
    "CONTROL_PLANE_HALT",
    "CONTROL_PLANE_RESUME",
    "MODEL_OUTAGE_BLOCK",
]


class ImmutableAuditRecord(BaseModel):
    """Canonical append-only audit event combining all 6 compliance field groups."""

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
