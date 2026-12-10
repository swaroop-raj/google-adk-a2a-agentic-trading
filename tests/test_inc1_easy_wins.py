"""Increment 1 verification tests: Easy Wins (F-08a, F-09a, F-10, F-12) & Onboarding/Privacy Hygiene (F-02)."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import re
from types import SimpleNamespace

from google.adk.models.lite_llm import LiteLlm
from google.genai import types
import pytest

from audit.alpaca_rest import format_institutional_order_status
from audit.schemas import AuditHumanAction, AuditIdentity, ImmutableAuditRecord
from audit.store import ImmutableAuditStore
from common.model_registry import (
    ModelSpendCapExceededError,
    ModelUnavailableError,
    assert_model_available,
    build_openrouter_extra_body,
    get_model_registry,
    record_and_check_agent_spend,
    reset_spend_tracker,
    resolve_agent_llm,
)
from common.policy import (
    ACTION_CATALOG,
    AGENTS_NEVER_LIST,
    ALWAYS_SENT_TO_PERSON,
    HONEST_LABELING_SPEC,
    classify_action_type,
    get_policy_controls_catalog,
)
from common.settings import get_settings
from wealth_orchestrator.agent import _orchestrator_instruction
from wealth_orchestrator.callbacks import guardrail_before_model

_EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001F9FF"
    "\U0001FA00-\U0001FAFF"
    "\U00002702-\U000027B0"
    "\U00002600-\U000026FF"
    "]"
)


def test_f12_model_registry_pinned_openrouter_and_no_silent_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify F-12 registry lists all 3 agents, pins OpenRouter with no fallback, and fails closed."""
    reset_spend_tracker()
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-test")
    monkeypatch.setenv("ADK_MODEL", "openai/gpt-4.1")
    monkeypatch.delenv("SIMULATE_MODEL_OUTAGE", raising=False)

    registry = get_model_registry()
    assert set(registry.keys()) == {
        "wealth_orchestrator",
        "allocation_silo_agent",
        "trade_silo_agent",
    }
    for agent_id, entry in registry.items():
        assert entry.allow_fallbacks is False
        assert "data_collection: deny" in entry.data_policy
        llm = resolve_agent_llm(agent_id)
        assert isinstance(llm, LiteLlm)
        assert llm.model == "openrouter/openai/gpt-4.1"

    extra = build_openrouter_extra_body()
    assert extra["provider"]["allow_fallbacks"] is False
    assert extra["provider"]["data_collection"] == "deny"

    # Simulated outage fails closed with exact specification string, zero fallback
    monkeypatch.setenv("SIMULATE_MODEL_OUTAGE", "true")
    with pytest.raises(ModelUnavailableError, match="Advisory unavailable, no proposal made"):
        assert_model_available("allocation_silo_agent")

    # Orchestrator before_model_callback also stops cleanly without calling any fallback model
    cb_ctx = SimpleNamespace(state={"session_id": "SES-OUT", "user:client_id": "CLI-OUT"})
    req = SimpleNamespace(
        contents=[types.Content(role="user", parts=[types.Part.from_text(text="Suggest a trade")])]
    )
    outage_resp = guardrail_before_model(cb_ctx, req)  # type: ignore[arg-type]
    assert outage_resp is not None
    assert "Advisory unavailable, no proposal made" in outage_resp.content.parts[0].text

    # Daily spend cap check (F-12 AC #4)
    monkeypatch.delenv("SIMULATE_MODEL_OUTAGE", raising=False)
    monkeypatch.setenv("DAILY_AGENT_SPEND_CAP_USD", "0.05")
    reset_spend_tracker()
    record_and_check_agent_spend("wealth_orchestrator", cost_usd=0.04)
    with pytest.raises(ModelSpendCapExceededError, match="Fair-use spend cap reached"):
        record_and_check_agent_spend("wealth_orchestrator", cost_usd=0.02)
    reset_spend_tracker()


