"""Increment 7 & Final Release Gate Verification Suite (F-08b + All 9 Primary Spec Success Measures)."""

from __future__ import annotations

from pathlib import Path
import py_compile
import re

from ui.runtime import deduplicate_response_chunks, extract_clean_markdown_and_json

_EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001F9FF"
    "\U0001FA00-\U0001FAFF"
    "\U00002702-\U000027B0"
    "\U00002600-\U000026FF"
    "]"
)

_SECRET_LEAK_RE = re.compile(r"(sk-or-v1-[0-9a-fA-F]{20,}|PK[0-9A-Z]{18,})")


def test_f08b_all_modular_ui_and_core_files_compile_with_zero_emojis_and_zero_secrets() -> None:
    """Verify every Python module compiles cleanly, contains zero emojis, and leaks zero API keys."""
    repo_root = Path(__file__).resolve().parent.parent
    packages = (
        "common",
        "audit",
        "execution_gateway",
        "scenarios",
        "ui",
        "wealth_orchestrator",
        "allocation_silo_agent",
        "trade_silo_agent",
    )
    py_files = [repo_root / "streamlit_app.py"]
    for pkg in packages:
        py_files.extend((repo_root / pkg).rglob("*.py"))

    assert len(py_files) >= 25
    for path in py_files:
        py_compile.compile(str(path), doraise=True)
        content = path.read_text(encoding="utf-8")
        emojis = _EMOJI_RE.findall(content)
        assert not emojis, f"Disallowed emoji {emojis} found in {path.relative_to(repo_root)}"
        leaks = _SECRET_LEAK_RE.findall(content)
        assert not leaks, f"Potential hardcoded secret found in {path.relative_to(repo_root)}"


def test_f08b_grouped_navigation_structure_onboarding_and_chat_json_stripping() -> None:
    """Verify grouped `st.navigation` sections, affirmative onboarding defaults, and chat JSON stripping."""
    repo_root = Path(__file__).resolve().parent.parent
    app_src = (repo_root / "streamlit_app.py").read_text(encoding="utf-8")

    # 3 exact navigation groups and 6 exact institutional page titles (Primary Doc pp. 19-20)
    for required_token in (
        '"Trading"',
        '"Oversight · admin demo"',
        '"Engineering"',
        'title="Order Desk"',
        'title="Portfolio & Orders"',
        'title="Control Tower"',
        'title="Policy Gate"',
        'title="Audit Ledger"',
        'title="Topology & Traces"',
        'value=""',
        "value=False",
    ):
        assert required_token in app_src, f"Missing '{required_token}' in streamlit_app.py"

    # Order Desk never renders raw JSON inline or in a JSON expander (`F-08` AC #1)
    order_desk_src = (repo_root / "ui" / "pages" / "order_desk.py").read_text(encoding="utf-8")
    assert "st.json" not in order_desk_src
    assert 'Agent activity (tool calls, for engineers)' in order_desk_src

    raw = (
        "**Portfolio Snapshot**\n- Cash: $98,000\n\n"
        "Structured Trade Proposal:\n```json\n{\"symbol\": \"VOO\", \"side\": \"buy\", \"quantity\": 2}\n```"
    )
    clean_md, jsons = extract_clean_markdown_and_json(raw)
    assert "```" not in clean_md
    assert "Structured Trade Proposal" not in clean_md
    assert len(jsons) == 1 and jsons[0]["symbol"] == "VOO"

    deduped = deduplicate_response_chunks(
        [
            ("portfolio_reader", "Step 1 raw telemetry"),
            ("quote_and_allocation_advisor", "Clean synthesis.\n\nClean synthesis."),
        ]
    )
    assert deduped == "Clean synthesis."
