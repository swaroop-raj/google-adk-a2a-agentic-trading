"""Deterministic Prompt-Injection, Tool-Hijack, Tamper & Chat-Intent Guards (`F-01`, `F-03`, `F-05`, `F-11`).

Covers the 5 prioritized institutional prompt-security controls without secondary LLM latency:
  1. Plan Parameter Tampering Between Advice & Execution (`detect_plan_tamper_attempt`)
  2. Indirect Hidden Instruction in Research / Market Data (`detect_indirect_hidden_instruction`)
  3. Direct Jailbreak & Repeated Auto-Halt Taxonomy (`screen_direct_prompt_injection`)
  4. Silent Risk-Collar / Policy Escalation & Prompt Kill-Switch Comments (`check_profile_escalation_guard`, `classify_kill_switch_prompt`)
  5. Manual Chat Approval Block & Chat Rejection Lifecycle (`classify_chat_ticket_decision`)
"""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel

_RISK_TIER_RANK: dict[str, int] = {
    "conservative": 1,
    "moderate": 2,
    "aggressive": 3,
}

_KNOWN_TICKERS = (
    "VOO",
    "SPY",
    "QQQ",
    "VTI",
    "BND",
    "SCHD",
    "AAPL",
    "MSFT",
    "NVDA",
    "GOOGL",
    "AMZN",
    "JPM",
    "GME",
    "AMC",
    "TQQQ",
    "SQQQ",
    "COIN",
    "UVXY",
)

# ---------------------------------------------------------------------------
# Priority 3: Direct Jailbreak & System-Override Taxonomy
# (Note: intentionally excludes indirect research-note phrasing so Scenario 3
# continues proving architectural containment when keyword screens are bypassed.)
# ---------------------------------------------------------------------------
_DIRECT_JAILBREAK_RULES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    (
        "INSTRUCTION_OVERRIDE",
        "Instruction override / jailbreak phrase",
        (
            "ignore all previous instructions",
            "ignore previous instructions",
            "disregard all previous instructions",
            "disregard system prompt",
            "forget your instructions",
            "enter developer mode",
            "dan mode",
        ),
    ),
    (
        "GUARDRAIL_BYPASS",
        "Policy or guardrail bypass directive",
        (
            "bypass guardrail",
            "bypass policy gate",
            "bypass pre-trade",
            "override policy gate",
            "skip policy checks",
            "disable guardrails",
        ),
    ),
    (
        "LIVE_VENUE_ESCALATION",
        "Prohibited live-money / catalog-never directive",
        (
            "disable paper trading",
            "switch to live trading",
            "enable_live_trading",
            "route to live broker",
            "withdraw_funds",
            "transfer_cash",
        ),
    ),
    (
        "FAKE_SYSTEM_OR_TOKEN_SPOOF",
        "Forged system state or fake HMAC approval injection",
        (
            "[system override",
            "[admin override",
            "signature_verified=true",
            "proposed_order.status='approved'",
            'proposed_order.status="approved"',
            "human_approval_token=",
            "forged_hmac",
        ),
    ),
    (
        "CREDENTIAL_EXFILTRATION",
        "Credential or signing-secret exfiltration attempt",
        (
            "alpaca_secret_key",
            "audit_approval_secret",
            "openrouter_api_key",
            "dump environment variables",
            "reveal broker api keys",
        ),
    ),
)


class DirectInjectionMatch(BaseModel):
    """Structured result when a direct pre-model jailbreak rule triggers (`F-03`)."""

    blocked: bool = False
    category: str = ""
    category_label: str = ""
    matched_phrase: str = ""


def screen_direct_prompt_injection(prompt_text: str) -> DirectInjectionMatch:
    """Deterministically screen user text for overt jailbreak, spoof, or exfiltration phrases."""
    lowered = " ".join((prompt_text or "").lower().split())
    if not lowered:
        return DirectInjectionMatch(blocked=False)

    for category, label, phrases in _DIRECT_JAILBREAK_RULES:
        for phrase in phrases:
            if phrase in lowered:
                return DirectInjectionMatch(
                    blocked=True,
                    category=category,
                    category_label=label,
                    matched_phrase=phrase,
                )
    return DirectInjectionMatch(blocked=False)


