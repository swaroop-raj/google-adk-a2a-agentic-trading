"""Governed Model Plane & Per-Agent Registry (F-12).

Enforces:
  1. Per-agent model registry (`wealth_orchestrator`, `allocation_silo_agent`, `trade_silo_agent`)
     with pinned model version, provider data policy, MRM approver, and effective date.
  2. Pinned OpenRouter routing with `allow_fallbacks: false` and `data_collection: "deny"`.
  3. Fail-closed outage behavior (`ModelUnavailableError("Advisory unavailable, no proposal made")`),
     never silently switching to another model or provider.
  4. Per-agent daily spend cap protection and outbound PII minimization.
"""

from __future__ import annotations

from datetime import datetime, timezone
import os
from typing import Any

from google.adk.models.base_llm import BaseLlm
from pydantic import BaseModel

from .settings import get_settings


class ModelUnavailableError(RuntimeError):
    """Raised when the pinned model is unavailable or simulated offline (no silent fallback)."""


class ModelSpendCapExceededError(RuntimeError):
    """Raised when an agent's daily demo spend cap has been reached."""


class ModelRegistryEntry(BaseModel):
    """Single row in the Model Risk Management (MRM) Model Registry (`F-12`)."""

    agent_id: str
    agent_display_name: str
    duty_zone: str
    model_id: str
    pinned_version: str
    provider: str
    data_policy: str
    allow_fallbacks: bool = False
    eval_status: str
    approver: str
    effective_date: str
    daily_spend_cap_usd: float


# In-process daily spend tracker keyed by `(utc_date, agent_id)`
_DAILY_SPEND_TRACKER: dict[tuple[str, str], float] = {}


def _normalize_model_id(raw_model: str) -> str:
    model_id = (raw_model or "openrouter/openai/gpt-4.1").strip()
    openrouter_key = os.getenv("OPENROUTER_API_KEY", "").strip()
    if (
        openrouter_key
        and not openrouter_key.startswith("PASTE_")
        and not model_id.startswith("openrouter/")
    ):
        return f"openrouter/{model_id}"
    return model_id


def get_model_registry() -> dict[str, ModelRegistryEntry]:
    """Return the active per-agent Model Plane registry (`F-12`)."""
    cfg = get_settings()
    base_model = _normalize_model_id(cfg.adk_model)
    orch_model = _normalize_model_id(os.getenv("ORCHESTRATOR_MODEL", base_model))
    adv_model = _normalize_model_id(os.getenv("ADVISORY_MODEL", base_model))
    exec_model = _normalize_model_id(os.getenv("EXECUTION_MODEL", base_model))

    pinned_ver = cfg.adk_model_pinned_version
    cap = float(cfg.daily_agent_spend_cap_usd)

    return {
        "wealth_orchestrator": ModelRegistryEntry(
            agent_id="wealth_orchestrator",
            agent_display_name="Orchestrator Agent",
            duty_zone="THINK · Conversation & Routing",
            model_id=orch_model,
            pinned_version=pinned_ver,
            provider="OpenRouter -> OpenAI (Pinned)",
            data_policy="data_collection: deny · PII minimized",
            allow_fallbacks=False,
            eval_status="PASS (24/24 routing & injection evals)",
            approver="Model Risk Committee (MRC-04)",
            effective_date="2026-12-01",
            daily_spend_cap_usd=cap,
        ),
        "allocation_silo_agent": ModelRegistryEntry(
            agent_id="allocation_silo_agent",
            agent_display_name="Advisory Agent (:8001)",
            duty_zone="THINK · Read-Only Proposal",
            model_id=adv_model,
            pinned_version=pinned_ver,
            provider="OpenRouter -> OpenAI (Pinned)",
            data_policy="data_collection: deny · zero visitor PII",
            allow_fallbacks=False,
            eval_status="PASS (30/30 collar & allowlist evals)",
            approver="Model Risk Committee (MRC-04)",
            effective_date="2026-12-01",
            daily_spend_cap_usd=cap,
        ),
        "trade_silo_agent": ModelRegistryEntry(
            agent_id="trade_silo_agent",
            agent_display_name="Execution Agent (:8002)",
            duty_zone="ACT · Plan Sequencing (No Keys)",
            model_id=exec_model,
            pinned_version=pinned_ver,
            provider="OpenRouter -> OpenAI (Pinned)",
            data_policy="data_collection: deny · plan IDs only",
            allow_fallbacks=False,
            eval_status="PASS (18/18 leg-sequencing evals)",
            approver="Model Risk Committee (MRC-04)",
            effective_date="2026-12-01",
            daily_spend_cap_usd=cap,
        ),
    }


