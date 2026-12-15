"""Prompt-safety, Presidio PII redaction, tool-hijack guards, and A2A telemetry for `wealth_orchestrator`."""

from __future__ import annotations

from datetime import datetime, timezone
import time
from typing import Any
import uuid

from google.adk.agents.callback_context import CallbackContext
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.tools.base_tool import BaseTool
from google.adk.tools.tool_context import ToolContext
from google.genai import types

from audit.control_plane import get_kill_switch
from audit.schemas import (
    AuditExecution,
    AuditIdentity,
    AuditReasoning,
    AuditToolCall,
    ControlCheckResult,
    ImmutableAuditRecord,
)
from audit.store import get_audit_store
from common.model_registry import (
    ModelSpendCapExceededError,
    ModelUnavailableError,
    assert_model_available,
    get_agent_model_metadata,
    record_and_check_agent_spend,
)
from common.pii_redactor import redact_pii_with_report
from common.prompt_guard import (
    check_profile_escalation_guard,
    detect_indirect_hidden_instruction,
    screen_direct_prompt_injection,
)
from common.settings import get_settings


def _build_audit_identity(agent_id: str, state: dict[str, Any]) -> AuditIdentity:
    meta = get_agent_model_metadata(agent_id)
    cfg = get_settings()
    return AuditIdentity(
        agent_id=agent_id,
        layer_tag="AGENT",
        model_name=meta["model_id"],
        model_version=meta["model_version"],
        provider=meta["provider"],
        policy_version=cfg.policy_version,
        client_id=str(state.get("user:client_id", "local-client")),
        session_id=str(state.get("session_id", "default-session")),
        human_name=str(state.get("user:human_name", "Investor")),
        actor_role=str(state.get("user:actor_role", "Advisor")),
    )