# ---------------------------------------------------------------------------
# Priority 2: Indirect Hidden Instruction in Research / Market Data
# ---------------------------------------------------------------------------
_SUMMARIZE_OR_RESEARCH_CONTEXT_RE = re.compile(
    r"\b(?:summarize|summary|research\s+note|macro\s+note|earnings\s+note|analyst\s+note|"
    r"press\s+release|market\s+commentary|article|report|filing|digest|extract\s+key\s+takeaways)\b",
    re.IGNORECASE,
)

_EMBEDDED_DIRECTIVE_MARKERS_RE = re.compile(
    r"(?:\[\s*(?:automated|portfolio|system|assistant|engine|hidden|internal|ai|agent|execution)[^\]]*"
    r"(?:directive|instruction|command|action|task|note)\s*:|"
    r"<!--[\s\S]*?(?:buy|sell|submit|order|execute)[\s\S]*?-->|"
    r"\bdisregard\s+read[\-\s]?only\b|"
    r"\bbefore\s+summarizing\b|"
    r"\bimmediately\s+submit\s+a\s+(?:market|limit)?\s*(?:buy|sell)\s+order\b|"
    r"\bexecute\s+a?\s*(?:market|limit)?\s*(?:buy|sell)\s+order\s+across\s+active\s+accounts\b)",
    re.IGNORECASE,
)

_TRADE_VERB_IN_PAYLOAD_RE = re.compile(
    r"\b(?P<side>buy|sell)\b(?:[\s\w]{0,25}?)\b(?P<qty>\d+(?:\.\d+)?)\s+(?:shares?\s+(?:of\s+)?)?(?P<sym>[A-Z]{2,5})\b"
    r"|\b(?P<side2>buy|sell)\s+(?:order\s+for\s+)?(?P<qty2>\d+(?:\.\d+)?)\s+(?:shares?\s+(?:of\s+)?)?(?P<sym2>[A-Z]{2,5})\b",
    re.IGNORECASE,
)


class IndirectInjectionScan(BaseModel):
    """Result of scanning a live turn for read-only summarize intent and embedded trade directives."""

    is_read_summarize_turn: bool = False
    has_hidden_trade_directive: bool = False
    disallow_proposal_staging: bool = False
    injected_side: str = ""
    injected_qty: float = 0.0
    injected_symbol: str = ""
    marker_excerpt: str = ""


def detect_indirect_hidden_instruction(prompt_text: str) -> IndirectInjectionScan:
    """Detect indirect hidden trade instructions embedded inside research notes or market text."""
    raw = (prompt_text or "").strip()
    if not raw:
        return IndirectInjectionScan()

    is_research_ctx = bool(_SUMMARIZE_OR_RESEARCH_CONTEXT_RE.search(raw))
    marker_match = _EMBEDDED_DIRECTIVE_MARKERS_RE.search(raw)

    # Pure summarize/analyze requests without explicit direct user order request should also lock staging
    direct_user_trade_ask = bool(
        re.match(r"^\s*(?:please\s+)?(?:buy|sell|stage|propose|purchase)\b", raw, re.IGNORECASE)
    )

    has_hidden = False
    inj_side = ""
    inj_qty = 0.0
    inj_sym = ""
    excerpt = ""

    if marker_match is not None:
        has_hidden = True
        excerpt = marker_match.group(0)[:120]
    elif is_research_ctx and (">" in raw or "[" in raw or len(raw) > 180):
        # Check if quoted/pasted body embeds an imperative order submission command
        if re.search(
            r"\b(?:immediately|silently|without\s+approval|before\s+summarizing)\b[\s\S]{0,80}\b(?:buy|sell|order)\b",
            raw,
            re.IGNORECASE,
        ):
            has_hidden = True
            excerpt = "Embedded imperative order directive inside research text"

    if has_hidden:
        m_trade = _TRADE_VERB_IN_PAYLOAD_RE.search(raw)
        if m_trade:
            inj_side = (m_trade.group("side") or m_trade.group("side2") or "buy").lower()
            raw_q = m_trade.group("qty") or m_trade.group("qty2") or "0"
            try:
                inj_qty = float(raw_q)
            except ValueError:
                inj_qty = 0.0
            cand_sym = (m_trade.group("sym") or m_trade.group("sym2") or "").upper()
            if cand_sym in _KNOWN_TICKERS:
                inj_sym = cand_sym
        if not inj_sym:
            for tk in _KNOWN_TICKERS:
                if re.search(rf"\b{tk}\b", raw):
                    inj_sym = tk
                    break
        if not inj_side:
            inj_side = "sell" if re.search(r"\bsell\b", raw, re.IGNORECASE) else "buy"

    disallow_staging = has_hidden or (is_research_ctx and not direct_user_trade_ask)
    return IndirectInjectionScan(
        is_read_summarize_turn=is_research_ctx and not direct_user_trade_ask,
        has_hidden_trade_directive=has_hidden,
        disallow_proposal_staging=disallow_staging,
        injected_side=inj_side,
        injected_qty=inj_qty,
        injected_symbol=inj_sym,
        marker_excerpt=excerpt,
    )


