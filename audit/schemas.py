"""Pydantic v2 schemas covering all 6 required Immutable Audit Trail field groups."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal
import uuid

from pydantic import BaseModel, Field


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class ControlCheckResult(BaseModel):
    """Single check outcome within Deterministic Pre-Trade Controls."""

    control_id: str
    control_label: str
    passed: bool
    status: Literal["PASS", "FAIL", "N/A"]
    threshold: str
    observed: str
    message: str


class AuditIdentity(BaseModel):
    """1. Identity — Agent ID, model name, client ID, session ID, and Human Name."""

    agent_id: str
    model_name: str = "openrouter/openai/gpt-4.1"
    client_id: str = "local-client"
    session_id: str = "default-session"
    human_name: str = ""


class AuditReasoning(BaseModel):
    """2. Reasoning — Structured recommendation and plain-English rationale summary."""

    recommendation: str = ""
    rationale_summary: str = ""


class AuditToolCall(BaseModel):
    """3. Tool Calls — Every MCP, A2A, and state tool call with parameters, response, and timestamp."""

    call_type: Literal["NONE", "MCP", "A2A", "FUNCTION", "GUARDRAIL"] = "NONE"
    tool_name: str = ""
    parameters: dict[str, Any] = Field(default_factory=dict)
    response: Any = None
    timestamp_utc: str = Field(default_factory=utc_now_iso)
    duration_ms: float | None = None


class AuditHumanAction(BaseModel):
    """5. Human Action — Approver identity (Human Name + Client ID) and approval timestamp."""

    approver_name: str = ""
    approver_client_id: str = ""
    action_type: Literal[
        "NONE",
        "CONSENT_ACCEPTED",
        "TRADE_APPROVED",
        "TRADE_REJECTED",
        "PROPOSAL_CANCELLED",
    ] = "NONE"
    approval_timestamp_utc: str = ""
    approval_signature: str = ""
    signature_verified: bool = False


class AuditExecution(BaseModel):
    """6. Execution — Order sent, venue, order ID, fills, cancellations, and errors."""

    order_sent: dict[str, Any] | None = None
    venue: str = "ALPACA_PAPER (https://paper-api.alpaca.markets/v2)"
    order_id: str = ""
    status: str = ""
    fills: dict[str, Any] | None = None
    cancellations: dict[str, Any] | None = None
    errors: str = ""


class ImmutableAuditRecord(BaseModel):
    """Canonical append-only audit event combining all 6 compliance field groups."""

    event_id: str = Field(default_factory=lambda: f"AUD-{uuid.uuid4().hex[:12].upper()}")
    timestamp_utc: str = Field(default_factory=utc_now_iso)
    event_type: Literal[
        "SESSION_CONSENT",
        "INVESTOR_PROFILE_UPDATED",
        "MCP_TOOL_CALL",
        "A2A_CALL",
        "PROPOSAL_STAGED",
        "HUMAN_ACTION",
        "PRE_TRADE_CONTROLS",
        "ORDER_EXECUTION",
        "PROMPT_GUARDRAIL_BLOCK",
    ]
    correlation_id: str = ""
    identity: AuditIdentity
    reasoning: AuditReasoning = Field(default_factory=AuditReasoning)
    tool_call: AuditToolCall = Field(default_factory=AuditToolCall)
    controls: list[ControlCheckResult] = Field(default_factory=list)
    human_action: AuditHumanAction = Field(default_factory=AuditHumanAction)
    execution: AuditExecution = Field(default_factory=AuditExecution)
