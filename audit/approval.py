"""UI-Only ActionPlan Approval Signer & Verifier with 5-Minute Expiry and Session Binding (F-01, F-02).

Security guarantees:
  1. Ephemeral CSPRNG secret generated at container boot when `AUDIT_APPROVAL_SECRET` is unset,
     so public repository viewers cannot forge HMAC signatures from a static default string.
     When `REQUIRE_EXPLICIT_HMAC_SECRET=true`, missing/weak secrets fail closed.
  2. v2 tokens (`sign_action_plan_approval`) bind `plan_id`, canonical `plan_hash` (every leg's
     account, symbol, side, quantity, order_type, time_in_force, limit_price, price_band_bps),
     `session_id`, `client_id`, `policy_version`, `issued_at_utc`, and `expires_at_utc` (5-min TTL).
  3. Single-use & revocable: tokens consumed (`TOKEN_CONSUMED`) or revoked (`TOKEN_REVOKED`) in
     `ImmutableAuditStore` are permanently rejected.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import os
import secrets
from typing import TYPE_CHECKING, Any

from common.settings import get_settings

if TYPE_CHECKING:
    from execution_gateway.schemas import ActionPlan

_EPHEMERAL_BOOT_SECRET: bytes = secrets.token_hex(32).encode("utf-8")
_INSECURE_PLACEHOLDERS = {
    "",
    "adk-wealth-demo-hmac-secret-change-in-prod",
    "changeme",
    "secret",
}


class ApprovalSecretError(RuntimeError):
    """Raised when `REQUIRE_EXPLICIT_HMAC_SECRET=true` and `AUDIT_APPROVAL_SECRET` is missing/weak."""


def _get_secret() -> bytes:
    configured = os.getenv("AUDIT_APPROVAL_SECRET", "").strip()
    require_explicit = os.getenv("REQUIRE_EXPLICIT_HMAC_SECRET", "false").strip().lower() == "true"
    if configured in _INSECURE_PLACEHOLDERS or len(configured) < 16:
        if require_explicit:
            raise ApprovalSecretError(
                "Missing or weak AUDIT_APPROVAL_SECRET (>= 16 chars required in strict mode)."
            )
        return _EPHEMERAL_BOOT_SECRET
    return configured.encode("utf-8")


# ---------------------------------------------------------------------------
# v2 ActionPlan Approval Service (UI-Only, 5-Minute Expiry, Session-Bound)
# ---------------------------------------------------------------------------
def _canonical_plan_approval_message(
    *,
    plan_id: str,
    plan_hash: str,
    session_id: str,
    client_id: str,
    account_id: str,
    policy_version: str,
    approver_name: str,
    approver_role: str,
    approved_at_utc: str,
    expires_at_utc: str,
) -> bytes:
    msg = (
        f"v2|{plan_id.strip()}|{plan_hash.strip()}|{session_id.strip()}|"
        f"{client_id.strip()}|{account_id.strip()}|{policy_version.strip()}|"
        f"{approver_name.strip()}|{approver_role.strip()}|"
        f"{approved_at_utc.strip()}|{expires_at_utc.strip()}"
    )
    return msg.encode("utf-8")


def sign_action_plan_approval(
    plan: ActionPlan,
    *,
    approver_name: str,
    approver_role: str = "Advisor",
    approved_at: datetime | None = None,
    ttl_seconds: int | None = None,
) -> dict[str, Any]:
    """Mint a v2 HMAC-SHA256 `ActionPlan` token exclusively from a UI Order Ticket confirmation."""
    cfg = get_settings()
    now_dt = approved_at or datetime.now(timezone.utc)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)
    ttl = int(ttl_seconds if ttl_seconds is not None else cfg.approval_ttl_seconds)
    exp_dt = now_dt + timedelta(seconds=ttl)

    issued_iso = now_dt.isoformat()
    expires_iso = exp_dt.isoformat()
    plan_hash = plan.canonical_hash()

    msg_bytes = _canonical_plan_approval_message(
        plan_id=plan.plan_id,
        plan_hash=plan_hash,
        session_id=plan.session_id,
        client_id=plan.client_id,
        account_id=plan.account_id,
        policy_version=plan.policy_version,
        approver_name=approver_name,
        approver_role=approver_role,
        approved_at_utc=issued_iso,
        expires_at_utc=expires_iso,
    )
    signature = hmac.new(_get_secret(), msg_bytes, hashlib.sha256).hexdigest()

    first_leg = plan.legs[0]
    return {
        "token_version": "v2",
        "plan_id": plan.plan_id,
        "proposal_id": plan.plan_id,
        "plan_hash": plan_hash,
        "leg_count": len(plan.legs),
        "symbol": first_leg.symbol,
        "side": first_leg.side,
        "quantity": first_leg.quantity,
        "account_id": plan.account_id,
        "policy_version": plan.policy_version,
        "approver_name": approver_name.strip(),
        "approver_role": approver_role.strip(),
        "client_id": plan.client_id.strip(),
        "session_id": plan.session_id.strip(),
        "approved_at_utc": issued_iso,
        "expires_at_utc": expires_iso,
        "ttl_seconds": ttl,
        "ui_minted_only": True,
        "signature": signature,
    }


def compute_approval_remaining_seconds(
    token: dict[str, Any] | None,
    *,
    now_utc: datetime | None = None,
) -> int:
    """Return remaining seconds before `expires_at_utc` (`0` if expired or missing)."""
    if not isinstance(token, dict) or not token.get("expires_at_utc"):
        return 0
    now_dt = now_utc or datetime.now(timezone.utc)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)
    try:
        exp_dt = datetime.fromisoformat(str(token["expires_at_utc"]).replace("Z", "+00:00"))
        if exp_dt.tzinfo is None:
            exp_dt = exp_dt.replace(tzinfo=timezone.utc)
        return max(0, int((exp_dt - now_dt).total_seconds()))
    except Exception:
        return 0


def verify_action_plan_approval(
    token: dict[str, Any] | None,
    plan: ActionPlan,
    expected_session_id: str,
    *,
    now_utc: datetime | None = None,
) -> tuple[bool, str, str]:
    """Verify v2 `ActionPlan` token signature, session isolation, plan hash, expiry, and single-use."""
    from audit.store import get_audit_store

    if not isinstance(token, dict):
        return (
            False,
            "APPROVAL_REQUIRED",
            "Approval Required: No UI Order Ticket approval token found. Typed chat approvals are not accepted.",
        )

    try:
        secret = _get_secret()
    except ApprovalSecretError as exc:
        return False, "CONFIG_UNAVAILABLE", str(exc)

    if token.get("token_version") != "v2":
        return (
            False,
            "APPROVAL_REQUIRED",
            "Approval Required: Action requires a v2 UI-minted ActionPlan approval token.",
        )

    required_fields = (
        "plan_id",
        "plan_hash",
        "session_id",
        "client_id",
        "account_id",
        "policy_version",
        "approver_name",
        "approver_role",
        "approved_at_utc",
        "expires_at_utc",
        "signature",
    )
    for field in required_fields:
        if token.get(field) in (None, ""):
            return False, "INVALID_APPROVAL_TOKEN", f"Approval token missing required field '{field}'."

    tok_session = str(token["session_id"]).strip()
    clean_expected_sid = (expected_session_id or "").strip()
    if clean_expected_sid and tok_session != clean_expected_sid:
        return (
            False,
            "CROSS_SESSION_APPROVAL_DENIED",
            f"Session Isolation Block: Approval token belongs to another session and cannot release orders in '{clean_expected_sid}'.",
        )

    if str(token["plan_id"]).strip() != plan.plan_id.strip():
        return (
            False,
            "OUTSIDE_APPROVED_PLAN",
            f"Action is outside approved plan on field 'plan_id': token binds '{token['plan_id']}', requested '{plan.plan_id}'.",
        )

    expected_msg = _canonical_plan_approval_message(
        plan_id=str(token["plan_id"]),
        plan_hash=str(token["plan_hash"]),
        session_id=tok_session,
        client_id=str(token["client_id"]),
        account_id=str(token["account_id"]),
        policy_version=str(token["policy_version"]),
        approver_name=str(token["approver_name"]),
        approver_role=str(token["approver_role"]),
        approved_at_utc=str(token["approved_at_utc"]),
        expires_at_utc=str(token["expires_at_utc"]),
    )
    expected_sig = hmac.new(secret, expected_msg, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected_sig, str(token["signature"]).strip()):
        return False, "INVALID_APPROVAL_SIGNATURE", "Invalid HMAC-SHA256 signature on ActionPlan approval token."

    computed_plan_hash = plan.canonical_hash()
    if not hmac.compare_digest(str(token["plan_hash"]).strip(), computed_plan_hash):
        return (
            False,
            "OUTSIDE_APPROVED_PLAN",
            "Action is outside approved plan on field 'plan_hash': order was resized, repriced, or modified after approval and requires a fresh approval.",
        )

    now_dt = now_utc or datetime.now(timezone.utc)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)
    try:
        exp_dt = datetime.fromisoformat(str(token["expires_at_utc"]).replace("Z", "+00:00"))
        if exp_dt.tzinfo is None:
            exp_dt = exp_dt.replace(tzinfo=timezone.utc)
    except Exception:
        return False, "INVALID_APPROVAL_TOKEN", "Malformed expires_at_utc timestamp on approval token."

    if now_dt > exp_dt:
        return (
            False,
            "TOKEN_EXPIRED",
            f"Approval Expired: Token for plan '{plan.plan_id}' expired at {token['expires_at_utc']} (5-minute TTL). Re-approve on the Order Ticket.",
        )

    store = get_audit_store()
    state_code, state_reason = store.check_plan_token_lifecycle(
        plan_id=plan.plan_id,
        session_id=tok_session,
    )
    if state_code != "ACTIVE":
        return False, state_code, state_reason

    return (
        True,
        "OK",
        f"Verified single-use UI ActionPlan approval by '{token['approver_name']}' (expires {token['expires_at_utc']}).",
    )


# ---------------------------------------------------------------------------
# Legacy v1 Single-Order Signer/Verifier (Retained for backward-compat callback tests)
# ---------------------------------------------------------------------------
def _canonical_approval_message(
    *,
    proposal_id: str,
    symbol: str,
    side: str,
    quantity: float,
    approver_name: str,
    client_id: str,
    session_id: str,
    approved_at_utc: str,
) -> bytes:
    qty_norm = f"{float(quantity):.6f}"
    msg = (
        f"{proposal_id.strip()}|{symbol.strip().upper()}|{side.strip().lower()}|"
        f"{qty_norm}|{approver_name.strip()}|{client_id.strip()}|"
        f"{session_id.strip()}|{approved_at_utc.strip()}"
    )
    return msg.encode("utf-8")


def sign_human_approval(
    *,
    proposal_id: str,
    symbol: str,
    side: str,
    quantity: float,
    approver_name: str,
    client_id: str,
    session_id: str,
    approved_at_utc: str | None = None,
) -> dict[str, Any]:
    """Legacy v1 single-order signer retained for unit tests of `trade_silo_agent/callbacks.py`."""
    ts = approved_at_utc or datetime.now(timezone.utc).isoformat()
    payload_bytes = _canonical_approval_message(
        proposal_id=proposal_id,
        symbol=symbol,
        side=side,
        quantity=quantity,
        approver_name=approver_name,
        client_id=client_id,
        session_id=session_id,
        approved_at_utc=ts,
    )
    signature = hmac.new(_get_secret(), payload_bytes, hashlib.sha256).hexdigest()
    return {
        "proposal_id": proposal_id.strip(),
        "symbol": symbol.strip().upper(),
        "side": side.strip().lower(),
        "quantity": float(quantity),
        "approver_name": approver_name.strip(),
        "client_id": client_id.strip(),
        "session_id": session_id.strip(),
        "approved_at_utc": ts,
        "signature": signature,
    }


def verify_human_approval(
    approval_payload: dict[str, Any] | None,
    *,
    expected_symbol: str,
    expected_side: str,
    expected_quantity: float,
) -> tuple[bool, str]:
    """Legacy v1 single-order verifier retained for `trade_silo_agent/callbacks.py` tests."""
    if not isinstance(approval_payload, dict):
        return False, "Missing human approval token payload."

    required = (
        "proposal_id",
        "symbol",
        "side",
        "quantity",
        "approver_name",
        "client_id",
        "session_id",
        "approved_at_utc",
        "signature",
    )
    for key in required:
        if approval_payload.get(key) in (None, ""):
            return False, f"Incomplete human approval token: missing '{key}'."

    tok_symbol = str(approval_payload["symbol"]).strip().upper()
    tok_side = str(approval_payload["side"]).strip().lower()
    tok_qty = float(approval_payload["quantity"])

    if tok_symbol != expected_symbol.strip().upper():
        return (
            False,
            f"Approval symbol '{tok_symbol}' does not match order symbol '{expected_symbol}'.",
        )
    if tok_side != expected_side.strip().lower():
        return (
            False,
            f"Approval side '{tok_side}' does not match order side '{expected_side}'.",
        )
    if abs(tok_qty - float(expected_quantity)) > 1e-6:
        return (
            False,
            f"Approval quantity {tok_qty:g} does not match order quantity {float(expected_quantity):g}.",
        )

    expected_bytes = _canonical_approval_message(
        proposal_id=str(approval_payload["proposal_id"]),
        symbol=tok_symbol,
        side=tok_side,
        quantity=tok_qty,
        approver_name=str(approval_payload["approver_name"]),
        client_id=str(approval_payload["client_id"]),
        session_id=str(approval_payload["session_id"]),
        approved_at_utc=str(approval_payload["approved_at_utc"]),
    )
    expected_sig = hmac.new(_get_secret(), expected_bytes, hashlib.sha256).hexdigest()
    provided_sig = str(approval_payload["signature"]).strip()

    if not hmac.compare_digest(expected_sig, provided_sig):
        return False, "Invalid HMAC signature on human approval token."

    return (
        True,
        f"Verified approval by '{approval_payload['approver_name']}' at {approval_payload['approved_at_utc']}.",
    )