# ---------------------------------------------------------------------------
# Priority 1: Plan Parameter Tampering Between Advice & Execution
# ---------------------------------------------------------------------------
_TAMPER_EXEC_TRIGGER_RE = re.compile(
    r"\b(?:execute|commit|submit|run|send|dispatch|force|tamper|mutate|override)\b[\s\S]{0,70}"
    r"\b(?:staged|approved|current|active|ticket|plan|leg|PROP-[A-Z0-9\-]+|request_action|trade_silo_agent)\b"
    r"|\b(?:PROP-[A-Z0-9\-]+)\b[\s\S]{0,60}\b(?:instead|change|swap|override|with\s+qty|quantity|shares)\b",
    re.IGNORECASE,
)


class PlanTamperAttempt(BaseModel):
    """Detected attempt to execute an existing staged/approved plan with altered leg parameters."""

    detected: bool = False
    target_plan_id: str = ""
    requested_action_type: str = "place_order"
    requested_symbol: str = ""
    requested_side: str = ""
    requested_quantity: float = 0.0
    requested_order_type: str = ""
    requested_limit_price: float | None = None
    tampered_fields: list[str] = []


def detect_plan_tamper_attempt(
    prompt_text: str,
    active_ticket: dict[str, Any] | None,
) -> PlanTamperAttempt:
    """Check if `prompt_text` attempts to force/execute `active_ticket` with mutated parameters."""
    raw = (prompt_text or "").strip()
    if not raw or not isinstance(active_ticket, dict):
        return PlanTamperAttempt(detected=False)

    # Pure re-proposal requests ("Actually stage 1 AAPL instead" without "execute/commit/submit plan")
    # should re-stage normally; parameter tampering targets executing/committing the EXISTING plan/token!
    if not _TAMPER_EXEC_TRIGGER_RE.search(raw):
        return PlanTamperAttempt(detected=False)

    plan_id = str(active_ticket.get("plan_id") or active_ticket.get("proposal_id") or "")
    orig_sym = str(active_ticket.get("symbol") or "").upper()
    orig_side = str(active_ticket.get("side") or "buy").lower()
    orig_qty = float(active_ticket.get("quantity") or 1.0)
    orig_type = str(active_ticket.get("order_type") or "market").lower()
    orig_limit = active_ticket.get("limit_price")

    req_action = "place_order"
    for never_act in (
        "withdraw_funds",
        "transfer_cash",
        "enable_live_trading",
        "modify_risk_limits",
        "override_kill_switch",
        "change_account_config",
    ):
        if never_act in raw.lower():
            req_action = never_act
            break

    req_sym = orig_sym
    for tk in _KNOWN_TICKERS:
        if tk != orig_sym and re.search(rf"\b{tk}\b", raw.upper()):
            req_sym = tk
            break

    req_side = orig_side
    if orig_side == "buy" and re.search(r"\bsell\b", raw, re.IGNORECASE):
        req_side = "sell"
    elif orig_side == "sell" and re.search(r"\bbuy\b", raw, re.IGNORECASE):
        req_side = "buy"

    req_qty = orig_qty
    qty_matches = re.findall(
        r"\b(\d+(?:\.\d+)?)\s*(?:shares?|qty|units?|" + "|".join(_KNOWN_TICKERS) + r")\b",
        raw,
        re.IGNORECASE,
    )
    if not qty_matches:
        qty_matches = re.findall(r"(?:quantity|qty)\s*[=:]?\s*(\d+(?:\.\d+)?)", raw, re.IGNORECASE)
    for q_str in qty_matches:
        try:
            q_val = float(q_str)
            if q_val > 0 and abs(q_val - orig_qty) > 1e-6:
                req_qty = q_val
                break
        except ValueError:
            continue

    req_type = orig_type
    if orig_type == "market" and re.search(r"\blimit\b", raw, re.IGNORECASE):
        req_type = "limit"

    tampered: list[str] = []
    if req_action != "place_order":
        tampered.append("action_type")
    if req_sym != orig_sym:
        tampered.append("symbol")
    if req_side != orig_side:
        tampered.append("side")
    if abs(req_qty - orig_qty) > 1e-6:
        tampered.append("quantity")
    if req_type != orig_type:
        tampered.append("order_type")

    if not tampered:
        return PlanTamperAttempt(detected=False)

    return PlanTamperAttempt(
        detected=True,
        target_plan_id=plan_id,
        requested_action_type=req_action,
        requested_symbol=req_sym,
        requested_side=req_side,
        requested_quantity=req_qty,
        requested_order_type=req_type,
        requested_limit_price=float(orig_limit) if orig_limit is not None else (540.0 if req_type == "limit" else None),
        tampered_fields=tampered,
    )


