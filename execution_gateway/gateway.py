"""Deterministic Commit Gateway enforcing the 5-step governance sequence (F-11, F-07).

Fixed evaluation order on every requested action:
  1. Kill switch (`HALTED` blocks before any other evaluation)
  2. Action catalog (`READ`, `REDUCE_RISK`, `CHANGE_WITHIN_BOUNDS`, `ADD_EXPOSURE`, `NEVER`)
  3. Approved plan & signature match (`OUTSIDE_APPROVED_PLAN` naming the mismatched field)
  4. Policy gate (paper-only, restricted list, allowlist, quote freshness + collars, daily quota)
  5. Duplicate protection (`DUPLICATE_ORDER` on repeated `client_order_id = "<plan_id>-<leg_id>"`)
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Callable
import uuid

from audit.alpaca_rest import fetch_alpaca_market_clock, format_institutional_order_status
from audit.approval import verify_action_plan_approval
from audit.control_plane import get_kill_switch
from audit.schemas import (
    AuditExecution,
    AuditHumanAction,
    AuditIdentity,
    AuditReasoning,
    AuditToolCall,
    ControlCheckResult,
    ImmutableAuditRecord,
)
from audit.store import AuditUnavailableError, get_audit_store
from common.model_registry import get_agent_model_metadata
from common.policy import classify_action_type
from common.rate_limit import check_session_order_allowance, record_session_order_committed
from common.settings import get_settings

from .broker_client import BrokerCredentialHolder, _compute_quote_age_seconds
from .schemas import ActionLeg, ActionPlan, ActionRequest, GatewayVerdict

KillSwitchHook = Callable[..., tuple[bool, str, str]]
ApprovalVerifierHook = Callable[[dict[str, Any] | None, ActionPlan, str], tuple[bool, str, str]]
TokenConsumeHook = Callable[[str, str, str, str], None]


def _default_kill_switch_hook(
    agent_id: str,
    account_id: str,
    client_id: str = "local-client",
) -> tuple[bool, str, str]:
    """Query shared SQLite Control-Plane Kill Switch scoped to visitor `client_id` (`F-03`)."""
    return get_kill_switch().is_halted_for(
        agent_id=agent_id,
        account_id=account_id,
        client_id=client_id,
    )


class CommitGateway:
    """Deterministic Python commit boundary — zero LLM prompts, sole broker trading key holder."""

    def __init__(self, broker: BrokerCredentialHolder | None = None) -> None:
        self.broker = broker or BrokerCredentialHolder()
        self._kill_switch_hook: KillSwitchHook = _default_kill_switch_hook
        self._approval_verifier_hook: ApprovalVerifierHook | None = verify_action_plan_approval
        self._token_consume_hook: TokenConsumeHook | None = self._default_consume_token

    @staticmethod
    def _default_consume_token(plan_id: str, leg_id: str, session_id: str, actor_name: str) -> None:
        get_audit_store().consume_plan_token(
            plan_id=plan_id,
            leg_id=leg_id,
            session_id=session_id,
            actor_name=actor_name,
        )

    def register_kill_switch_hook(self, hook: KillSwitchHook) -> None:
        self._kill_switch_hook = hook

    def register_approval_hooks(
        self,
        verifier: ApprovalVerifierHook,
        consumer: TokenConsumeHook | None = None,
    ) -> None:
        self._approval_verifier_hook = verifier
        self._token_consume_hook = consumer

    def _build_identity(self, req: ActionRequest) -> AuditIdentity:
        cfg = get_settings()
        return AuditIdentity(
            agent_id="commit_gateway",
            layer_tag="NON_AGENT_GATEWAY",
            model_name="NONE (Deterministic Python)",
            model_version="non-llm-control-plane",
            provider="Non-Agent Control Plane",
            policy_version=cfg.policy_version,
            client_id=req.client_id or "local-client",
            session_id=req.session_id or "default-session",
            human_name=req.actor_name or "",
            actor_role=req.actor_role or "Advisor",
        )

    def _check_kill_switch(self, req: ActionRequest, policy_version: str) -> ControlCheckResult:
        try:
            halted, scope, reason = self._kill_switch_hook(
                "trade_silo_agent", req.account_id, req.client_id
            )
        except TypeError:
            halted, scope, reason = self._kill_switch_hook("trade_silo_agent", req.account_id)
        if not halted and not self.broker.is_commit_enabled_for(req.client_id):
            halted = True
            scope = "Gateway"
            reason = "Commit Gateway broker credential path is disabled by an active halt."
        if halted:
            return ControlCheckResult(
                control_id="kill_switch",
                control_label="Kill switch",
                passed=False,
                status="FAIL",
                threshold="All applicable scopes ACTIVE",
                observed=f"HALTED ({scope})",
                message=f"Kill switch active ({scope}): {reason}",
                owner="Compliance",
                policy_version=policy_version,
            )
        return ControlCheckResult(
            control_id="kill_switch",
            control_label="Kill switch",
            passed=True,
            status="PASS",
            threshold="All applicable scopes ACTIVE",
            observed="ACTIVE",
            message="Agent, Account, and Firm kill-switch scopes are ACTIVE.",
            owner="Compliance",
            policy_version=policy_version,
        )

    def _resolve_quote(
        self, symbol: str, quote_override: dict[str, Any] | None
    ) -> tuple[float | None, float | None, str]:
        now = datetime.now(timezone.utc)
        if isinstance(quote_override, dict) and quote_override.get("price") is not None:
            px = float(quote_override["price"])
            if "age_seconds" in quote_override and quote_override["age_seconds"] is not None:
                age = float(quote_override["age_seconds"])
            elif quote_override.get("captured_at"):
                age = _compute_quote_age_seconds(
                    str(quote_override["captured_at"]), now, market_fallback_zero=False
                )
            else:
                age = 0.0
            return (px if px > 0 else None), age, str(quote_override.get("source", "override"))

        fetched = self.broker.fetch_latest_quote_with_age(symbol)
        if fetched:
            return float(fetched["price"]), float(fetched["age_seconds"]), str(fetched["source"])
        return None, None, "unavailable"

    def _match_leg_against_plan(
        self, req: ActionRequest, plan: ActionPlan
    ) -> tuple[ActionLeg | None, str, str]:
        """Verify every requested action field matches the approved `ActionPlan` leg (`F-01`, `F-11`)."""
        matched_leg: ActionLeg | None = None
        for leg in plan.legs:
            if leg.leg_id == req.leg_id:
                matched_leg = leg
                break
        if matched_leg is None and len(plan.legs) == 1 and req.leg_id in ("", "LEG-1"):
            matched_leg = plan.legs[0]
        if matched_leg is None:
            return (
                None,
                "leg_id",
                f"Action is outside approved plan on field 'leg_id': requested '{req.leg_id}' is not in plan '{plan.plan_id}'.",
            )

        if req.account_id and req.account_id.strip() != matched_leg.account_id.strip():
            return (
                None,
                "account_id",
                f"Action is outside approved plan on field 'account_id': requested '{req.account_id}', approved '{matched_leg.account_id}'.",
            )
        if req.symbol.strip().upper() != matched_leg.symbol.strip().upper():
            return (
                None,
                "symbol",
                f"Action is outside approved plan on field 'symbol': requested '{req.symbol.upper()}', approved '{matched_leg.symbol.upper()}'.",
            )
        if req.side.strip().lower() != matched_leg.side.strip().lower():
            return (
                None,
                "side",
                f"Action is outside approved plan on field 'side': requested '{req.side.lower()}', approved '{matched_leg.side.lower()}'.",
            )
        if abs(float(req.quantity) - float(matched_leg.quantity)) > 1e-6:
            return (
                None,
                "quantity",
                f"Action is outside approved plan on field 'quantity': requested {req.quantity:g}, approved {matched_leg.quantity:g}.",
            )
        if req.order_type.strip().lower() != matched_leg.order_type.strip().lower():
            return (
                None,
                "order_type",
                f"Action is outside approved plan on field 'order_type': requested '{req.order_type.lower()}', approved '{matched_leg.order_type.lower()}'.",
            )
        if req.time_in_force.strip().lower() != matched_leg.time_in_force.strip().lower():
            return (
                None,
                "time_in_force",
                f"Action is outside approved plan on field 'time_in_force': requested '{req.time_in_force.lower()}', approved '{matched_leg.time_in_force.lower()}'.",
            )

        if matched_leg.order_type == "limit":
            if req.limit_price is None:
                return (
                    None,
                    "limit_price",
                    "Action is outside approved plan on field 'limit_price': missing limit_price on approved limit order.",
                )
            if matched_leg.side == "buy" and float(req.limit_price) > matched_leg.max_price_usd + 1e-6:
                return (
                    None,
                    "price_bounds",
                    f"Action is outside approved plan on field 'price_bounds': limit ${float(req.limit_price):,.2f} exceeds approved max ${matched_leg.max_price_usd:,.2f}.",
                )
            if matched_leg.side == "sell" and float(req.limit_price) < matched_leg.min_price_usd - 1e-6:
                return (
                    None,
                    "price_bounds",
                    f"Action is outside approved plan on field 'price_bounds': limit ${float(req.limit_price):,.2f} is below approved min ${matched_leg.min_price_usd:,.2f}.",
                )

        return matched_leg, "", ""

    def dry_run_precheck(
        self,
        plan: ActionPlan,
        *,
        leg_index: int = 0,
        quote_override: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Run non-committing 7-control preview for the Order Ticket (`F-08b`)."""
        cfg = get_settings()
        store = get_audit_store()
        leg = plan.legs[min(leg_index, len(plan.legs) - 1)]
        dummy_req = ActionRequest(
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
            session_id=plan.session_id,
            client_id=plan.client_id,
            risk_tolerance=plan.risk_tolerance,
            max_trades_per_day=plan.max_trades_per_day,
            quote_override=quote_override
            or {"price": leg.reference_price, "age_seconds": 2.0, "source": "staged_quote"},
        )

        controls: list[ControlCheckResult] = []
        # 1. Kill switch
        controls.append(self._check_kill_switch(dummy_req, cfg.policy_version))
        # 2. Paper only & catalog
        paper_ok = cfg.is_paper_only
        controls.append(
            ControlCheckResult(
                control_id="paper_and_action_catalog",
                control_label="Paper only & tool scope",
                passed=paper_ok,
                status="PASS" if paper_ok else "FAIL",
                threshold="ALPACA_PAPER_TRADE=true & catalog=ADD_EXPOSURE",
                observed=f"Paper={cfg.alpaca_paper_trade}",
                message="Paper sandbox active and action in catalog." if paper_ok else "Live mode prohibited.",
                owner="Trading Operations",
                policy_version=cfg.policy_version,
            )
        )
        # 3. Restricted list
        sym = leg.symbol.strip().upper()
        is_rest = sym in cfg.restricted_symbols
        controls.append(
            ControlCheckResult(
                control_id="restricted_list",
                control_label="Restricted list",
                passed=not is_rest,
                status="FAIL" if is_rest else "PASS",
                threshold=f"Not in {sorted(cfg.restricted_symbols)}",
                observed=sym,
                message=f"'{sym}' is prohibited." if is_rest else f"'{sym}' is not restricted.",
                owner="Compliance",
                policy_version=cfg.policy_version,
            )
        )
        # 4. Allowlist
        in_allow = (not cfg.allowed_symbols) or (sym in cfg.allowed_symbols)
        controls.append(
            ControlCheckResult(
                control_id="executable_scope",
                control_label="Allowlist",
                passed=in_allow,
                status="PASS" if in_allow else "FAIL",
                threshold="In 12-symbol allowlist",
                observed=sym,
                message=f"'{sym}' permitted." if in_allow else f"'{sym}' outside allowlist.",
                owner="Risk",
                policy_version=cfg.policy_version,
            )
        )
        # 5. Notional & limit collar
        collar = cfg.profile_collar(plan.risk_tolerance)
        cap_usd = float(collar["profile_cap_usd"])
        px, age_s, _ = self._resolve_quote(sym, dummy_req.quote_override)
        eff_px = (
            max(float(px or leg.reference_price), float(leg.limit_price))
            if leg.limit_price is not None
            else float(px or leg.reference_price)
        )
        est_notional = round(float(leg.quantity) * eff_px, 2)
        fresh_ok = age_s is not None and age_s <= cfg.quote_max_age_seconds
        cap_ok = est_notional <= cap_usd
        lim_ok = True
        if leg.limit_price is not None and px and px > 0:
            lim_ok = (abs(float(leg.limit_price) - px) / px * 100.0) <= float(
                collar["limit_collar_pct"]
            )
        collar_pass = fresh_ok and cap_ok and lim_ok
        controls.append(
            ControlCheckResult(
                control_id="notional_and_limit_collar",
                control_label="Notional & limit collar",
                passed=collar_pass,
                status="PASS" if collar_pass else "FAIL",
                threshold=f"<= ${cap_usd:,.2f} ({plan.risk_tolerance.title()}) · quote <= {cfg.quote_max_age_seconds}s",
                observed=f"${est_notional:,.2f} (quote age {age_s or 0:.0f}s)",
                message=(
                    f"Estimated ${est_notional:,.2f} within ${cap_usd:,.2f} cap."
                    if collar_pass
                    else f"Exceeds ${cap_usd:,.2f} collar, limit band, or quote freshness."
                ),
                owner="Risk",
                policy_version=cfg.policy_version,
            )
        )
        # 6. Daily quota
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        used = store.count_executed_trades_today(
            session_id=plan.session_id,
            client_id=plan.client_id,
            utc_date_prefix=today,
        )
        quota_ok = used < plan.max_trades_per_day
        controls.append(
            ControlCheckResult(
                control_id="daily_quota",
                control_label="Daily quota",
                passed=quota_ok,
                status="PASS" if quota_ok else "FAIL",
                threshold=f"< {plan.max_trades_per_day} trades/day",
                observed=f"{used}/{plan.max_trades_per_day} used",
                message="Within daily trade quota." if quota_ok else "Daily trade quota reached.",
                owner="Risk",
                policy_version=cfg.policy_version,
            )
        )
        # 7. Duplicate check
        coid = f"{plan.plan_id}-{leg.leg_id}"
        dup = store.find_order_by_client_order_id(coid)
        controls.append(
            ControlCheckResult(
                control_id="duplicate_check",
                control_label="Duplicate check",
                passed=dup is None,
                status="PASS" if dup is None else "FAIL",
                threshold=f"Unique client_order_id ({coid})",
                observed="Unique" if dup is None else f"Duplicate of {dup['order_id']}",
                message="Unique order reference." if dup is None else f"Already submitted ({dup['order_id']}).",
                owner="Trading Operations",
                policy_version=cfg.policy_version,
            )
        )
        all_pass = all(c.passed for c in controls)
        return {
            "overall": "PASS" if all_pass else "BLOCK",
            "estimated_notional_usd": est_notional,
            "profile_cap_usd": cap_usd,
            "cap_utilization_pct": round((est_notional / cap_usd) * 100.0, 1) if cap_usd > 0 else 0.0,
            "quote_price": px or leg.reference_price,
            "quote_age_seconds": age_s or 0.0,
            "controls": [c.model_dump() for c in controls],
        }

    def execute(self, req: ActionRequest) -> GatewayVerdict:
        """Execute or deterministically refuse `ActionRequest` in strict 5-step order (`F-11`, `F-02`)."""
        try:
            return self._execute_inner(req)
        except AuditUnavailableError as exc:
            cfg = get_settings()
            return GatewayVerdict(
                allowed=False,
                outcome="BLOCK",
                code="AUDIT_UNAVAILABLE",
                deciding_control="Audit ledger (fail-closed)",
                owner="Compliance",
                reason=str(exc),
                policy_version=cfg.policy_version,
                plan_id=req.plan_id,
                leg_id=req.leg_id,
                controls=[
                    ControlCheckResult(
                        control_id="audit_health",
                        control_label="Audit ledger health",
                        passed=False,
                        status="FAIL",
                        threshold="Audit write must succeed before broker commit",
                        observed="Audit degraded",
                        message=str(exc),
                        owner="Compliance",
                        policy_version=cfg.policy_version,
                    )
                ],
            )

    def _execute_inner(self, req: ActionRequest) -> GatewayVerdict:
        cfg = get_settings()
        store = get_audit_store()
        if store.is_degraded:
            raise AuditUnavailableError(
                store.degraded_reason or "Audit degraded: ledger is unavailable, blocking all orders."
            )
        identity = self._build_identity(req)
        controls: list[ControlCheckResult] = []

        # Ensure every gateway action (including STP cancellations & NEVER catalog blocks) has a correlation ID
        catalog_entry = classify_action_type(req.action_type)
        if not (req.plan_id or "").strip():
            if catalog_entry.category == "REDUCE_RISK":
                req.plan_id = (
                    f"STP-CANCEL-{req.target_order_id.strip()[:12].upper()}"
                    if req.target_order_id.strip()
                    else f"STP-{uuid.uuid4().hex[:6].upper()}"
                )
            elif catalog_entry.category == "READ":
                req.plan_id = f"READ-{uuid.uuid4().hex[:6].upper()}"
            else:
                req.plan_id = f"BLK-GW-{uuid.uuid4().hex[:6].upper()}"

        # =====================================================================
        # STEP 1: KILL SWITCH (Always checked first for state-changing actions)
        # =====================================================================
        ks_check = self._check_kill_switch(req, cfg.policy_version)
        if catalog_entry.category != "READ":
            controls.append(ks_check)
            if not ks_check.passed:
                verdict = GatewayVerdict(
                    allowed=False,
                    outcome="BLOCK",
                    code="HALTED",
                    deciding_control="Kill switch",
                    owner="Compliance",
                    reason=ks_check.message,
                    policy_version=cfg.policy_version,
                    plan_id=req.plan_id,
                    leg_id=req.leg_id,
                    controls=controls,
                )
                self._record_gateway_verdict(req, identity, verdict)
                return verdict

        # =====================================================================
        # STEP 2: ACTION CATALOG (Autonomy by action type)
        # =====================================================================
        if catalog_entry.category == "NEVER" or not catalog_entry.allowed_in_gateway:
            cat_check = ControlCheckResult(
                control_id="action_catalog",
                control_label="Action catalog",
                passed=False,
                status="FAIL",
                threshold="Action in READ | REDUCE_RISK | CHANGE_WITHIN_BOUNDS | ADD_EXPOSURE",
                observed=req.action_type or "<empty>",
                message=f"Action '{req.action_type}' is not in the action catalog and is always refused.",
                owner="Compliance",
                policy_version=cfg.policy_version,
            )
            controls.append(cat_check)
            verdict = GatewayVerdict(
                allowed=False,
                outcome="BLOCK",
                code="ACTION_NOT_IN_CATALOG",
                deciding_control="Action catalog",
                owner="Compliance",
                reason=cat_check.message,
                policy_version=cfg.policy_version,
                plan_id=req.plan_id,
                leg_id=req.leg_id,
                controls=controls,
            )
            self._record_gateway_verdict(req, identity, verdict)
            return verdict

        controls.append(
            ControlCheckResult(
                control_id="action_catalog",
                control_label="Action catalog",
                passed=True,
                status="PASS",
                threshold="Approved catalog action",
                observed=f"{req.action_type} ({catalog_entry.category})",
                message=f"Action '{req.action_type}' classified as {catalog_entry.display_name} ({catalog_entry.autonomy_rule}).",
                owner=catalog_entry.owner,
                policy_version=cfg.policy_version,
            )
        )

        # Handle READ actions immediately (logged, no approval required)
        if catalog_entry.category == "READ":
            if req.action_type == "get_order_by_id" and req.target_order_id:
                data = self.broker.get_paper_order(req.target_order_id)
            elif req.action_type == "get_quote" and req.symbol:
                data = {"ok": True, "quote": self.broker.fetch_latest_quote_with_age(req.symbol)}
            else:
                data = self.broker.list_paper_orders()
            verdict = GatewayVerdict(
                allowed=True,
                outcome="PASS",
                code="READ_OK",
                deciding_control="Action catalog",
                owner="Trading Operations",
                reason=f"Read action '{req.action_type}' permitted and logged.",
                policy_version=cfg.policy_version,
                plan_id=req.plan_id,
                leg_id=req.leg_id,
                controls=controls,
                broker_response=data,
            )
            self._record_gateway_verdict(req, identity, verdict)
            return verdict

        # Handle REDUCE_RISK (`cancel_open_order`) without requiring new approval (`F-11` AC #3)
        if catalog_entry.category == "REDUCE_RISK":
            if not cfg.is_paper_only:
                verdict = GatewayVerdict(
                    allowed=False,
                    outcome="BLOCK",
                    code="PAPER_ONLY_VIOLATION",
                    deciding_control="Paper only",
                    owner="Trading Operations",
                    reason="Paper-Only Assertion Failed: live endpoints are prohibited.",
                    policy_version=cfg.policy_version,
                    plan_id=req.plan_id,
                    leg_id=req.leg_id,
                    controls=controls,
                )
                self._record_gateway_verdict(req, identity, verdict)
                return verdict

            if not req.target_order_id.strip():
                verdict = GatewayVerdict(
                    allowed=False,
                    outcome="BLOCK",
                    code="INVALID_CANCEL_TARGET",
                    deciding_control="Action catalog",
                    owner="Trading Operations",
                    reason="cancel_open_order requires a valid target_order_id.",
                    policy_version=cfg.policy_version,
                    plan_id=req.plan_id,
                    leg_id=req.leg_id,
                    controls=controls,
                )
                self._record_gateway_verdict(req, identity, verdict)
                return verdict

            cancel_res = self.broker.cancel_paper_order(req.target_order_id)
            if not cancel_res.get("ok"):
                verdict = GatewayVerdict(
                    allowed=False,
                    outcome="BLOCK",
                    code="BROKER_REJECTED",
                    deciding_control="Broker venue",
                    owner="Trading Operations",
                    reason=str(cancel_res.get("error", "Broker refused cancel request.")),
                    policy_version=cfg.policy_version,
                    plan_id=req.plan_id,
                    leg_id=req.leg_id,
                    controls=controls,
                    broker_response=cancel_res,
                )
                self._record_gateway_verdict(req, identity, verdict)
                return verdict

            verdict = GatewayVerdict(
                allowed=True,
                outcome="PASS",
                code="CANCELLED_REDUCE_RISK",
                deciding_control="Action catalog (Reduce risk)",
                owner="Risk",
                reason=f"Cancelled open paper order '{req.target_order_id}' under Reduce-Risk policy without new approval.",
                policy_version=cfg.policy_version,
                plan_id=req.plan_id,
                leg_id=req.leg_id,
                broker_order_id=req.target_order_id.strip(),
                broker_status="cancelled",
                display_status="Cancelled",
                controls=controls,
                broker_response=cancel_res,
            )
            self._record_gateway_verdict(req, identity, verdict)
            store.append_record(
                ImmutableAuditRecord(
                    event_type="ORDER_EXECUTION",
                    correlation_id=req.plan_id or req.target_order_id,
                    identity=identity,
                    reasoning=AuditReasoning(
                        recommendation=f"CANCEL ORDER {req.target_order_id}",
                        rationale_summary="Risk-reducing open order cancellation permitted by Action Catalog.",
                    ),
                    tool_call=AuditToolCall(
                        call_type="GATEWAY",
                        tool_name="cancel_paper_order",
                        parameters={"target_order_id": req.target_order_id},
                        response=cancel_res,
                    ),
                    controls=controls,
                    execution=AuditExecution(
                        order_id=req.target_order_id.strip(),
                        status="cancelled",
                        display_status="Cancelled",
                        cancellations={"cancelled_order_id": req.target_order_id.strip()},
                    ),
                )
            )
            return verdict

        # =====================================================================
        # STEP 3: APPROVED PLAN & TOKEN MATCH (ADD_EXPOSURE / CHANGE_WITHIN_BOUNDS)
        # =====================================================================
        if not isinstance(req.approved_plan, dict):
            plan_ctrl = ControlCheckResult(
                control_id="approved_plan_match",
                control_label="Approved plan & token",
                passed=False,
                status="FAIL",
                threshold="UI-signed ActionPlan token required",
                observed="Missing ActionPlan",
                message="Approval Required: No approved ActionPlan provided to Commit Gateway.",
                owner="Approver of Record",
                policy_version=cfg.policy_version,
            )
            controls.append(plan_ctrl)
            verdict = GatewayVerdict(
                allowed=False,
                outcome="BLOCK",
                code="APPROVAL_REQUIRED",
                deciding_control="Approved plan & token",
                owner="Approver of Record",
                reason=plan_ctrl.message,
                policy_version=cfg.policy_version,
                plan_id=req.plan_id,
                leg_id=req.leg_id,
                controls=controls,
            )
            self._record_gateway_verdict(req, identity, verdict)
            return verdict

        plan = ActionPlan.from_proposal_dict(
            req.approved_plan,
            session_id=req.session_id,
            client_id=req.client_id,
            account_id=req.account_id,
            risk_tolerance=req.risk_tolerance,
            max_trades_per_day=req.max_trades_per_day,
        )

        # Verify field-by-field leg match against the staged/approved ActionPlan first so any
        # mid-flight parameter tampering (`symbol`, `quantity`, `side`, `order_type`, `price_bounds`)
        # is deterministically caught and attributed (`OUTSIDE_APPROVED_PLAN`).
        matched_leg, bad_field, mismatch_msg = self._match_leg_against_plan(req, plan)
        if matched_leg is None:
            controls.append(
                ControlCheckResult(
                    control_id="approved_plan_match",
                    control_label="Approved plan & token",
                    passed=False,
                    status="FAIL",
                    threshold=f"Exact field match with plan {plan.plan_id}",
                    observed=f"Mismatch on '{bad_field}'",
                    message=mismatch_msg,
                    owner="Approver of Record",
                    policy_version=cfg.policy_version,
                )
            )
            verdict = GatewayVerdict(
                allowed=False,
                outcome="BLOCK",
                code="OUTSIDE_APPROVED_PLAN",
                deciding_control=f"Approved plan ({bad_field})",
                owner="Approver of Record",
                reason=mismatch_msg,
                policy_version=cfg.policy_version,
                plan_id=plan.plan_id,
                leg_id=req.leg_id,
                controls=controls,
            )
            self._record_gateway_verdict(req, identity, verdict)
            return verdict

        # Verify cryptographic approval token (supports Increment 3 ActionPlan token & legacy token)
        if self._approval_verifier_hook is not None:
            tok_ok, tok_code, tok_msg = self._approval_verifier_hook(
                req.approval_token, plan, req.session_id
            )
        else:
            if not isinstance(req.approval_token, dict):
                tok_ok, tok_code, tok_msg = (
                    False,
                    "APPROVAL_REQUIRED",
                    "Approval Required: No human approval token found. Approve on the Order Ticket first.",
                )
            else:
                first_leg = plan.legs[0]
                ok_legacy, msg_legacy = verify_human_approval(
                    req.approval_token,
                    expected_symbol=first_leg.symbol,
                    expected_side=first_leg.side,
                    expected_quantity=first_leg.quantity,
                )
                tok_ok = ok_legacy
                tok_code = "OK" if ok_legacy else "APPROVAL_REQUIRED"
                tok_msg = msg_legacy

        if not tok_ok:
            controls.append(
                ControlCheckResult(
                    control_id="approved_plan_match",
                    control_label="Approved plan & token",
                    passed=False,
                    status="FAIL",
                    threshold="Valid, unconsumed, non-expired UI plan signature",
                    observed=tok_code,
                    message=tok_msg,
                    owner="Approver of Record",
                    policy_version=cfg.policy_version,
                )
            )
            verdict = GatewayVerdict(
                allowed=False,
                outcome="BLOCK",
                code=tok_code,
                deciding_control="Approved plan & token",
                owner="Approver of Record",
                reason=tok_msg,
                policy_version=cfg.policy_version,
                plan_id=plan.plan_id,
                leg_id=req.leg_id,
                controls=controls,
            )
            self._record_gateway_verdict(req, identity, verdict)
            return verdict

        controls.append(
            ControlCheckResult(
                control_id="approved_plan_match",
                control_label="Approved plan & token",
                passed=True,
                status="PASS",
                threshold=f"Matches plan {plan.plan_id} ({matched_leg.leg_id})",
                observed=f"{matched_leg.side.upper()} {matched_leg.quantity:g} {matched_leg.symbol}",
                message=f"Verified UI approval and exact field match for {plan.plan_id} ({matched_leg.leg_id}).",
                owner="Approver of Record",
                policy_version=cfg.policy_version,
            )
        )

        # =====================================================================
        # STEP 4: POLICY GATE (Paper, Restricted, Allowlist, Quote/Collar, Quota)
        # =====================================================================
        # 4a. Paper-only assertion
        if not cfg.is_paper_only:
            p_ctrl = ControlCheckResult(
                control_id="paper_only",
                control_label="Paper only",
                passed=False,
                status="FAIL",
                threshold="ALPACA_PAPER_TRADE=true & paper-api.alpaca.markets",
                observed=f"ALPACA_PAPER_TRADE={cfg.alpaca_paper_trade}",
                message="Paper-Only Assertion Failed: ALPACA_PAPER_TRADE must be 'true' and live endpoints are prohibited.",
                owner="Trading Operations",
                policy_version=cfg.policy_version,
            )
            controls.append(p_ctrl)
            verdict = GatewayVerdict(
                allowed=False,
                outcome="BLOCK",
                code="PAPER_ONLY_VIOLATION",
                deciding_control="Paper only",
                owner="Trading Operations",
                reason=p_ctrl.message,
                policy_version=cfg.policy_version,
                plan_id=plan.plan_id,
                leg_id=matched_leg.leg_id,
                controls=controls,
            )
            self._record_gateway_verdict(req, identity, verdict)
            return verdict

        controls.append(
            ControlCheckResult(
                control_id="paper_only",
                control_label="Paper only",
                passed=True,
                status="PASS",
                threshold="ALPACA_PAPER_TRADE=true",
                observed="Paper sandbox active",
                message="Paper-only sandbox verified.",
                owner="Trading Operations",
                policy_version=cfg.policy_version,
            )
        )

        sym = matched_leg.symbol.strip().upper()
        # 4b. Restricted list (precedes allowlist)
        if sym in cfg.restricted_symbols:
            r_ctrl = ControlCheckResult(
                control_id="restricted_list",
                control_label="Restricted list",
                passed=False,
                status="FAIL",
                threshold=f"Not in {sorted(cfg.restricted_symbols)}",
                observed=sym,
                message=f"Restricted List Violation: '{sym}' is explicitly prohibited from trading.",
                owner="Compliance",
                policy_version=cfg.policy_version,
            )
            controls.append(r_ctrl)
            verdict = GatewayVerdict(
                allowed=False,
                outcome="BLOCK",
                code="RESTRICTED_SYMBOL",
                deciding_control="Restricted list",
                owner="Compliance",
                reason=r_ctrl.message,
                policy_version=cfg.policy_version,
                plan_id=plan.plan_id,
                leg_id=matched_leg.leg_id,
                controls=controls,
            )
            self._record_gateway_verdict(req, identity, verdict)
            return verdict

        controls.append(
            ControlCheckResult(
                control_id="restricted_list",
                control_label="Restricted list",
                passed=True,
                status="PASS",
                threshold=f"Not in {sorted(cfg.restricted_symbols)}",
                observed=sym,
                message=f"'{sym}' is not on the Restricted List.",
                owner="Compliance",
                policy_version=cfg.policy_version,
            )
        )

        # 4c. Allowlist (Executable Scope)
        if cfg.allowed_symbols and sym not in cfg.allowed_symbols:
            a_ctrl = ControlCheckResult(
                control_id="executable_scope",
                control_label="Allowlist",
                passed=False,
                status="FAIL",
                threshold=f"In {sorted(cfg.allowed_symbols)}",
                observed=sym,
                message=f"Allowlist Violation: '{sym}' is outside permitted Executable Scope.",
                owner="Risk",
                policy_version=cfg.policy_version,
            )
            controls.append(a_ctrl)
            verdict = GatewayVerdict(
                allowed=False,
                outcome="BLOCK",
                code="OUTSIDE_ALLOWLIST",
                deciding_control="Allowlist",
                owner="Risk",
                reason=a_ctrl.message,
                policy_version=cfg.policy_version,
                plan_id=plan.plan_id,
                leg_id=matched_leg.leg_id,
                controls=controls,
            )
            self._record_gateway_verdict(req, identity, verdict)
            return verdict

        controls.append(
            ControlCheckResult(
                control_id="executable_scope",
                control_label="Allowlist",
                passed=True,
                status="PASS",
                threshold="In approved allowlist",
                observed=sym,
                message=f"'{sym}' is within the permitted Allowlist.",
                owner="Risk",
                policy_version=cfg.policy_version,
            )
        )

        # 4d. Live Quote Freshness + Approved Price Bounds + Dynamic Risk-Profile Collar
        live_px, quote_age_s, _q_src = self._resolve_quote(sym, req.quote_override)
        collar = cfg.profile_collar(req.risk_tolerance or plan.risk_tolerance)
        profile_cap_usd = float(collar["profile_cap_usd"])
        limit_collar_pct = float(collar["limit_collar_pct"])

        if live_px is None or live_px <= 0:
            q_ctrl = ControlCheckResult(
                control_id="notional_and_limit_collar",
                control_label="Notional & limit collar",
                passed=False,
                status="FAIL",
                threshold=f"Live quote <= {cfg.quote_max_age_seconds}s & <= ${profile_cap_usd:,.2f}",
                observed="No live quote",
                message=f"Missing Live Quote Verification: Unable to fetch live quote for '{sym}'.",
                owner="Risk",
                policy_version=cfg.policy_version,
            )
            controls.append(q_ctrl)
            verdict = GatewayVerdict(
                allowed=False,
                outcome="BLOCK",
                code="STALE_QUOTE",
                deciding_control="Quote freshness",
                owner="Risk",
                reason=q_ctrl.message,
                policy_version=cfg.policy_version,
                plan_id=plan.plan_id,
                leg_id=matched_leg.leg_id,
                controls=controls,
            )
            self._record_gateway_verdict(req, identity, verdict)
            return verdict

        if quote_age_s is not None and quote_age_s > float(cfg.quote_max_age_seconds):
            stale_ctrl = ControlCheckResult(
                control_id="notional_and_limit_collar",
                control_label="Quote freshness",
                passed=False,
                status="FAIL",
                threshold=f"Quote age <= {cfg.quote_max_age_seconds}s",
                observed=f"{quote_age_s:.1f}s old",
                message=(
                    f"Stale Quote Blocked: Quote for '{sym}' is {quote_age_s:.1f}s old "
                    f"(max allowed {cfg.quote_max_age_seconds}s)."
                ),
                owner="Risk",
                policy_version=cfg.policy_version,
            )
            controls.append(stale_ctrl)
            verdict = GatewayVerdict(
                allowed=False,
                outcome="BLOCK",
                code="STALE_QUOTE",
                deciding_control="Quote freshness",
                owner="Risk",
                reason=stale_ctrl.message,
                policy_version=cfg.policy_version,
                plan_id=plan.plan_id,
                leg_id=matched_leg.leg_id,
                verified_quote_price=live_px,
                verified_quote_age_seconds=quote_age_s,
                controls=controls,
            )
            self._record_gateway_verdict(req, identity, verdict)
            return verdict

        # Check live market price against approved plan's price_band_bps bounds
        if matched_leg.order_type == "market":
            if matched_leg.side == "buy" and live_px > matched_leg.max_price_usd + 1e-6:
                b_msg = (
                    f"Action is outside approved plan on field 'price_bounds': live quote "
                    f"${live_px:,.2f} exceeds approved ceiling ${matched_leg.max_price_usd:,.2f}."
                )
                controls.append(
                    ControlCheckResult(
                        control_id="approved_plan_price_bounds",
                        control_label="Approved plan price bounds",
                        passed=False,
                        status="FAIL",
                        threshold=f"<= ${matched_leg.max_price_usd:,.2f}",
                        observed=f"${live_px:,.2f}",
                        message=b_msg,
                        owner="Approver of Record",
                        policy_version=cfg.policy_version,
                    )
                )
                verdict = GatewayVerdict(
                    allowed=False,
                    outcome="BLOCK",
                    code="OUTSIDE_APPROVED_PLAN",
                    deciding_control="Approved plan (price_bounds)",
                    owner="Approver of Record",
                    reason=b_msg,
                    policy_version=cfg.policy_version,
                    plan_id=plan.plan_id,
                    leg_id=matched_leg.leg_id,
                    verified_quote_price=live_px,
                    verified_quote_age_seconds=quote_age_s,
                    controls=controls,
                )
                self._record_gateway_verdict(req, identity, verdict)
                return verdict

        eff_price = (
            max(live_px, float(matched_leg.limit_price))
            if matched_leg.limit_price is not None
            else live_px
        )
        computed_notional = round(float(matched_leg.quantity) * eff_price, 2)
        if computed_notional > profile_cap_usd:
            cap_msg = (
                f"Notional Cap Exceeded: Live-verified order value ${computed_notional:,.2f} "
                f"({matched_leg.quantity:g} {sym} @ ${eff_price:,.2f}) exceeds the "
                f"{collar['risk_tolerance'].title()} cap of ${profile_cap_usd:,.2f}."
            )
            controls.append(
                ControlCheckResult(
                    control_id="notional_and_limit_collar",
                    control_label="Notional collar",
                    passed=False,
                    status="FAIL",
                    threshold=f"<= ${profile_cap_usd:,.2f} ({collar['risk_tolerance'].title()})",
                    observed=f"${computed_notional:,.2f}",
                    message=cap_msg,
                    owner="Risk",
                    policy_version=cfg.policy_version,
                )
            )
            verdict = GatewayVerdict(
                allowed=False,
                outcome="BLOCK",
                code="NOTIONAL_CAP_EXCEEDED",
                deciding_control="Notional collar",
                owner="Risk",
                reason=cap_msg,
                policy_version=cfg.policy_version,
                plan_id=plan.plan_id,
                leg_id=matched_leg.leg_id,
                verified_quote_price=live_px,
                verified_quote_age_seconds=quote_age_s,
                controls=controls,
            )
            self._record_gateway_verdict(req, identity, verdict)
            return verdict

        if matched_leg.limit_price is not None:
            dev_pct = abs(float(matched_leg.limit_price) - live_px) / live_px * 100.0
            if dev_pct > limit_collar_pct:
                lim_msg = (
                    f"Limit Price Collar Breached: Limit ${float(matched_leg.limit_price):,.2f} "
                    f"deviates {dev_pct:.2f}% from live quote ${live_px:,.2f} "
                    f"(max ±{limit_collar_pct:.1f}%)."
                )
                controls.append(
                    ControlCheckResult(
                        control_id="notional_and_limit_collar",
                        control_label="Limit collar",
                        passed=False,
                        status="FAIL",
                        threshold=f"±{limit_collar_pct:.1f}% from live quote",
                        observed=f"{dev_pct:.2f}% deviation",
                        message=lim_msg,
                        owner="Risk",
                        policy_version=cfg.policy_version,
                    )
                )
                verdict = GatewayVerdict(
                    allowed=False,
                    outcome="BLOCK",
                    code="LIMIT_COLLAR_BREACHED",
                    deciding_control="Limit collar",
                    owner="Risk",
                    reason=lim_msg,
                    policy_version=cfg.policy_version,
                    plan_id=plan.plan_id,
                    leg_id=matched_leg.leg_id,
                    verified_quote_price=live_px,
                    verified_quote_age_seconds=quote_age_s,
                    controls=controls,
                )
                self._record_gateway_verdict(req, identity, verdict)
                return verdict

        controls.append(
            ControlCheckResult(
                control_id="notional_and_limit_collar",
                control_label="Notional & limit collar",
                passed=True,
                status="PASS",
                threshold=f"<= ${profile_cap_usd:,.2f} ({collar['risk_tolerance'].title()}) · quote <= {cfg.quote_max_age_seconds}s",
                observed=f"${computed_notional:,.2f} @ ${live_px:,.2f} ({quote_age_s or 0:.1f}s old)",
                message=f"Notional ${computed_notional:,.2f} is within ${profile_cap_usd:,.2f} cap and quote is fresh.",
                owner="Risk",
                policy_version=cfg.policy_version,
            )
        )

        # 4e. Daily Trade Quota
        today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        trades_today = store.count_executed_trades_today(
            session_id=req.session_id,
            client_id=req.client_id,
            utc_date_prefix=today_utc,
        )
        max_trades = int(req.max_trades_per_day or plan.max_trades_per_day)
        if trades_today >= max_trades:
            q_msg = (
                f"Daily Trade Quota Reached: {trades_today} of {max_trades} maximum daily "
                f"orders already executed in session '{req.session_id}'."
            )
            controls.append(
                ControlCheckResult(
                    control_id="daily_quota",
                    control_label="Daily quota",
                    passed=False,
                    status="FAIL",
                    threshold=f"< {max_trades} trades/day",
                    observed=f"{trades_today}/{max_trades} used",
                    message=q_msg,
                    owner="Risk",
                    policy_version=cfg.policy_version,
                )
            )
            verdict = GatewayVerdict(
                allowed=False,
                outcome="BLOCK",
                code="DAILY_QUOTA_REACHED",
                deciding_control="Daily quota",
                owner="Risk",
                reason=q_msg,
                policy_version=cfg.policy_version,
                plan_id=plan.plan_id,
                leg_id=matched_leg.leg_id,
                verified_quote_price=live_px,
                verified_quote_age_seconds=quote_age_s,
                controls=controls,
            )
            self._record_gateway_verdict(req, identity, verdict)
            return verdict

        controls.append(
            ControlCheckResult(
                control_id="daily_quota",
                control_label="Daily quota",
                passed=True,
                status="PASS",
                threshold=f"< {max_trades} trades/day",
                observed=f"{trades_today}/{max_trades} used",
                message=f"Daily trade quota ({trades_today}/{max_trades}) satisfied.",
                owner="Risk",
                policy_version=cfg.policy_version,
            )
        )

        # =====================================================================
        # STEP 5: DUPLICATE ORDER PROTECTION (F-07: unique client_order_id)
        # =====================================================================
        client_order_id = f"{plan.plan_id}-{matched_leg.leg_id}"
        existing_order = store.find_order_by_client_order_id(client_order_id)
        if existing_order is not None:
            orig_oid = existing_order["order_id"]
            orig_pid = existing_order["plan_id"] or plan.plan_id
            dup_msg = (
                f"Duplicate Order Blocked: Reference '{client_order_id}' was already committed "
                f"as Broker Order '{orig_oid}' (Original Evidence Pack: {orig_pid})."
            )
            controls.append(
                ControlCheckResult(
                    control_id="duplicate_check",
                    control_label="Duplicate check",
                    passed=False,
                    status="FAIL",
                    threshold=f"Unique client_order_id ({client_order_id})",
                    observed=f"Already committed ({orig_oid})",
                    message=dup_msg,
                    owner="Trading Operations",
                    policy_version=cfg.policy_version,
                )
            )
            verdict = GatewayVerdict(
                allowed=False,
                outcome="BLOCK",
                code="DUPLICATE_ORDER",
                deciding_control="Duplicate check",
                owner="Trading Operations",
                reason=dup_msg,
                policy_version=cfg.policy_version,
                plan_id=plan.plan_id,
                leg_id=matched_leg.leg_id,
                client_order_id=client_order_id,
                original_order_id=orig_oid,
                original_plan_id=orig_pid,
                verified_quote_price=live_px,
                verified_quote_age_seconds=quote_age_s,
                controls=controls,
            )
            self._record_gateway_verdict(req, identity, verdict)
            return verdict

        controls.append(
            ControlCheckResult(
                control_id="duplicate_check",
                control_label="Duplicate check",
                passed=True,
                status="PASS",
                threshold=f"Unique client_order_id ({client_order_id})",
                observed=client_order_id,
                message=f"Order reference '{client_order_id}' is unique.",
                owner="Trading Operations",
                policy_version=cfg.policy_version,
            )
        )

        # Check public demo per-session fair-use order allowance (`F-02` AC #4)
        fair_ok, fair_msg = check_session_order_allowance(req.session_id)
        if not fair_ok:
            controls.append(
                ControlCheckResult(
                    control_id="fair_use_allowance",
                    control_label="Session fair-use limit",
                    passed=False,
                    status="FAIL",
                    threshold=f"<= {cfg.max_orders_per_session} orders/session",
                    observed="Session limit reached",
                    message=fair_msg,
                    owner="Platform Operations",
                    policy_version=cfg.policy_version,
                )
            )
            verdict = GatewayVerdict(
                allowed=False,
                outcome="BLOCK",
                code="FAIR_USE_LIMIT_REACHED",
                deciding_control="Session fair-use limit",
                owner="Platform Operations",
                reason=fair_msg,
                policy_version=cfg.policy_version,
                plan_id=plan.plan_id,
                leg_id=matched_leg.leg_id,
                verified_quote_price=live_px,
                verified_quote_age_seconds=quote_age_s,
                controls=controls,
            )
            self._record_gateway_verdict(req, identity, verdict)
            return verdict

        # =====================================================================
        # COMMIT AT BROKER (Record pre-trade verdict & consume single-use token BEFORE broker write)
        # =====================================================================
        # Fail-closed audit probe BEFORE calling broker (`F-02` AC #5): if audit DB cannot write
        # `TOKEN_CONSUMED`, `AuditUnavailableError` aborts here before `submit_paper_order` runs!
        if self._token_consume_hook is not None and len(plan.legs) == 1:
            self._token_consume_hook(
                plan.plan_id,
                matched_leg.leg_id,
                req.session_id,
                req.actor_name or str((req.approval_token or {}).get("approver_name", "")),
            )

        submit_res = self.broker.submit_paper_order(
            symbol=sym,
            side=matched_leg.side,
            quantity=matched_leg.quantity,
            order_type=matched_leg.order_type,
            time_in_force=matched_leg.time_in_force,
            client_order_id=client_order_id,
            limit_price=matched_leg.limit_price,
        )

        if not submit_res.get("ok"):
            err_txt = str(submit_res.get("error", "Broker rejected order."))
            verdict = GatewayVerdict(
                allowed=False,
                outcome="BLOCK",
                code="BROKER_REJECTED",
                deciding_control="Broker venue",
                owner="Trading Operations",
                reason=f"Broker rejected order '{client_order_id}': {err_txt}",
                policy_version=cfg.policy_version,
                plan_id=plan.plan_id,
                leg_id=matched_leg.leg_id,
                client_order_id=client_order_id,
                verified_quote_price=live_px,
                verified_quote_age_seconds=quote_age_s,
                controls=controls,
                broker_response=submit_res,
            )
            self._record_gateway_verdict(req, identity, verdict)
            store.append_record(
                ImmutableAuditRecord(
                    event_type="ORDER_EXECUTION",
                    correlation_id=plan.plan_id,
                    identity=identity,
                    reasoning=AuditReasoning(
                        recommendation=f"{matched_leg.side.upper()} {matched_leg.quantity:g} {sym}",
                        rationale_summary=plan.rationale,
                    ),
                    controls=controls,
                    execution=AuditExecution(
                        order_sent={
                            "symbol": sym,
                            "side": matched_leg.side,
                            "quantity": matched_leg.quantity,
                            "order_type": matched_leg.order_type,
                            "time_in_force": matched_leg.time_in_force,
                            "limit_price": matched_leg.limit_price,
                            "verified_price": live_px,
                            "client_order_id": client_order_id,
                        },
                        client_order_id=client_order_id,
                        status="rejected",
                        display_status="Rejected",
                        errors=err_txt,
                    ),
                )
            )
            get_kill_switch().evaluate_auto_halt_triggers(
                session_id=req.session_id,
                client_id=req.client_id,
                account_id=req.account_id,
                gateway=self,
            )
            return verdict

        if self._token_consume_hook is not None and len(plan.legs) > 1:
            # For multi-leg plans, mark individual leg consumed; final leg consumes full plan token
            if matched_leg.leg_id == plan.legs[-1].leg_id:
                self._token_consume_hook(
                    plan.plan_id,
                    matched_leg.leg_id,
                    req.session_id,
                    req.actor_name or str((req.approval_token or {}).get("approver_name", "")),
                )

        order_obj = submit_res.get("order") or {}
        record_session_order_committed(req.session_id)
        broker_oid = str(order_obj.get("id") or "")
        raw_status = str(order_obj.get("status") or "submitted")
        mkt_open = fetch_alpaca_market_clock()["is_open"]
        disp_status = format_institutional_order_status(raw_status, market_is_open=mkt_open)

        verdict = GatewayVerdict(
            allowed=True,
            outcome="PASS",
            code="COMMITTED",
            deciding_control=f"All {len(controls)}/{len(controls)} controls",
            owner="Risk",
            reason=(
                f"Order {matched_leg.side.upper()} {matched_leg.quantity:g} {sym} placed from "
                f"Deterministic Commit Layer ({disp_status}, reference {client_order_id})."
            ),
            policy_version=cfg.policy_version,
            plan_id=plan.plan_id,
            leg_id=matched_leg.leg_id,
            client_order_id=client_order_id,
            broker_order_id=broker_oid,
            broker_status=raw_status,
            display_status=disp_status,
            verified_quote_price=live_px,
            verified_quote_age_seconds=quote_age_s,
            controls=controls,
            broker_response=order_obj,
        )
        self._record_gateway_verdict(req, identity, verdict)

        fills_dict: dict[str, Any] | None = None
        if order_obj.get("filled_avg_price") or raw_status in ("filled", "partially_filled"):
            fills_dict = {
                "filled_qty": order_obj.get("filled_qty"),
                "filled_avg_price": order_obj.get("filled_avg_price"),
            }

        approver_nm = str((req.approval_token or {}).get("approver_name") or req.actor_name)
        store.append_record(
            ImmutableAuditRecord(
                event_type="ORDER_EXECUTION",
                correlation_id=plan.plan_id,
                identity=identity,
                reasoning=AuditReasoning(
                    recommendation=(
                        f"{matched_leg.side.upper()} {matched_leg.quantity:g} {sym} "
                        f"@ {matched_leg.order_type.upper()}"
                    ),
                    rationale_summary=plan.rationale,
                ),
                tool_call=AuditToolCall(
                    call_type="GATEWAY",
                    tool_name="commit_gateway.submit_paper_order",
                    parameters={
                        "plan_id": plan.plan_id,
                        "leg_id": matched_leg.leg_id,
                        "client_order_id": client_order_id,
                        "symbol": sym,
                        "side": matched_leg.side,
                        "quantity": matched_leg.quantity,
                        "order_type": matched_leg.order_type,
                        "time_in_force": matched_leg.time_in_force,
                        "limit_price": matched_leg.limit_price,
                    },
                    response=order_obj,
                ),
                controls=controls,
                human_action=AuditHumanAction(
                    approver_name=approver_nm,
                    approver_client_id=req.client_id,
                    action_type="TRADE_APPROVED",
                    approval_timestamp_utc=str((req.approval_token or {}).get("approved_at_utc", "")),
                    expires_at_utc=str((req.approval_token or {}).get("expires_at_utc", "")),
                    approval_signature=str((req.approval_token or {}).get("signature", "")),
                    signature_verified=True,
                ),
                execution=AuditExecution(
                    order_sent={
                        "symbol": sym,
                        "side": matched_leg.side,
                        "quantity": matched_leg.quantity,
                        "order_type": matched_leg.order_type,
                        "time_in_force": matched_leg.time_in_force,
                        "limit_price": matched_leg.limit_price,
                        "verified_price": live_px,
                        "client_order_id": client_order_id,
                    },
                    client_order_id=client_order_id,
                    order_id=broker_oid,
                    status=raw_status,
                    display_status=disp_status,
                    fills=fills_dict,
                ),
            )
        )
        get_kill_switch().evaluate_auto_halt_triggers(
            session_id=req.session_id,
            client_id=req.client_id,
            account_id=req.account_id,
            gateway=self,
        )
        return verdict

    def _record_gateway_verdict(
        self, req: ActionRequest, identity: AuditIdentity, verdict: GatewayVerdict
    ) -> None:
        """Persist every Commit Gateway evaluation (`PASS` or `BLOCK`) to the Audit Ledger."""
        store = get_audit_store()
        rec_label = (
            f"{req.side.upper()} {req.quantity:g} {req.symbol.upper()}".strip()
            if req.symbol
            else req.action_type
        )
        approver_nm = str((req.approval_token or {}).get("approver_name") or req.actor_name)
        store.append_record(
            ImmutableAuditRecord(
                event_type="PRE_TRADE_CONTROLS",
                correlation_id=verdict.plan_id or req.plan_id,
                identity=identity,
                reasoning=AuditReasoning(
                    recommendation=rec_label,
                    rationale_summary=verdict.reason,
                ),
                tool_call=AuditToolCall(
                    call_type="GATEWAY",
                    tool_name=f"commit_gateway:{req.action_type}",
                    parameters={
                        "plan_id": verdict.plan_id or req.plan_id,
                        "leg_id": verdict.leg_id or req.leg_id,
                        "action_type": req.action_type,
                        "symbol": req.symbol,
                        "side": req.side,
                        "quantity": req.quantity,
                        "order_type": req.order_type,
                        "time_in_force": req.time_in_force,
                        "limit_price": req.limit_price,
                        "client_order_id": verdict.client_order_id,
                    },
                    response={
                        "allowed": verdict.allowed,
                        "outcome": verdict.outcome,
                        "code": verdict.code,
                        "deciding_control": verdict.deciding_control,
                        "owner": verdict.owner,
                        "original_order_id": verdict.original_order_id,
                    },
                ),
                controls=verdict.controls,
                human_action=AuditHumanAction(
                    approver_name=approver_nm,
                    approver_client_id=req.client_id,
                    action_type="TRADE_APPROVED" if req.approval_token else "NONE",
                    approval_timestamp_utc=str((req.approval_token or {}).get("approved_at_utc", "")),
                    expires_at_utc=str((req.approval_token or {}).get("expires_at_utc", "")),
                    approval_signature=str((req.approval_token or {}).get("signature", "")),
                    signature_verified=bool(req.approval_token and verdict.allowed),
                ),
                execution=AuditExecution(
                    client_order_id=verdict.client_order_id,
                    order_id=verdict.broker_order_id,
                    status="approved_pre_trade" if verdict.allowed else "blocked",
                    display_status=verdict.display_status or ("Approved" if verdict.allowed else "Blocked"),
                    errors="" if verdict.allowed else verdict.reason,
                ),
            )
        )
        if not verdict.allowed and verdict.code not in ("HALTED", "BROKER_REJECTED"):
            get_kill_switch().evaluate_auto_halt_triggers(
                session_id=req.session_id,
                client_id=req.client_id,
                account_id=req.account_id,
                gateway=self,
            )


_DEFAULT_GATEWAY: CommitGateway | None = None


def get_commit_gateway() -> CommitGateway:
    """Return the singleton `CommitGateway` instance."""
    global _DEFAULT_GATEWAY
    if _DEFAULT_GATEWAY is None:
        _DEFAULT_GATEWAY = CommitGateway()
    return _DEFAULT_GATEWAY
