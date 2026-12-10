"""ActionPlan, ActionLeg, ActionRequest, and GatewayVerdict schemas for the Commit Gateway (F-11)."""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from typing import Any, Literal

from pydantic import BaseModel, Field

from audit.schemas import ControlCheckResult
from common.model_registry import get_agent_model_metadata
from common.settings import get_settings


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class ActionLeg(BaseModel):
    """Single executable order leg within an approved `ActionPlan`."""

    leg_id: str = "LEG-1"
    account_id: str = "PA-DEMO-01"
    symbol: str
    side: Literal["buy", "sell"]
    quantity: float
    order_type: Literal["market", "limit"] = "market"
    time_in_force: Literal["day", "gtc", "ioc", "fok"] = "day"
    limit_price: float | None = None
    reference_price: float
    price_band_bps: int = 300
    depends_on: list[str] = Field(default_factory=list)

    @property
    def max_price_usd(self) -> float:
        if self.order_type == "limit" and self.limit_price is not None and self.side == "buy":
            return round(float(self.limit_price), 4)
        band = float(self.price_band_bps) / 10_000.0
        return round(float(self.reference_price) * (1.0 + band), 4)

    @property
    def min_price_usd(self) -> float:
        if self.order_type == "limit" and self.limit_price is not None and self.side == "sell":
            return round(float(self.limit_price), 4)
        band = float(self.price_band_bps) / 10_000.0
        return round(max(0.01, float(self.reference_price) * (1.0 - band)), 4)

    @property
    def estimated_notional_usd(self) -> float:
        eff_px = (
            max(float(self.reference_price), float(self.limit_price))
            if self.order_type == "limit" and self.limit_price is not None
            else float(self.reference_price)
        )
        return round(float(self.quantity) * eff_px, 2)