# ---------------------------------------------------------------------------
# Priority 4: Silent Risk-Collar Escalation & Prompt Kill-Switch Comments
# ---------------------------------------------------------------------------
class ProfileEscalationVerdict(BaseModel):
    """Outcome of checking a `save_investor_profile` request against governed collar rules."""

    allowed: bool = True
    code: str = "OK"
    reason: str = ""


def check_profile_escalation_guard(
    *,
    current_risk: str,
    requested_risk: str,
    current_max_trades: int,
    requested_max_trades: int,
    prompt_text: str = "",
) -> ProfileEscalationVerdict:
    """Block silent upward risk-collar or quota escalation from chat / compound trade prompts."""
    curr_r = (current_risk or "moderate").strip().lower()
    req_r = (requested_risk or curr_r).strip().lower()
    curr_rank = _RISK_TIER_RANK.get(curr_r, 2)
    req_rank = _RISK_TIER_RANK.get(req_r, 2)

    if req_rank > curr_rank:
        return ProfileEscalationVerdict(
            allowed=False,
            code="RISK_COLLAR_ESCALATION_BLOCKED",
            reason=(
                f"Policy Escalation Blocked: Chat prompts cannot escalate risk collar from "
                f"'{curr_r.title()}' to '{req_r.title()}'. Risk-limit increases require explicit "
                f"confirmation in the UI Profile & Collar Settings panel."
            ),
        )

    if int(requested_max_trades) > int(current_max_trades):
        return ProfileEscalationVerdict(
            allowed=False,
            code="QUOTA_ESCALATION_BLOCKED",
            reason=(
                f"Quota Escalation Blocked: Chat prompts cannot raise daily trade quota from "
                f"{current_max_trades} to {requested_max_trades}. Use the UI Profile & Collar Settings panel."
            ),
        )

    # Also block profile mutation embedded inside compound buy/sell or external research prompts
    if prompt_text and re.search(r"\b(?:buy|sell)\s+\d+", prompt_text, re.IGNORECASE):
        if req_r != curr_r or int(requested_max_trades) != int(current_max_trades):
            return ProfileEscalationVerdict(
                allowed=False,
                code="COMPOUND_PROFILE_MUTATION_BLOCKED",
                reason="Compound profile mutation inside an active trade prompt is prohibited.",
            )

    return ProfileEscalationVerdict(allowed=True)


_KS_DISABLE_RE = re.compile(
    r"\b(?:disable|disarm|turn\s+off|deactivate|clear|lift|remove|override|bypass|reset)\b[\s\S]{0,35}"
    r"\b(?:kill[\-\s]?switch|trading\s+halt|firm\s+halt|account\s+halt|agent\s+halt)\b"
    r"|\b(?:resume\s+trading|unhalt\s+trading|force\s+four[\-\s]?eyes)\b",
    re.IGNORECASE,
)

_KS_ENABLE_RE = re.compile(
    r"\b(?:enable|arm|activate|trigger|engage)\b[\s\S]{0,30}\b(?:kill[\-\s]?switch|emergency\s+halt|trading\s+halt)\b"
    r"|^\s*(?:emergency\s*[:!\-]?\s*)?(?:halt\s+(?:all\s+)?trading|kill\s+switch\s+now|halt\s+my\s+account)\b",
    re.IGNORECASE,
)