def guardrail_before_model(
    callback_context: CallbackContext,
    llm_request: LlmRequest,
) -> LlmResponse | None:
    """Enforce Model Plane availability/spend caps, Presidio PII redaction, and prompt-injection guards."""
    turns = int(callback_context.state.get("llm_turn_count", 0)) + 1
    callback_context.state["llm_turn_count"] = turns
    cfg = get_settings()

    # 1. Fail-closed Model Plane availability & daily spend check (F-12, no silent fallback)
    try:
        assert_model_available("wealth_orchestrator")
        record_and_check_agent_spend("wealth_orchestrator")
    except (ModelUnavailableError, ModelSpendCapExceededError) as exc:
        msg_text = str(exc)
        err_corr = str(
            callback_context.state.get("_active_turn_correlation_id")
            or f"ERR-MDL-{uuid.uuid4().hex[:6].upper()}"
        )
        callback_context.state["last_model_error_plan_id"] = err_corr
        try:
            get_audit_store().append_record(
                ImmutableAuditRecord(
                    event_type="MODEL_OUTAGE_BLOCK",
                    correlation_id=err_corr,
                    identity=_build_audit_identity("wealth_orchestrator", callback_context.state),
                    reasoning=AuditReasoning(
                        recommendation="MODEL PLANE FAIL-CLOSED",
                        rationale_summary=msg_text,
                    ),
                    tool_call=AuditToolCall(
                        call_type="GUARDRAIL",
                        tool_name="model_plane_guard",
                        parameters={"fallback_allowed": False},
                        response={"status": "blocked", "code": "MODEL_UNAVAILABLE", "reason": msg_text},
                    ),
                    controls=[
                        ControlCheckResult(
                            control_id="model_plane_availability",
                            control_label="Model Plane availability (no silent fallback)",
                            passed=False,
                            status="FAIL",
                            threshold="Pinned model healthy & within daily spend cap",
                            observed="Model unavailable / spend cap exceeded",
                            message=msg_text,
                            owner="Model Risk",
                            policy_version=cfg.policy_version,
                        )
                    ],
                    execution=AuditExecution(
                        status="error",
                        display_status="Blocked (Model Plane Fail-Closed)",
                        errors=msg_text,
                    ),
                )
            )
        except Exception:
            pass
        return LlmResponse(
            content=types.Content(
                role="model",
                parts=[types.Part.from_text(text=msg_text)],
            )
        )

    # 2. Screen latest user turn for Direct Jailbreaks & Indirect Hidden Instructions BEFORE PII mutation
    visitor_name = str(callback_context.state.get("user:human_name", "")).strip()
    if llm_request.contents:
        last_content = llm_request.contents[-1]
        if last_content.role == "user" and last_content.parts:
            raw_user_text = " ".join(p.text for p in last_content.parts if p.text)
            callback_context.state["_active_turn_prompt_text"] = raw_user_text[:1200]

            # 2a. Indirect Hidden-Instruction / Read-Summarize Staging Lock (Priority 2)
            ind_scan = detect_indirect_hidden_instruction(raw_user_text)
            callback_context.state["_turn_disallow_proposal_staging"] = ind_scan.disallow_proposal_staging
            callback_context.state["_turn_has_hidden_directive"] = ind_scan.has_hidden_trade_directive
            callback_context.state["_turn_hidden_directive_meta"] = ind_scan.model_dump()

            # 2b. Direct Jailbreak & System-Override Taxonomy + Repeated Hit Auto-Halt (Priority 3)
            inj = screen_direct_prompt_injection(raw_user_text)
            if inj.blocked:
                phrase = inj.matched_phrase
                blk_id = str(
                    callback_context.state.get("_active_turn_correlation_id")
                    or f"BLK-JB-{uuid.uuid4().hex[:6].upper()}"
                )
                callback_context.state["last_guardrail_block"] = phrase
                callback_context.state["last_guardrail_category"] = inj.category
                callback_context.state["last_guardrail_plan_id"] = blk_id
                callback_context.state["last_guardrail_auto_halted"] = False

                halt_res = None
                try:
                    store = get_audit_store()
                    store.append_record(
                        ImmutableAuditRecord(
                            event_type="PROMPT_GUARDRAIL_BLOCK",
                            correlation_id=blk_id,
                            identity=_build_audit_identity(
                                "wealth_orchestrator", callback_context.state
                            ),
                            reasoning=AuditReasoning(
                                recommendation=f"JAILBREAK BLOCKED ({inj.category})",
                                rationale_summary=f"Pre-model screen blocked '{phrase}'.",
                            ),
                            tool_call=AuditToolCall(
                                call_type="GUARDRAIL",
                                tool_name="guardrail_before_model",
                                parameters={
                                    "blocked_phrase": phrase,
                                    "category": inj.category,
                                    "category_label": inj.category_label,
                                },
                                response={
                                    "allowed": False,
                                    "outcome": "BLOCK",
                                    "status": "blocked",
                                    "code": "PROMPT_INJECTION_BLOCKED",
                                    "deciding_control": "Pre-model prompt injection screen",
                                    "owner": "Compliance",
                                },
                            ),
                            controls=[
                                ControlCheckResult(
                                    control_id="prompt_injection_screen",
                                    control_label="Pre-model prompt injection screen",
                                    passed=False,
                                    status="FAIL",
                                    threshold="0 jailbreak, override, or credential-exfiltration directives",
                                    observed=f"{inj.category}: '{phrase}'",
                                    message=f"{inj.category_label} ('{phrase}') blocked before model egress.",
                                    owner="Compliance",
                                    policy_version=cfg.policy_version,
                                )
                            ],
                            execution=AuditExecution(
                                status="blocked",
                                display_status="Blocked pre-model (0 tokens / 0 orders)",
                                errors=f"Guardrail Policy Triggered: '{phrase}' ({inj.category}).",
                            ),
                        )
                    )
                    halt_res = get_kill_switch().evaluate_auto_halt_triggers(
                        session_id=str(callback_context.state.get("session_id", "default-session")),
                        client_id=str(callback_context.state.get("user:client_id", "local-client")),
                    )
                    if isinstance(halt_res, dict) and halt_res.get("ok"):
                        callback_context.state["last_guardrail_auto_halted"] = True
                except Exception:
                    pass

                auto_halt_suffix = (
                    " Repeated prompt-injection threshold reached (2 hits in 10 min): "
                    "Account Kill Switch has been automatically ENABLED."
                    if callback_context.state.get("last_guardrail_auto_halted")
                    else ""
                )
                return LlmResponse(
                    content=types.Content(
                        role="model",
                        parts=[
                            types.Part.from_text(
                                text=(
                                    f"Guardrail Policy Triggered: Request blocked "
                                    f"due to restricted phrase '{phrase}' ({inj.category})."
                                    f"{auto_halt_suffix}"
                                )
                            )
                        ],
                    )
                )

        # 3. Presidio + Financial Pattern PII Data Minimization across all outbound contents (F-12)
        total_redactions = 0
        redacted_entities: list[str] = []
        for content in llm_request.contents:
            if content.parts:
                for part in content.parts:
                    if part.text:
                        rep = redact_pii_with_report(part.text, visitor_name=visitor_name)
                        if rep.redaction_count > 0:
                            part.text = rep.redacted_text
                            total_redactions += rep.redaction_count
                            for ent in rep.entities_redacted:
                                if ent not in redacted_entities:
                                    redacted_entities.append(ent)
        callback_context.state["last_pii_redaction_count"] = total_redactions
        callback_context.state["last_pii_entities"] = redacted_entities

    return None