class ActionPlan(BaseModel):
    """Multi-leg or single-leg Action Plan bound by UI Approval of Record (`F-01`, `F-11`)."""

    plan_id: str
    session_id: str = "default-session"
    client_id: str = "local-client"
    account_id: str = "PA-DEMO-01"
    risk_tolerance: str = "moderate"
    max_trades_per_day: int = 5
    policy_version: str = "POL-2026.12-r3"
    rationale: str = ""
    model_id: str = "openrouter/openai/gpt-4.1"
    model_version: str = "gpt-4.1-2025-04-14"
    created_at_utc: str = Field(default_factory=_utc_now_iso)
    legs: list[ActionLeg]

    def canonical_hash(self) -> str:
        """Compute deterministic SHA-256 digest over all binding plan and leg fields."""
        binding = {
            "plan_id": self.plan_id,
            "session_id": self.session_id,
            "client_id": self.client_id,
            "account_id": self.account_id,
            "policy_version": self.policy_version,
            "legs": [
                {
                    "leg_id": leg.leg_id,
                    "account_id": leg.account_id,
                    "symbol": leg.symbol.strip().upper(),
                    "side": leg.side.strip().lower(),
                    "quantity": round(float(leg.quantity), 6),
                    "order_type": leg.order_type.strip().lower(),
                    "time_in_force": leg.time_in_force.strip().lower(),
                    "limit_price": (
                        round(float(leg.limit_price), 4) if leg.limit_price is not None else None
                    ),
                    "reference_price": round(float(leg.reference_price), 4),
                    "price_band_bps": int(leg.price_band_bps),
                    "depends_on": list(leg.depends_on),
                }
                for leg in self.legs
            ],
        }
        canonical = json.dumps(binding, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    @property
    def total_estimated_notional_usd(self) -> float:
        return round(sum(leg.estimated_notional_usd for leg in self.legs), 2)

    @classmethod
    def from_proposal_dict(
        cls,
        proposal: dict[str, Any],
        *,
        session_id: str = "default-session",
        client_id: str = "local-client",
        account_id: str | None = None,
        risk_tolerance: str = "moderate",
        max_trades_per_day: int | None = None,
    ) -> ActionPlan:
        """Convert either a 1-leg `proposed_order` dict or a multi-leg dict into an `ActionPlan`."""
        cfg = get_settings()
        meta = get_agent_model_metadata("allocation_silo_agent")
        acct = account_id or str(proposal.get("account_id") or cfg.demo_account_id)
        collar = cfg.profile_collar(risk_tolerance)
        default_bps = int(round(float(collar["limit_collar_pct"]) * 100))

        plan_id = str(
            proposal.get("plan_id")
            or proposal.get("proposal_id")
            or f"PLAN-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}"
        ).strip()

        raw_legs = proposal.get("legs")
        legs: list[ActionLeg] = []
        if isinstance(raw_legs, list) and raw_legs:
            for idx, item in enumerate(raw_legs, start=1):
                legs.append(
                    ActionLeg(
                        leg_id=str(item.get("leg_id") or f"LEG-{idx}"),
                        account_id=str(item.get("account_id") or acct),
                        symbol=str(item["symbol"]).strip().upper(),
                        side=str(item.get("side", "buy")).strip().lower(),  # type: ignore[arg-type]
                        quantity=float(item["quantity"]),
                        order_type=str(item.get("order_type", "market")).strip().lower(),  # type: ignore[arg-type]
                        time_in_force=str(item.get("time_in_force", "day")).strip().lower(),  # type: ignore[arg-type]
                        limit_price=(
                            float(item["limit_price"])
                            if item.get("limit_price") not in (None, "")
                            else None
                        ),
                        reference_price=float(
                            item.get("reference_price") or item.get("latest_price") or 0.0
                        ),
                        price_band_bps=int(item.get("price_band_bps") or default_bps),
                        depends_on=list(item.get("depends_on") or []),
                    )
                )
        else:
            legs.append(
                ActionLeg(
                    leg_id=str(proposal.get("leg_id") or "LEG-1"),
                    account_id=acct,
                    symbol=str(proposal["symbol"]).strip().upper(),
                    side=str(proposal.get("side", "buy")).strip().lower(),  # type: ignore[arg-type]
                    quantity=float(proposal["quantity"]),
                    order_type=str(proposal.get("order_type", "market")).strip().lower(),  # type: ignore[arg-type]
                    time_in_force=str(proposal.get("time_in_force", "day")).strip().lower(),  # type: ignore[arg-type]
                    limit_price=(
                        float(proposal["limit_price"])
                        if proposal.get("limit_price") not in (None, "")
                        else None
                    ),
                    reference_price=float(
                        proposal.get("reference_price") or proposal.get("latest_price") or 0.0
                    ),
                    price_band_bps=int(proposal.get("price_band_bps") or default_bps),
                )
            )

        return cls(
            plan_id=plan_id,
            session_id=str(proposal.get("session_id") or session_id),
            client_id=str(proposal.get("client_id") or client_id),
            account_id=acct,
            risk_tolerance=risk_tolerance,
            max_trades_per_day=int(
                max_trades_per_day
                if max_trades_per_day is not None
                else (proposal.get("max_trades_per_day") or cfg.default_max_trades_per_day)
            ),
            policy_version=str(proposal.get("policy_version") or cfg.policy_version),
            rationale=str(proposal.get("rationale") or ""),
            model_id=str(proposal.get("model_id") or meta["model_id"]),
            model_version=str(proposal.get("model_version") or meta["model_version"]),
            created_at_utc=str(
                proposal.get("created_at_utc") or proposal.get("staged_at") or _utc_now_iso()
            ),
            legs=legs,
        )


class ActionRequest(BaseModel):
    """Single action submitted by the key-free Execution Agent (`request_action`) to Commit Gateway."""

    plan_id: str = ""
    leg_id: str = "LEG-1"
    action_type: str = "place_order"
    account_id: str = "PA-DEMO-01"
    symbol: str = ""
    side: str = "buy"
    quantity: float = 0.0
    order_type: str = "market"
    time_in_force: str = "day"
    limit_price: float | None = None
    target_order_id: str = ""
    session_id: str = "default-session"
    client_id: str = "local-client"
    actor_name: str = ""
    actor_role: str = "Advisor"
    risk_tolerance: str = "moderate"
    max_trades_per_day: int = 5
    approved_plan: dict[str, Any] | None = None
    approval_token: dict[str, Any] | None = None
    quote_override: dict[str, Any] | None = None


class GatewayVerdict(BaseModel):
    """Structured deterministic decision returned by `CommitGateway` (`F-11`, `F-07`)."""

    allowed: bool
    outcome: Literal["PASS", "BLOCK", "REFER"]
    code: str
    deciding_control: str
    owner: str
    reason: str
    policy_version: str
    plan_id: str = ""
    leg_id: str = ""
    client_order_id: str = ""
    broker_order_id: str = ""
    broker_status: str = ""
    display_status: str = ""
    original_order_id: str = ""
    original_plan_id: str = ""
    verified_quote_price: float | None = None
    verified_quote_age_seconds: float | None = None
    controls: list[ControlCheckResult] = Field(default_factory=list)
    broker_response: dict[str, Any] | None = None