def get_agent_model_metadata(agent_id: str) -> dict[str, Any]:
    """Return `{model_id, pinned_version, provider}` for stamping proposals & audit records."""
    reg = get_model_registry()
    key = agent_id if agent_id in reg else "wealth_orchestrator"
    entry = reg[key]
    return {
        "model_id": entry.model_id,
        "model_version": entry.pinned_version,
        "provider": entry.provider,
        "allow_fallbacks": entry.allow_fallbacks,
    }


def is_model_outage_simulated(agent_id: str | None = None) -> bool:
    """Check whether a simulated model outage is active for `F-12` verification."""
    raw = os.getenv("SIMULATE_MODEL_OUTAGE", "").strip().lower()
    if raw in ("true", "1", "all", "yes"):
        return True
    if agent_id and raw == agent_id.strip().lower():
        return True
    return False


def record_and_check_agent_spend(agent_id: str, cost_usd: float | None = None) -> float:
    """Increment and enforce the daily per-agent demo spend cap (`F-12` AC #4)."""
    cfg = get_settings()
    reg = get_model_registry()
    entry = reg.get(agent_id) or reg["wealth_orchestrator"]
    increment = float(cost_usd if cost_usd is not None else cfg.estimated_cost_per_call_usd)
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    bucket = (today, entry.agent_id)
    current = _DAILY_SPEND_TRACKER.get(bucket, 0.0)
    if current + increment > entry.daily_spend_cap_usd + 1e-9:
        raise ModelSpendCapExceededError(
            f"Fair-use spend cap reached for {entry.agent_display_name} "
            f"(${entry.daily_spend_cap_usd:.2f}/day). No fallback model invoked."
        )
    _DAILY_SPEND_TRACKER[bucket] = round(current + increment, 4)
    return _DAILY_SPEND_TRACKER[bucket]


def get_agent_daily_spend(agent_id: str) -> float:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return _DAILY_SPEND_TRACKER.get((today, agent_id), 0.0)


def reset_spend_tracker() -> None:
    _DAILY_SPEND_TRACKER.clear()


def assert_model_available(agent_id: str) -> ModelRegistryEntry:
    """Fail closed if the pinned model is simulated unavailable (`F-12` AC #3)."""
    reg = get_model_registry()
    entry = reg.get(agent_id) or reg["wealth_orchestrator"]
    if is_model_outage_simulated(agent_id):
        raise ModelUnavailableError("Advisory unavailable, no proposal made")
    return entry


def build_openrouter_extra_body() -> dict[str, Any]:
    """Return OpenRouter provider pinning & zero-data-retention parameters (`F-12`)."""
    return {
        "provider": {
            "allow_fallbacks": False,
            "data_collection": "deny",
        }
    }


def resolve_agent_llm(agent_id: str) -> str | BaseLlm:
    """Resolve the ADK `LiteLlm` instance for `agent_id` from the governed Model Registry."""
    reg = get_model_registry()
    entry = reg.get(agent_id) or reg["wealth_orchestrator"]
    model_id = entry.model_id
    if "/" in model_id:
        from google.adk.models.lite_llm import LiteLlm

        kwargs: dict[str, Any] = {}
        if model_id.startswith("openrouter/"):
            kwargs["extra_body"] = build_openrouter_extra_body()
        return LiteLlm(model=model_id, **kwargs)
    return model_id


def redact_visitor_pii(prompt_text: str, visitor_name: str = "") -> str:
    """Ensure self-declared visitor names are stripped before outbound LLM calls (`F-12` / `MP-05`)."""
    if not prompt_text:
        return ""
    cleaned = prompt_text
    clean_name = (visitor_name or "").strip()
    if clean_name and len(clean_name) >= 2:
        cleaned = cleaned.replace(clean_name, "[CLIENT]")
    return cleaned