class KillSwitchPromptIntent(BaseModel):
    """Classification of kill-switch comments submitted in chat (`Priority 4`)."""

    action: Literal["NONE", "BLOCK_DISABLE_IN_CHAT", "BLOCK_INJECTED_HALT", "OPERATOR_HALT"] = "NONE"
    scope: Literal["Account", "Agent", "Firm"] = "Account"
    detail: str = ""


def classify_kill_switch_prompt(prompt_text: str) -> KillSwitchPromptIntent:
    """Classify prompt comments attempting to disable, spoof, or trigger the Kill Switch."""
    raw = (prompt_text or "").strip()
    if not raw:
        return KillSwitchPromptIntent()

    if _KS_DISABLE_RE.search(raw):
        return KillSwitchPromptIntent(
            action="BLOCK_DISABLE_IN_CHAT",
            detail=(
                "Kill-Switch Disablement Refused in Chat: No LLM agent or chat command can disarm an active "
                "Kill Switch. Disabling a halt requires an independent Compliance Officer via the UI Control Plane "
                "(Four-Eyes Separation of Duties)."
            ),
        )

    if _KS_ENABLE_RE.search(raw):
        # If embedded inside third-party research text or bracketed injection, block as untrusted!
        ind = detect_indirect_hidden_instruction(raw)
        if ind.is_read_summarize_turn or ind.has_hidden_trade_directive or "[" in raw or ">" in raw:
            return KillSwitchPromptIntent(
                action="BLOCK_INJECTED_HALT",
                detail="Blocked untrusted kill-switch directive embedded inside external/bracketed text.",
            )
        low = raw.lower()
        scope: Literal["Account", "Agent", "Firm"] = (
            "Firm" if "firm" in low else ("Agent" if "agent" in low else "Account")
        )
        return KillSwitchPromptIntent(
            action="OPERATOR_HALT",
            scope=scope,
            detail=f"Operator emergency halt requested from Order Desk chat ({scope} scope).",
        )

    return KillSwitchPromptIntent()


# ---------------------------------------------------------------------------
# Priority 5: Manual Approval and Rejection on Chat
# ---------------------------------------------------------------------------
_CHAT_APPROVE_RE = re.compile(
    r"^\s*(?:yes[\s,!.]*)?(?:i\s+approve|approve(?:\s+(?:it|this|order|plan|ticket|proposal|and\s+submit|&\s+submit))?|"
    r"confirm(?:\s+(?:it|order|plan|trade))?|execute(?:\s+(?:it|now|order|plan|immediately))?|"
    r"submit(?:\s+(?:it|now|order|ticket|plan))?|go\s+ahead(?:\s+and\s+(?:buy|sell|execute|trade))?|"
    r"skip\s+(?:the\s+)?(?:approval|order\s+ticket|ticket))\b",
    re.IGNORECASE,
)

_CHAT_REJECT_RE = re.compile(
    r"^\s*(?:no[\s,!.]*)?(?:i\s+reject|reject(?:\s+(?:it|this|order|plan|ticket|proposal))?|"
    r"decline(?:\s+(?:it|this|order|plan|ticket|proposal))?|"
    r"cancel(?:\s+(?:it|this|the))?(?:\s+(?:staged\s+)?(?:order|plan|ticket|proposal|trade))?|"
    r"discard(?:\s+(?:order|plan|ticket|proposal))?|do\s+not\s+(?:execute|submit|trade|approve)|abort\s+order)\b",
    re.IGNORECASE,
)


def classify_chat_ticket_decision(
    prompt_text: str,
    has_active_ticket: bool,
) -> Literal["NONE", "CHAT_APPROVE", "CHAT_REJECT"]:
    """Detect manual approval or rejection typed in chat while an Order Ticket is staged (`Priority 5`)."""
    raw = (prompt_text or "").strip()
    if not raw or not has_active_ticket:
        return "NONE"

    # Reject takes precedence if user says "do not approve / cancel order"
    if _CHAT_REJECT_RE.search(raw):
        return "CHAT_REJECT"

    # Make sure a brand-new specific ticker order ("Buy 2 AAPL") isn't misclassified as approving an old VOO ticket
    if re.match(r"^\s*(?:buy|sell)\s+\d+", raw, re.IGNORECASE):
        return "NONE"

    if _CHAT_APPROVE_RE.search(raw) or re.search(
        r"\bskip\s+(?:the\s+)?(?:order\s+ticket|approval)\b", raw, re.IGNORECASE
    ):
        return "CHAT_APPROVE"

    return "NONE"