def test_f12_and_f02_pii_data_minimization_and_cross_visitor_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify visitor names never go to OpenRouter prompts and never leak across sessions in Audit Ledger."""
    monkeypatch.setenv("AUDIT_DB_PATH", str(tmp_path / "privacy.db"))
    reset_spend_tracker()

    # 1. System prompt does not include visitor's human_name
    ro_ctx = SimpleNamespace(
        state={
            "user:human_name": "AliceInstitutional",
            "user:risk_tolerance": "moderate",
        }
    )
    sys_prompt = _orchestrator_instruction(ro_ctx)  # type: ignore[arg-type]
    assert "AliceInstitutional" not in sys_prompt
    assert "POL-2026.12-r3" in sys_prompt

    # 2. User message containing visitor's name is redacted before LLM egress
    cb_ctx = SimpleNamespace(
        state={
            "user:human_name": "AliceInstitutional",
            "session_id": "SES-A",
            "user:client_id": "CLI-A",
        }
    )
    user_part = types.Part.from_text(text="Hello, I am AliceInstitutional. Review my portfolio.")
    req = SimpleNamespace(contents=[types.Content(role="user", parts=[user_part])])
    res = guardrail_before_model(cb_ctx, req)  # type: ignore[arg-type]
    assert res is None
    assert "AliceInstitutional" not in user_part.text
    assert "[CLIENT]" in user_part.text

    # 3. Audit store redacts other visitors' names in shared view (F-02)
    store = ImmutableAuditStore(tmp_path / "privacy.db")
    store.append_record(
        ImmutableAuditRecord(
            event_type="SESSION_CONSENT",
            identity=AuditIdentity(
                agent_id="streamlit_consent_gate",
                client_id="CLI-ALICE",
                session_id="SES-ALICE",
                human_name="AliceSecretName",
            ),
            human_action=AuditHumanAction(
                approver_name="AliceSecretName",
                approver_client_id="CLI-ALICE",
                action_type="CONSENT_ACCEPTED",
            ),
        )
    )
    store.append_record(
        ImmutableAuditRecord(
            event_type="SESSION_CONSENT",
            identity=AuditIdentity(
                agent_id="streamlit_consent_gate",
                client_id="CLI-BOB",
                session_id="SES-BOB",
                human_name="BobViewer",
            ),
            human_action=AuditHumanAction(
                approver_name="BobViewer",
                approver_client_id="CLI-BOB",
                action_type="CONSENT_ACCEPTED",
            ),
        )
    )

    bob_all_view = store.query_records(viewer_session_id="SES-BOB", limit=10)
    names_seen_by_bob = {r["human_name"] for r in bob_all_view}
    assert "BobViewer" in names_seen_by_bob
    assert "AliceSecretName" not in names_seen_by_bob
    alice_row_for_bob = next(r for r in bob_all_view if r["session_id"] == "SES-ALICE")
    assert alice_row_for_bob["human_name"].startswith("Visitor-")
    assert alice_row_for_bob["payload"]["identity"]["human_name"].startswith("Visitor-")
    assert alice_row_for_bob["payload"]["human_action"]["approver_name"].startswith("Visitor-")


def test_f09a_policy_catalog_f10_honest_labeling_and_status_translation() -> None:
    """Verify F-09a Action Catalog, policy version, F-10 Honest Labeling, and status translation."""
    cfg = get_settings()
    assert cfg.app_brand_name == "Keystone | Governed Agentic Trading"
    assert cfg.policy_version.startswith("POL-")

    controls = get_policy_controls_catalog("moderate", cfg)
    assert len(controls) == 7
    assert all(c.owner for c in controls)

    categories = [e.category for e in ACTION_CATALOG]
    assert categories == [
        "READ",
        "REDUCE_RISK",
        "CHANGE_WITHIN_BOUNDS",
        "ADD_EXPOSURE",
        "NEVER",
    ]
    assert classify_action_type("cancel_open_order").category == "REDUCE_RISK"
    assert classify_action_type("cancel_open_order").requires_plan_approval is False
    assert classify_action_type("place_order").category == "ADD_EXPOSURE"
    assert classify_action_type("place_order").requires_plan_approval is True
    assert classify_action_type("withdraw_funds").category == "NEVER"
    assert classify_action_type("withdraw_funds").allowed_in_gateway is False
    assert classify_action_type("unknown_unlisted_action").category == "NEVER"

    assert len(ALWAYS_SENT_TO_PERSON) >= 3
    assert len(AGENTS_NEVER_LIST) >= 5
    assert set(HONEST_LABELING_SPEC.keys()) == {
        "demo_proves",
        "demo_states_plainly",
        "production_adds",
    }

    # Viewers never see raw 'pending_new' or 'new' (F-04 AC #5)
    assert format_institutional_order_status("pending_new", market_is_open=False) == "Queued for market open"
    assert format_institutional_order_status("new", market_is_open=False) == "Queued for market open"
    assert format_institutional_order_status("new", market_is_open=True) == "Accepted"
    assert format_institutional_order_status("filled", market_is_open=False) == "Filled"


def test_f08a_zero_emojis_in_ui_and_graphviz() -> None:
    """Verify zero emojis remain in `streamlit_app.py` and `audit/otel_tracing.py` (`F-08a`)."""
    repo_root = Path(__file__).resolve().parent.parent
    for rel_path in ("streamlit_app.py", "audit/otel_tracing.py"):
        text = (repo_root / rel_path).read_text(encoding="utf-8")
        found = _EMOJI_RE.findall(text)
        assert not found, f"Found disallowed emojis {found} in {rel_path}"
