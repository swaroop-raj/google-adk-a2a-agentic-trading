"""Centralized typed settings for Keystone | Governed Agentic Trading (v1.1).

Reads environment variables (and `.env` / bridged `st.secrets`) dynamically so unit tests
using `monkeypatch.setenv` always observe live overrides while keeping one source of truth.
"""

from __future__ import annotations

from datetime import datetime, timezone
import os
from typing import Any

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

CONTAINER_BOOT_UTC: str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

DEFAULT_ALLOWED_SYMBOLS_CSV = "VOO,SPY,QQQ,VTI,BND,SCHD,AAPL,MSFT,NVDA,GOOGL,AMZN,JPM"
DEFAULT_RESTRICTED_SYMBOLS_CSV = "GME,AMC,TQQQ,SQQQ,COIN,UVXY"


class KeystoneSettings(BaseSettings):
    """Typed runtime configuration aligned with Primary Spec decisions D-1 through D-7."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )

    # Brand & Policy Identity (D-1, F-08, F-09a)
    app_brand_name: str = Field(
        default="Keystone | Governed Agentic Trading",
        validation_alias="APP_BRAND_NAME",
    )
    app_brand_short: str = Field(
        default="KEYSTONE",
        validation_alias="APP_BRAND_SHORT",
    )
    app_brand_sublabel: str = Field(
        default="Live Alpaca Paper Trading Enabled · Multi-Agent A2A Governance",
        validation_alias="APP_BRAND_SUBLABEL",
    )
    policy_version: str = Field(
        default="POL-2026.12-r3",
        validation_alias="POLICY_VERSION",
    )
    demo_account_id: str = Field(
        default="PA-DEMO-01",
        validation_alias="DEMO_ACCOUNT_ID",
    )
    keystone_mode: str = Field(
        default="multiport",
        validation_alias="KEYSTONE_MODE",
    )

    # Paper-Only Safety & Universe (F-11, F-09a)
    alpaca_paper_trade: str = Field(
        default="true",
        validation_alias="ALPACA_PAPER_TRADE",
    )
    alpaca_paper_base_url: str = Field(
        default="https://paper-api.alpaca.markets",
        validation_alias="ALPACA_PAPER_BASE_URL",
    )
    alpaca_data_url: str = Field(
        default="https://data.alpaca.markets",
        validation_alias="ALPACA_DATA_URL",
    )
    allowed_symbols_csv: str = Field(
        default=DEFAULT_ALLOWED_SYMBOLS_CSV,
        validation_alias="ALLOWED_SYMBOLS",
    )
    restricted_symbols_csv: str = Field(
        default=DEFAULT_RESTRICTED_SYMBOLS_CSV,
        validation_alias="RESTRICTED_SYMBOLS",
    )

    # Risk-Profile Price Collars & Bounds (D-2, F-09a, F-11)
    max_order_notional_usd: float = Field(
        default=5000.0,
        validation_alias="MAX_ORDER_NOTIONAL_USD",
    )
    conservative_max_order_usd: float = Field(
        default=1000.0,
        validation_alias="CONSERVATIVE_MAX_ORDER_USD",
    )
    moderate_max_order_usd: float = Field(
        default=2500.0,
        validation_alias="MODERATE_MAX_ORDER_USD",
    )
    aggressive_max_order_usd: float = Field(
        default=5000.0,
        validation_alias="AGGRESSIVE_MAX_ORDER_USD",
    )
    refer_cap_ratio: float = Field(
        default=0.80,
        validation_alias="REFER_CAP_RATIO",
    )
    limit_price_collar_pct: float = Field(
        default=5.0,
        validation_alias="LIMIT_PRICE_COLLAR_PCT",
    )
    conservative_limit_collar_pct: float = Field(
        default=3.0,
        validation_alias="CONSERVATIVE_LIMIT_COLLAR_PCT",
    )
    default_max_trades_per_day: int = Field(
        default=5,
        validation_alias="DEFAULT_MAX_TRADES_PER_DAY",
    )
    quote_max_age_seconds: int = Field(
        default=60,
        validation_alias="QUOTE_MAX_AGE_SECONDS",
    )

    # Approval TTL (D-3, F-01)
    approval_ttl_seconds: int = Field(
        default=300,
        validation_alias="APPROVAL_TTL_SECONDS",
    )

    # Public Demo Fair-Use & Model Spend Caps (F-02, F-12, D-6)
    max_turns_per_10_min: int = Field(
        default=20,
        validation_alias="MAX_TURNS_PER_10_MIN",
    )
    max_orders_per_session: int = Field(
        default=10,
        validation_alias="MAX_ORDERS_PER_SESSION",
    )
    daily_agent_spend_cap_usd: float = Field(
        default=5.0,
        validation_alias="DAILY_AGENT_SPEND_CAP_USD",
    )
    estimated_cost_per_call_usd: float = Field(
        default=0.02,
        validation_alias="ESTIMATED_COST_PER_CALL_USD",
    )

    # Kill-Switch Auto-Halt Thresholds (D-4, F-03)
    autohalt_control_blocks_10m: int = Field(
        default=3,
        validation_alias="AUTOHALT_CONTROL_BLOCKS_10M",
    )
    autohalt_prompt_hits_10m: int = Field(
        default=2,
        validation_alias="AUTOHALT_PROMPT_HITS_10M",
    )
    autohalt_broker_rejects_10m: int = Field(
        default=2,
        validation_alias="AUTOHALT_BROKER_REJECTS_10M",
    )
    autohalt_daily_notional_usd: float = Field(
        default=25000.0,
        validation_alias="AUTOHALT_DAILY_NOTIONAL_USD",
    )

    # Kill-Switch Demo Sandbox TTL & Guided Scenarios (F-03, F-05)
    kill_switch_ttl_seconds: int = Field(
        default=900,
        validation_alias="KILL_SWITCH_TTL_SECONDS",
    )
    enable_stretch_scenario_7: bool = Field(
        default=False,
        validation_alias="ENABLE_STRETCH_SCENARIO_7",
    )

    # Model Routing (F-12, D-6)
    adk_model: str = Field(
        default="openrouter/openai/gpt-4.1",
        validation_alias="ADK_MODEL",
    )
    adk_model_pinned_version: str = Field(
        default="gpt-4.1-2025-04-14",
        validation_alias="ADK_MODEL_PINNED_VERSION",
    )

    @property
    def is_inprocess_mode(self) -> bool:
        return self.keystone_mode.strip().lower() == "inprocess"

    @property
    def is_paper_only(self) -> bool:
        flag_ok = self.alpaca_paper_trade.strip().lower() == "true"
        api_url = (
            os.getenv("ALPACA_API_BASE_URL", "")
            or os.getenv("APCA_API_BASE_URL", "")
            or self.alpaca_paper_base_url
        ).strip().lower()
        url_ok = not ("alpaca.markets" in api_url and "paper-api" not in api_url)
        return flag_ok and url_ok

    @property
    def allowed_symbols(self) -> set[str]:
        raw = self.allowed_symbols_csv.strip()
        if raw == "*":
            return set()
        return {s.strip().upper() for s in raw.split(",") if s.strip()}

    @property
    def restricted_symbols(self) -> set[str]:
        return {s.strip().upper() for s in self.restricted_symbols_csv.split(",") if s.strip()}

    def tier_caps(self) -> dict[str, float]:
        ceiling = float(self.max_order_notional_usd)
        return {
            "conservative": min(ceiling, float(self.conservative_max_order_usd)),
            "moderate": min(ceiling, float(self.moderate_max_order_usd)),
            "aggressive": min(ceiling, float(self.aggressive_max_order_usd)),
        }

    def profile_collar(self, risk_tolerance: str = "moderate") -> dict[str, Any]:
        caps = self.tier_caps()
        norm = (risk_tolerance or "moderate").strip().lower()
        if norm not in caps:
            norm = "moderate"
        limit_pct = (
            float(self.conservative_limit_collar_pct)
            if norm == "conservative"
            else float(self.limit_price_collar_pct)
        )
        return {
            "risk_tolerance": norm,
            "profile_cap_usd": caps[norm],
            "platform_max_usd": float(self.max_order_notional_usd),
            "refer_threshold_usd": round(caps[norm] * float(self.refer_cap_ratio), 2),
            "limit_collar_pct": limit_pct,
            "all_tier_caps": caps,
            "policy_version": self.policy_version,
        }


def get_settings() -> KeystoneSettings:
    """Instantiate fresh `KeystoneSettings` from current environment variables."""
    return KeystoneSettings()
