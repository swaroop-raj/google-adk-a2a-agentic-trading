"""Automatic Post-Submission Fill Reconciler & Market-Hours Status Translator (F-04).

Polls Alpaca `GET /v2/orders/{order_id}` after order submission so orders automatically
transition from `Submitted` -> `Accepted` / `Queued for market open` -> `Filled` (or `Cancelled`),
appending `ORDER_STATUS_UPDATED` events to the SHA-256 hash-chained Audit Ledger.
"""

from __future__ import annotations

import time
from typing import Any

from audit.alpaca_rest import fetch_alpaca_market_clock, format_institutional_order_status
from audit.schemas import (
    AuditExecution,
    AuditIdentity,
    AuditReasoning,
    AuditToolCall,
    ImmutableAuditRecord,
)
from audit.store import get_audit_store
from common.model_registry import get_agent_model_metadata
from common.settings import get_settings

from .broker_client import BrokerCredentialHolder

_TERMINAL_ORDER_STATUSES = {
    "filled",
    "canceled",
    "cancelled",
    "rejected",
    "expired",
    "done_for_day",
}


class FillReconciler:
    """Polls broker order status and records lifecycle updates in `ImmutableAuditStore` (`F-04`)."""

    def __init__(self, broker: BrokerCredentialHolder | None = None) -> None:
        self.broker = broker or BrokerCredentialHolder()

    def reconcile_order(
        self,
        *,
        plan_id: str,
        order_id: str,
        client_order_id: str = "",
        session_id: str = "default-session",
        client_id: str = "local-client",
        actor_name: str = "",
        max_polls: int = 3,
        poll_interval_seconds: float = 0.5,
        market_is_open: bool | None = None,
    ) -> dict[str, Any]:
        """Poll `GET /v2/orders/{order_id}` up to `max_polls` times and record status transition."""
        clean_oid = (order_id or "").strip()
        if not clean_oid:
            return {"ok": False, "error": "Missing order_id for reconciliation."}

        mkt_open = (
            fetch_alpaca_market_clock()["is_open"] if market_is_open is None else market_is_open
        )
        latest_order: dict[str, Any] | None = None

        for attempt in range(max(1, int(max_polls))):
            res = self.broker.get_paper_order(clean_oid)
            if not res.get("ok"):
                if attempt == max_polls - 1:
                    return {"ok": False, "error": res.get("error", "Unable to query broker order.")}
            else:
                latest_order = res.get("order") or {}
                raw_st = str(latest_order.get("status") or "").strip().lower()
                if raw_st in _TERMINAL_ORDER_STATUSES or not mkt_open:
                    # Outside US market hours an accepted order rests as Queued for market open immediately
                    break
            if attempt < max_polls - 1 and poll_interval_seconds > 0:
                time.sleep(poll_interval_seconds)

        if latest_order is None:
            return {"ok": False, "error": "No broker order payload returned."}

        raw_status = str(latest_order.get("status") or "accepted").strip().lower()
        display_status = format_institutional_order_status(raw_status, market_is_open=mkt_open)

        fills: dict[str, Any] | None = None
        if latest_order.get("filled_avg_price") or raw_status in ("filled", "partially_filled"):
            fills = {
                "filled_qty": latest_order.get("filled_qty"),
                "filled_avg_price": latest_order.get("filled_avg_price"),
                "filled_at": latest_order.get("filled_at"),
            }

        cancellations: dict[str, Any] | None = None
        if raw_status in ("canceled", "cancelled"):
            cancellations = {
                "canceled_at": latest_order.get("canceled_at") or "",
                "status": "cancelled",
            }

        cfg = get_settings()
        sym = str(latest_order.get("symbol") or "").upper()
        side = str(latest_order.get("side") or "").upper()
        qty = str(latest_order.get("qty") or "")

        get_audit_store().append_record(
            ImmutableAuditRecord(
                event_type="ORDER_STATUS_UPDATED",
                correlation_id=plan_id.strip(),
                identity=AuditIdentity(
                    agent_id="fill_reconciler",
                    layer_tag="NON_AGENT_GATEWAY",
                    model_name="NONE (Deterministic Python)",
                    model_version="non-llm-control-plane",
                    provider="Non-Agent Control Plane",
                    policy_version=cfg.policy_version,
                    client_id=client_id,
                    session_id=session_id,
                    human_name=actor_name,
                ),
                reasoning=AuditReasoning(
                    recommendation=f"{side} {qty} {sym}".strip(),
                    rationale_summary=f"Broker status reconciled to '{display_status}'.",
                ),
                tool_call=AuditToolCall(
                    call_type="GATEWAY",
                    tool_name="fill_reconciler.get_paper_order",
                    parameters={"order_id": clean_oid, "plan_id": plan_id},
                    response=latest_order,
                ),
                execution=AuditExecution(
                    client_order_id=client_order_id or str(latest_order.get("client_order_id") or ""),
                    order_id=clean_oid,
                    status=raw_status,
                    display_status=display_status,
                    fills=fills,
                    cancellations=cancellations,
                ),
            )
        )

        return {
            "ok": True,
            "plan_id": plan_id,
            "order_id": clean_oid,
            "raw_status": raw_status,
            "display_status": display_status,
            "fills": fills,
            "cancellations": cancellations,
        }