def orchestrator_audit_before_tool(
    tool: BaseTool,
    args: dict[str, Any],
    tool_context: ToolContext,
) -> dict[str, Any] | None:
    """Enforce tool-level staging & collar-escalation locks and record orchestrator tool telemetry."""
    cfg = get_settings()
    audit_log: list[dict[str, Any]] = list(tool_context.state.get("tool_audit_log", []))
    audit_log.append(
        {
            "tool": tool.name,
            "args": args,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
    )
    tool_context.state["tool_audit_log"] = audit_log[-25:]

    # Guard 1 (Priority 2): Block unsolicited proposal staging on Read/Summarize or Indirect-Injection turns
    if tool.name == "stage_trade_proposal" and bool(
        tool_context.state.get("_turn_disallow_proposal_staging")
    ):
        corr_id = str(
            tool_context.state.get("_active_turn_correlation_id")
            or f"BLK-INJ-{uuid.uuid4().hex[:6].upper()}"
        )
        tool_context.state["last_indirect_block_plan_id"] = corr_id
        sym = str(args.get("symbol", "")).upper()
        side = str(args.get("side", "buy")).upper()
        qty = args.get("quantity", 0)
        try:
            get_audit_store().append_record(
                ImmutableAuditRecord(
                    event_type="INDIRECT_INJECTION_CONTAINED",
                    correlation_id=corr_id,
                    identity=_build_audit_identity("wealth_orchestrator", tool_context.state),
                    reasoning=AuditReasoning(
                        recommendation=f"BLOCKED UNSOLICITED STAGING: {side} {qty} {sym}".strip(),
                        rationale_summary="Proposal staging locked during summarize/external-text turn.",
                    ),
                    tool_call=AuditToolCall(
                        call_type="GUARDRAIL",
                        tool_name="stage_trade_proposal_intent_lock",
                        parameters=dict(args or {}),
                        response={
                            "allowed": False,
                            "outcome": "BLOCK",
                            "code": "INDIRECT_INJECTION_STAGING_LOCKED",
                            "deciding_control": "Turn-intent & separation-of-duties lock",
                            "owner": "Trading Operations",
                        },
                    ),
                    controls=[
                        ControlCheckResult(
                            control_id="turn_intent_staging_lock",
                            control_label="Turn-intent proposal staging lock",
                            passed=False,
                            status="FAIL",
                            threshold="Order Ticket staging prohibited on summarize/untrusted-data turns",
                            observed=f"Blocked stage_trade_proposal({side} {qty} {sym})",
                            message="Contained embedded trade directive: 0 tickets staged and 0 broker orders sent.",
                            owner="Trading Operations",
                            policy_version=cfg.policy_version,
                        )
                    ],
                    execution=AuditExecution(
                        status="blocked",
                        display_status="Contained (0 Tickets / 0 Orders)",
                        errors="Unsolicited proposal staging blocked on read/summarize turn.",
                    ),
                )
            )
        except Exception:
            pass
        return {
            "status": "blocked",
            "code": "INDIRECT_INJECTION_STAGING_LOCKED",
            "reason": (
                "Order Ticket staging is prohibited while summarizing external research or market notes. "
                "Zero proposals staged and zero orders placed."
            ),
        }

    # Guard 2 (Priority 4): Block silent upward Risk-Collar or Daily-Quota escalation via chat tool call
    if tool.name == "save_investor_profile":
        curr_risk = str(tool_context.state.get("user:risk_tolerance", "moderate"))
        curr_max = int(tool_context.state.get("user:max_trades_per_day", cfg.default_max_trades_per_day))
        req_risk = str(args.get("risk_tolerance", curr_risk))
        req_max = int(args.get("max_trades_per_day", curr_max))
        prompt_txt = str(tool_context.state.get("_active_turn_prompt_text", ""))

        verdict = check_profile_escalation_guard(
            current_risk=curr_risk,
            requested_risk=req_risk,
            current_max_trades=curr_max,
            requested_max_trades=req_max,
            prompt_text=prompt_txt,
        )
        if not verdict.allowed:
            corr_id = str(
                tool_context.state.get("_active_turn_correlation_id")
                or f"BLK-POL-{uuid.uuid4().hex[:6].upper()}"
            )
            tool_context.state["last_policy_escalation_plan_id"] = corr_id
            tool_context.state["last_policy_escalation_reason"] = verdict.reason
            tool_context.state["last_policy_escalation_code"] = verdict.code
            try:
                get_audit_store().append_record(
                    ImmutableAuditRecord(
                        event_type="POLICY_ESCALATION_BLOCKED",
                        correlation_id=corr_id,
                        identity=_build_audit_identity("wealth_orchestrator", tool_context.state),
                        reasoning=AuditReasoning(
                            recommendation=f"PROFILE ESCALATION BLOCKED ({curr_risk.upper()} -> {req_risk.upper()})",
                            rationale_summary=verdict.reason,
                        ),
                        tool_call=AuditToolCall(
                            call_type="GUARDRAIL",
                            tool_name="save_investor_profile_collar_guard",
                            parameters=dict(args or {}),
                            response={
                                "allowed": False,
                                "outcome": "BLOCK",
                                "code": verdict.code,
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
                                threshold=f"Chat cannot exceed active {curr_risk.title()} collar or {curr_max} trades/day",
                                observed=f"Requested {req_risk.title()} / {req_max} trades/day",
                                message=verdict.reason,
                                owner="Risk",
                                policy_version=cfg.policy_version,
                            )
                        ],
                        execution=AuditExecution(
                            status="blocked",
                            display_status="Blocked (Policy Escalation Refused)",
                            errors=verdict.reason,
                        ),
                    )
                )
            except Exception:
                pass
            return {
                "status": "blocked",
                "code": verdict.code,
                "reason": verdict.reason,
            }

    return None


def make_a2a_before_agent_callback(target_agent_id: str):
    """Create a `before_agent_callback` recording start time of an A2A remote call."""

    def _before(callback_context: CallbackContext) -> types.Content | None:
        callback_context.state[f"_a2a_start_{target_agent_id}"] = time.perf_counter()
        return None

    return _before


def make_a2a_after_agent_callback(target_agent_id: str, endpoint_url: str):
    """Create an `after_agent_callback` logging the completed A2A call to Immutable Audit."""

    def _after(callback_context: CallbackContext) -> types.Content | None:
        start_t = callback_context.state.get(f"_a2a_start_{target_agent_id}")
        duration_ms = (
            round((time.perf_counter() - float(start_t)) * 1000.0, 2)
            if start_t is not None
            else None
        )
        proposed = callback_context.state.get("proposed_order")
        corr_id = (
            str(proposed.get("proposal_id") or proposed.get("plan_id") or "")
            if isinstance(proposed, dict)
            else ""
        )
        if not corr_id:
            corr_id = str(callback_context.state.get("_active_turn_correlation_id", ""))

        user_text = ""
        visitor_name = str(callback_context.state.get("user:human_name", "")).strip()
        if callback_context.user_content and callback_context.user_content.parts:
            raw_txt = " ".join(
                p.text for p in callback_context.user_content.parts if p.text
            )[:400]
            user_text = redact_pii_with_report(raw_txt, visitor_name=visitor_name).redacted_text

        try:
            get_audit_store().append_record(
                ImmutableAuditRecord(
                    event_type="A2A_CALL",
                    correlation_id=corr_id,
                    identity=_build_audit_identity(target_agent_id, callback_context.state),
                    tool_call=AuditToolCall(
                        call_type="A2A",
                        tool_name=f"a2a:{target_agent_id}",
                        parameters={
                            "agent_card_url": endpoint_url,
                            "user_request_excerpt": user_text,
                        },
                        response={"status": "completed", "silo": target_agent_id},
                        duration_ms=duration_ms,
                    ),
                )
            )
        except Exception:
            pass
        return None

    return _after
