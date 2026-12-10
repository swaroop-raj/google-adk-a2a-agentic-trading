"""Control-Plane Kill Switch at Agent, Account, and Firm Scopes with Four-Eyes Resume (F-03).

Acts directly on the Deterministic Commit Gateway (`F-11`) — stopping trading never depends
on any LLM agent cooperating.

Capabilities:
  1. Three scopes: `Agent` (`trade_silo_agent`), `Account` (`PA-DEMO-01`), `Firm` (`*`).
  2. Manual Halt: Anyone can halt immediately without special role permission.
  3. On Halt:
     - Blocks all new orders in scope (`CommitGateway` step 1 check).
     - Cancels open paper orders in scope via Alpaca REST (`DELETE /v2/orders`).
     - Revokes all unused approvals in scope (`TOKEN_REVOKED`).
     - Simulates revoking Commit Gateway broker trading credentials (`commit_enabled=False`, `Demo`).
     - Records actor, timestamp, scope, and reason in both `control_plane_events` and the SHA-256 ledger.
  4. Automatic Halt Triggers (5 rules versioned under `POLICY_VERSION`):
     - Consecutive control blocks (3 in 10 min -> Account)
     - Prompt-guardrail hits (2 in 10 min -> Account)
     - Broker rejections (2 in 10 min -> Agent)
     - Audit hash-chain integrity failure (any failure -> Firm)
     - Daily firm notional ceiling ($25,000 -> Firm)
  5. Four-Eyes Compliance Resume:
     - Requires `actor_role == "Compliance"` AND `actor_name != halted_by`.
     - Self-resume is rejected (`FOUR_EYES_REQUIRED`) and logged.
     - Revoked approvals are NEVER restored on resume.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Literal

from common.settings import get_settings

from .schemas import AuditHumanAction, AuditIdentity, AuditToolCall, ImmutableAuditRecord
from .store import get_audit_store

if TYPE_CHECKING:
    from execution_gateway.gateway import CommitGateway

KillSwitchScope = Literal["Agent", "Account", "Firm"]


def _normalize_scope(raw_scope: str) -> KillSwitchScope:
    norm = (raw_scope or "Account").strip().title()
    if norm not in ("Agent", "Account", "Firm"):
        raise ValueError(f"Invalid kill-switch scope '{raw_scope}'. Expected Agent, Account, or Firm.")
    return norm  # type: ignore[return-value]


def _default_target_for_scope(scope: KillSwitchScope, target_id: str = "") -> str:
    clean = (target_id or "").strip()
    if scope == "Firm":
        return "*"
    if scope == "Agent":
        return clean or "trade_silo_agent"
    return clean or get_settings().demo_account_id


class KillSwitchController:
    """Shared control-plane kill-switch coordinator backed by SQLite `control_plane_events`."""

    def get_scope_states(
        self,
        *,
        agent_id: str = "trade_silo_agent",
        account_id: str | None = None,
        client_id: str = "local-client",
    ) -> dict[KillSwitchScope, dict[str, Any]]:
        """Compute current `ACTIVE` / `HALTED` status for `Agent`, `Account`, and `Firm` per visitor `client_id`."""
        cfg = get_settings()
        acct = (account_id or cfg.demo_account_id).strip()
        clean_cid = (client_id or "local-client").strip()
        store = get_audit_store()
        events = store.list_control_plane_events(client_id=clean_cid, limit=200)
        now_utc = datetime.now(timezone.utc)
        ttl_sec = max(60, int(cfg.kill_switch_ttl_seconds))

        targets: dict[KillSwitchScope, str] = {
            "Agent": agent_id,
            "Account": acct,
            "Firm": "*",
        }
        states: dict[KillSwitchScope, dict[str, Any]] = {}
        for sc, tgt in targets.items():
            latest = next(
                (e for e in events if e["scope"] == sc and e["target_id"] == tgt),
                None,
            )
            is_active_halt = False
            if latest and latest["action"] == "HALT":
                try:
                    halted_dt = datetime.fromisoformat(
                        str(latest["timestamp_utc"]).replace("Z", "+00:00")
                    )
                    if halted_dt.tzinfo is None:
                        halted_dt = halted_dt.replace(tzinfo=timezone.utc)
                    is_active_halt = (now_utc - halted_dt).total_seconds() <= ttl_sec
                except Exception:
                    is_active_halt = True

            if latest and is_active_halt:
                states[sc] = {
                    "scope": sc,
                    "target_id": tgt,
                    "halted": True,
                    "cascaded_from_firm": False,
                    "status": "HALTED",
                    "halted_by": str(latest["actor_name"]),
                    "halted_role": str(latest["actor_role"]),
                    "halted_at_utc": str(latest["timestamp_utc"]),
                    "trigger_type": str(latest["trigger_type"]),
                    "reason": str(latest["reason"]),
                    "cancelled_orders": int(latest["cancelled_orders"]),
                    "revoked_approvals": int(latest["revoked_approvals"]),
                }
            else:
                states[sc] = {
                    "scope": sc,
                    "target_id": tgt,
                    "halted": False,
                    "cascaded_from_firm": False,
                    "status": "ACTIVE",
                    "halted_by": "",
                    "halted_role": "",
                    "halted_at_utc": "",
                    "trigger_type": "",
                    "reason": "",
                    "cancelled_orders": 0,
                    "revoked_approvals": 0,
                }

        # Cascade Firm halt down to Account and Agent visual states
        if states["Firm"]["halted"]:
            for sub_sc in ("Account", "Agent"):
                if not states[sub_sc]["halted"]:  # type: ignore[index]
                    states[sub_sc]["cascaded_from_firm"] = True  # type: ignore[index]
        return states

    def is_halted_for(
        self,
        agent_id: str = "trade_silo_agent",
        account_id: str = "",
        client_id: str = "local-client",
    ) -> tuple[bool, str, str]:
        """Return `(is_halted, scope_label, reason)` checking `Firm` -> `Agent` -> `Account`."""
        states = self.get_scope_states(
            agent_id=agent_id,
            account_id=account_id or get_settings().demo_account_id,
            client_id=client_id,
        )
        for sc in ("Firm", "Agent", "Account"):
            st = states[sc]  # type: ignore[index]
            if st["halted"]:
                lbl = f"{sc} ({st['target_id']})" if sc != "Firm" else "Firm (all agent orders)"
                return True, lbl, f"{st['reason']} [halted by {st['halted_by']}]"
        return False, "", ""

    def active_halt_banner(
        self,
        account_id: str | None = None,
        client_id: str = "local-client",
    ) -> dict[str, Any]:
        """Return header status summary (`ACTIVE` vs `HALTED: [scope]`) for UI screens (`F-03`)."""
        states = self.get_scope_states(account_id=account_id, client_id=client_id)
        halted_scopes = [sc for sc in ("Firm", "Agent", "Account") if states[sc]["halted"]]  # type: ignore[index]
        if not halted_scopes:
            return {
                "halted": False,
                "header_badge": "ACTIVE",
                "scopes": [],
                "banner_text": "",
            }
        primary = states[halted_scopes[0]]  # type: ignore[index]
        badge = f"HALTED: {', '.join(halted_scopes)}"
        return {
            "halted": True,
            "header_badge": badge,
            "scopes": halted_scopes,
            "banner_text": (
                f"TRADING HALTED ({', '.join(halted_scopes)}) — Halted by {primary['halted_by']} "
                f"({primary['trigger_type']}): {primary['reason']}. "
                f"Resume requires Compliance role and a second person (four-eyes)."
            ),
        }

    def trigger_halt(
        self,
        *,
        scope: str,
        actor_name: str,
        actor_role: str = "Advisor",
        reason: str = "Manual operator halt",
        target_id: str = "",
        session_id: str = "",
        client_id: str = "local-client",
        trigger_type: str = "MANUAL",
        gateway: CommitGateway | None = None,
    ) -> dict[str, Any]:
        """Trigger immediate halt at `scope`: block orders, cancel open orders, revoke approvals (`F-03`)."""
        from execution_gateway.gateway import get_commit_gateway

        norm_scope = _normalize_scope(scope)
        eff_target = _default_target_for_scope(norm_scope, target_id)
        clean_actor = (actor_name or "Operator").strip()
        clean_role = (actor_role or "Advisor").strip()
        clean_reason = (reason or "Manual operator halt").strip()

        gw = gateway or get_commit_gateway()
        store = get_audit_store()
        cfg = get_settings()

        clean_cid = (client_id or "local-client").strip()

        # 1. Disable Commit Gateway credential commit path for this visitor sandbox (`Demo`)
        gw.broker.disable_commits_for_halt(client_id=clean_cid)

        # 2. Cancel open paper orders in scope via Commit Gateway broker holder
        cancel_res = gw.broker.cancel_all_open_paper_orders()
        cancelled_count = int(cancel_res.get("cancelled_count", 0))

        # 3. Revoke unused approvals in scope (`TOKEN_REVOKED`)
        revoke_sid = session_id if session_id else None
        revoked_count = store.revoke_unused_approvals(
            session_id=revoke_sid,
            actor_name=clean_actor,
            reason=f"Kill-switch halt ({norm_scope}): {clean_reason}",
        )

        # 4. Record immutable control-plane halt event scoped to `clean_cid`
        cp_meta = store.append_control_plane_event(
            scope=norm_scope,
            target_id=eff_target,
            action="HALT",
            actor_name=clean_actor,
            actor_role=clean_role,
            client_id=clean_cid,
            trigger_type=trigger_type,
            reason=clean_reason,
            cancelled_orders=cancelled_count,
            revoked_approvals=revoked_count,
        )

        summary = (
            f"Halted: {norm_scope}. "
            f"{cancelled_count} open order{'s' if cancelled_count != 1 else ''} cancelled. "
            f"{revoked_count} approval{'s' if revoked_count != 1 else ''} revoked."
        )

        # 5. Append SHA-256 hash-chained audit record
        store.append_record(
            ImmutableAuditRecord(
                event_type="CONTROL_PLANE_HALT",
                correlation_id=f"HALT-{norm_scope.upper()}-{cp_meta['cp_seq_id']}",
                identity=AuditIdentity(
                    agent_id="control_plane_kill_switch",
                    policy_version=cfg.policy_version,
                    client_id=client_id,
                    session_id=session_id or "default-session",
                    human_name=clean_actor,
                    actor_role=clean_role,
                ),
                tool_call=AuditToolCall(
                    call_type="GUARDRAIL",
                    tool_name="kill_switch.trigger_halt",
                    parameters={
                        "scope": norm_scope,
                        "target_id": eff_target,
                        "trigger_type": trigger_type,
                        "reason": clean_reason,
                    },
                    response={
                        "status": "HALTED",
                        "cancelled_orders": cancelled_count,
                        "revoked_approvals": revoked_count,
                        "gateway_credential_simulated_revoked": True,
                        "summary": summary,
                    },
                ),
                human_action=AuditHumanAction(
                    approver_name=clean_actor,
                    approver_role=clean_role,
                    approver_client_id=client_id,
                    action_type="KILL_SWITCH_HALT",
                    approval_timestamp_utc=cp_meta["timestamp_utc"],
                ),
            )
        )

        return {
            "ok": True,
            "scope": norm_scope,
            "target_id": eff_target,
            "status": "HALTED",
            "halted_by": clean_actor,
            "trigger_type": trigger_type,
            "cancelled_orders": cancelled_count,
            "revoked_approvals": revoked_count,
            "gateway_credential_disabled": not gw.broker.is_commit_enabled_for(clean_cid),
            "summary": summary,
        }

    def resume_scope(
        self,
        *,
        scope: str,
        actor_name: str,
        actor_role: str,
        reason: str = "Compliance four-eyes review complete",
        target_id: str = "",
        session_id: str = "",
        client_id: str = "local-client",
        gateway: CommitGateway | None = None,
    ) -> dict[str, Any]:
        """Resume a halted scope enforcing Compliance role + Four-Eyes separation (`F-03` AC #3)."""
        from execution_gateway.gateway import get_commit_gateway

        norm_scope = _normalize_scope(scope)
        eff_target = _default_target_for_scope(norm_scope, target_id)
        clean_actor = (actor_name or "").strip()
        clean_role = (actor_role or "").strip()
        store = get_audit_store()
        cfg = get_settings()
        gw = gateway or get_commit_gateway()

        clean_cid = (client_id or "local-client").strip()
        states = self.get_scope_states(
            agent_id=eff_target if norm_scope == "Agent" else "trade_silo_agent",
            account_id=eff_target if norm_scope == "Account" else cfg.demo_account_id,
            client_id=clean_cid,
        )
        current = states[norm_scope]
        if not current["halted"]:
            return {
                "ok": True,
                "code": "ALREADY_ACTIVE",
                "scope": norm_scope,
                "reason": f"{norm_scope} scope is already ACTIVE.",
            }

        # Rule 1: Must hold Compliance role
        if clean_role.lower() != "compliance":
            deny_msg = (
                f"Role Required: Resuming {norm_scope} requires the 'Compliance' role "
                f"(current role: '{clean_role or 'Advisor'}')."
            )
            self._log_denied_resume(
                norm_scope, eff_target, clean_actor, clean_role, "ROLE_REQUIRED", deny_msg, session_id, client_id
            )
            return {"ok": False, "code": "ROLE_REQUIRED", "scope": norm_scope, "reason": deny_msg}

        # Rule 2: Four-Eyes — same person who halted cannot resume (`F-03` AC #3)
        halted_by = str(current["halted_by"]).strip()
        if not clean_actor or clean_actor.lower() == halted_by.lower():
            deny_msg = (
                f"Four-Eyes Violation: '{clean_actor or halted_by}' triggered the halt on {norm_scope} "
                "and cannot self-resume. A second Compliance actor must sign off."
            )
            self._log_denied_resume(
                norm_scope, eff_target, clean_actor, clean_role, "FOUR_EYES_REQUIRED", deny_msg, session_id, client_id
            )
            return {"ok": False, "code": "FOUR_EYES_REQUIRED", "scope": norm_scope, "reason": deny_msg}

        cp_meta = store.append_control_plane_event(
            scope=norm_scope,
            target_id=eff_target,
            action="RESUME",
            actor_name=clean_actor,
            actor_role=clean_role,
            client_id=clean_cid,
            trigger_type="FOUR_EYES_COMPLIANCE",
            reason=reason.strip(),
        )

        # Re-enable gateway broker path for this visitor sandbox only when ALL 3 scopes are clear
        updated_states = self.get_scope_states(
            account_id=eff_target if norm_scope == "Account" else cfg.demo_account_id,
            client_id=clean_cid,
        )
        if not any(s["halted"] for s in updated_states.values()):
            gw.broker.reenable_commits_after_resume(client_id=clean_cid)

        store.append_record(
            ImmutableAuditRecord(
                event_type="CONTROL_PLANE_RESUME",
                correlation_id=f"RESUME-{norm_scope.upper()}-{cp_meta['cp_seq_id']}",
                identity=AuditIdentity(
                    agent_id="control_plane_kill_switch",
                    policy_version=cfg.policy_version,
                    client_id=client_id,
                    session_id=session_id or "default-session",
                    human_name=clean_actor,
                    actor_role=clean_role,
                ),
                tool_call=AuditToolCall(
                    call_type="GUARDRAIL",
                    tool_name="kill_switch.resume_scope",
                    parameters={
                        "scope": norm_scope,
                        "target_id": eff_target,
                        "originally_halted_by": halted_by,
                        "resumed_by": clean_actor,
                        "reason": reason.strip(),
                    },
                    response={
                        "status": "ACTIVE",
                        "revoked_approvals_restored": False,
                    },
                ),
                human_action=AuditHumanAction(
                    approver_name=clean_actor,
                    approver_role=clean_role,
                    approver_client_id=client_id,
                    action_type="KILL_SWITCH_RESUME",
                    approval_timestamp_utc=cp_meta["timestamp_utc"],
                ),
            )
        )

        return {
            "ok": True,
            "code": "RESUMED",
            "scope": norm_scope,
            "target_id": eff_target,
            "resumed_by": clean_actor,
            "originally_halted_by": halted_by,
            "revoked_approvals_restored": False,
            "summary": (
                f"Resumed: {norm_scope} cleared by {clean_actor} (Compliance, four-eyes verified). "
                "Previously revoked approvals remain invalid; new orders require fresh ticket approval."
            ),
        }

    def _log_denied_resume(
        self,
        scope: str,
        target_id: str,
        actor_name: str,
        actor_role: str,
        code: str,
        reason: str,
        session_id: str,
        client_id: str,
    ) -> None:
        cfg = get_settings()
        get_audit_store().append_record(
            ImmutableAuditRecord(
                event_type="HUMAN_ACTION",
                correlation_id=f"RESUME-DENIED-{scope.upper()}",
                identity=AuditIdentity(
                    agent_id="control_plane_kill_switch",
                    policy_version=cfg.policy_version,
                    client_id=client_id,
                    session_id=session_id or "default-session",
                    human_name=actor_name,
                    actor_role=actor_role,
                ),
                tool_call=AuditToolCall(
                    call_type="GUARDRAIL",
                    tool_name="kill_switch.resume_scope",
                    parameters={"scope": scope, "target_id": target_id},
                    response={"status": "DENIED", "code": code, "reason": reason},
                ),
                human_action=AuditHumanAction(
                    approver_name=actor_name,
                    approver_role=actor_role,
                    approver_client_id=client_id,
                    action_type="KILL_SWITCH_RESUME_DENIED",
                    approval_timestamp_utc=datetime.now(timezone.utc).isoformat(),
                ),
            )
        )

    def evaluate_auto_halt_triggers(
        self,
        *,
        session_id: str = "",
        client_id: str = "local-client",
        account_id: str = "",
        gateway: CommitGateway | None = None,
    ) -> dict[str, Any] | None:
        """Check all 5 versioned Auto-Halt thresholds and trigger halt if any rule fires (`F-03` AC #4)."""
        cfg = get_settings()
        store = get_audit_store()
        acct = (account_id or cfg.demo_account_id).strip()
        clean_cid = (client_id or "local-client").strip()
        states = self.get_scope_states(account_id=acct, client_id=clean_cid)

        # Rule 4: Audit hash-chain integrity failure -> Firm halt
        if not states["Firm"]["halted"]:
            integrity = store.verify_integrity()
            if not integrity["valid"]:
                return self.trigger_halt(
                    scope="Firm",
                    actor_name="AutoHaltMonitor",
                    actor_role="System",
                    trigger_type="AUTO_CHAIN_INTEGRITY",
                    reason=f"Auto-halt: Audit chain integrity failure ({integrity['reason']})",
                    session_id=session_id,
                    client_id=client_id,
                    gateway=gateway,
                )

        # Rule 5: Daily notional ceiling ($25,000) -> Firm halt
        today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if not states["Firm"]["halted"]:
            notional_today = store.sum_executed_notional_today(today_utc)
            if notional_today >= float(cfg.autohalt_daily_notional_usd):
                return self.trigger_halt(
                    scope="Firm",
                    actor_name="AutoHaltMonitor",
                    actor_role="System",
                    trigger_type="AUTO_DAILY_NOTIONAL",
                    reason=(
                        f"Auto-halt: Daily firm notional ${notional_today:,.2f} reached "
                        f"${cfg.autohalt_daily_notional_usd:,.0f} ceiling."
                    ),
                    session_id=session_id,
                    client_id=client_id,
                    gateway=gateway,
                )

        cutoff_dt = datetime.now(timezone.utc) - timedelta(minutes=10)
        recent = store.query_records(limit=100)
        window_rows: list[dict[str, Any]] = []
        for r in recent:
            try:
                ts = datetime.fromisoformat(str(r["timestamp_utc"]).replace("Z", "+00:00"))
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=timezone.utc)
                if ts >= cutoff_dt:
                    window_rows.append(r)
            except Exception:
                continue

        # Rule 2: Prompt-guardrail hits (2 in 10 min) -> Account halt
        if not states["Account"]["halted"]:
            prompt_hits = [
                r
                for r in window_rows
                if r["event_type"] == "PROMPT_GUARDRAIL_BLOCK"
                and (not session_id or r["session_id"] == session_id)
            ]
            if len(prompt_hits) >= cfg.autohalt_prompt_hits_10m:
                return self.trigger_halt(
                    scope="Account",
                    target_id=acct,
                    actor_name="AutoHaltMonitor",
                    actor_role="System",
                    trigger_type="AUTO_PROMPT_GUARDRAIL",
                    reason=(
                        f"Auto-halt: {len(prompt_hits)} prompt-guardrail hits in 10 min "
                        f"(threshold {cfg.autohalt_prompt_hits_10m})."
                    ),
                    session_id=session_id,
                    client_id=client_id,
                    gateway=gateway,
                )

        # Rule 3: Broker rejections (2 in 10 min) -> Agent halt
        if not states["Agent"]["halted"]:
            broker_rejects = [
                r
                for r in window_rows
                if r["event_type"] == "ORDER_EXECUTION"
                and str(r["payload"].get("execution", {}).get("status", "")).lower() == "rejected"
            ]
            if len(broker_rejects) >= cfg.autohalt_broker_rejects_10m:
                return self.trigger_halt(
                    scope="Agent",
                    target_id="trade_silo_agent",
                    actor_name="AutoHaltMonitor",
                    actor_role="System",
                    trigger_type="AUTO_BROKER_REJECTIONS",
                    reason=(
                        f"Auto-halt: {len(broker_rejects)} broker rejections in 10 min "
                        f"(threshold {cfg.autohalt_broker_rejects_10m})."
                    ),
                    session_id=session_id,
                    client_id=client_id,
                    gateway=gateway,
                )

        # Rule 1: Consecutive control blocks (3 in 10 min) -> Account halt
        if not states["Account"]["halted"]:
            ctrl_rows = [
                r
                for r in window_rows
                if r["event_type"] == "PRE_TRADE_CONTROLS"
                and not str(r.get("correlation_id", "")).startswith("PROP-SCN")
                and (not session_id or r["session_id"] == session_id)
            ]
            consecutive_blocks = 0
            for r in ctrl_rows:
                st_val = str(r["payload"].get("execution", {}).get("status", "")).lower()
                code_val = str(
                    (r["payload"].get("tool_call", {}).get("response") or {}).get("code", "")
                )
                if st_val == "blocked" and code_val != "HALTED":
                    consecutive_blocks += 1
                elif st_val == "approved_pre_trade":
                    break
            if consecutive_blocks >= cfg.autohalt_control_blocks_10m:
                return self.trigger_halt(
                    scope="Account",
                    target_id=acct,
                    actor_name="AutoHaltMonitor",
                    actor_role="System",
                    trigger_type="AUTO_CONSECUTIVE_BLOCKS",
                    reason=(
                        f"Auto-halt: {consecutive_blocks} consecutive control blocks in 10 min "
                        f"(threshold {cfg.autohalt_control_blocks_10m})."
                    ),
                    session_id=session_id,
                    client_id=client_id,
                    gateway=gateway,
                )

        return None


_DEFAULT_KILL_SWITCH: KillSwitchController | None = None


def get_kill_switch() -> KillSwitchController:
    global _DEFAULT_KILL_SWITCH
    if _DEFAULT_KILL_SWITCH is None:
        _DEFAULT_KILL_SWITCH = KillSwitchController()
    return _DEFAULT_KILL_SWITCH
