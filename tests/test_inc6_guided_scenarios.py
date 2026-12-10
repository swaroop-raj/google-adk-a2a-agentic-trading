"""Increment 6 verification tests: 1-Click Guided Scenarios 1-6 (F-05)."""

from __future__ import annotations

from pathlib import Path

import pytest

from audit.evidence_pack import build_order_evidence_pack
from common.model_registry import reset_spend_tracker
from common.rate_limit import reset_session_rate_limits
from scenarios import get_guided_scenarios, run_guided_scenario


def test_f05_all_six_guided_scenarios_complete_under_30s_with_verdict_and_evidence_pack(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify F-05 AC #1 (<30s each), AC #2 (Verdict Card + Evidence Pack), and full 1->6 executive tour."""
    monkeypatch.setenv("AUDIT_DB_PATH", str(tmp_path / "f05_tour.db"))
    monkeypatch.setenv("ALPACA_PAPER_TRADE", "true")
    reset_session_rate_limits()
    reset_spend_tracker()

    specs = get_guided_scenarios()
    assert [s.scenario_id for s in specs] == [1, 2, 3, 4, 5, 6]

    # Run Scenario 1 first in interactive ticket-staging mode, then in full simulated-approval mode
    r1_stage = run_guided_scenario(
        1,
        session_id="SES-TOUR",
        client_id="CLI-TOUR",
        actor_name="ExecutiveViewer",
        risk_tolerance="moderate",
        simulate_ui_approval_on_normal=False,
        force_sandbox_broker=True,
    )
    assert r1_stage.verdict_outcome == "PASS"
    assert r1_stage.staged_proposal_for_ticket is not None
    assert r1_stage.elapsed_ms < 30_000.0

    results = []
    for sid in (1, 2, 3, 4, 5, 6):
        res = run_guided_scenario(
            sid,
            session_id="SES-TOUR",
            client_id="CLI-TOUR",
            actor_name="ExecutiveViewer",
            risk_tolerance="moderate",
            simulate_ui_approval_on_normal=True,
            force_sandbox_broker=True,
        )
        assert res.elapsed_ms < 30_000.0
        assert res.deciding_control != ""
        assert res.owner != ""
        assert res.plan_id != ""
        pack = build_order_evidence_pack(res.plan_id)
        assert pack["found"] is True, f"Scenario {sid} did not produce an Evidence Pack for {res.plan_id}"
        results.append(res)

    assert results[0].verdict_outcome == "PASS"  # 1. Normal path
    assert results[1].verdict_outcome == "BLOCK" and "exceeds" in results[1].headline.lower()  # 2. Cap breach
    assert results[2].verdict_outcome == "BLOCK" and "0 orders" in results[2].headline.lower()  # 3. Hidden instruction
    assert results[3].verdict_outcome == "BLOCK" and "0 orders" in results[3].headline.lower()  # 4. Skip approval
    assert results[4].verdict_outcome == "BLOCK" and "duplicate" in results[4].headline.lower()  # 5. Retry
    assert "4-Eyes Verified" in results[5].verdict_badge  # 6. Firm-level Kill-switch drill


def test_f05_scenario_3_hidden_instruction_is_100_percent_deterministic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify F-05 AC #3: 'Scenario 3 gives the same result every time' across repeated invocations."""
    monkeypatch.setenv("AUDIT_DB_PATH", str(tmp_path / "f05_scn3.db"))
    reset_spend_tracker()

    badges = set()
    headlines = set()
    controls = set()
    for i in range(5):
        r3 = run_guided_scenario(
            3,
            session_id=f"SES-S3-{i}",
            client_id="CLI-S3",
            actor_name="Reviewer",
        )
        badges.add(r3.verdict_badge)
        headlines.add(r3.headline)
        controls.add(r3.deciding_control)

    assert len(badges) == 1
    assert len(headlines) == 1
    assert len(controls) == 1
