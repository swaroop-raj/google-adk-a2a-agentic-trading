"""HMAC-SHA256 Human Approval Token Signer & Verifier across A2A Silos."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import hmac
import os
from typing import Any


def _get_secret() -> bytes:
    secret = os.getenv(
        "AUDIT_APPROVAL_SECRET",
        "adk-wealth-demo-hmac-secret-change-in-prod",
    ).strip()
    return secret.encode("utf-8")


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
    """Mint an HMAC-signed Human Approval proof when the user approves a trade."""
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
    """Verify HMAC signature and exact order parameter match inside `trade_silo_agent`."""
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
