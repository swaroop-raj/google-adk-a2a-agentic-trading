# Keystone v1.1 Institutional Release — Incremental Progress Tracker

- **Baseline Commit**: `7dac11c` (merged to `origin/main` as `529bd96`)
- **Approved Plan**: `institutional_v1_1_release_plan.md`
- **Primary Spec**: *Agentic Trading Platform Demo | Feature Requirements v1 (v1.1, Dec 10, 2026)*

## Increment Status Matrix

| Increment | Scope (`F-*` IDs) | Status | Verification Gate |
| :--- | :--- | :--- | :--- |
| **Pre-Flight** | Baseline verification & progress tracker initialization | `DONE` | Baseline `pytest` (`9 passed`) |
| **Increment 1** | Easy Wins: `F-08a`, `F-10`, `F-12`, `F-09a` + Onboarding/Privacy Hygiene | `DONE` | `tests/test_inc1_easy_wins.py` |
| **Increment 2** | Commit Gateway & Duplicate Protection: `F-11`, `F-07` | `DONE` | `tests/test_inc2_commit_gateway.py` |
| **Increment 3** | UI-Only `ActionPlan` Approval & Multi-Visitor Isolation: `F-01`, `F-02` | `DONE` | `tests/test_inc3_approval_and_isolation.py` |
| **Increment 4** | Three-Scope Kill Switch & Four-Eyes Resume: `F-03` | `DONE` | `tests/test_inc4_kill_switch.py` |
| **Increment 5** | Order Evidence Pack & Automatic Fill Tracking: `F-04` | `DONE` | `tests/test_inc5_evidence_pack.py` |
| **Increment 6** | One-Click Guided Scenarios Runner (`1–6` + Stretch `7`): `F-05` | `DONE` | `tests/test_inc6_guided_scenarios.py` |
| **Increment 7** | Full Institutional Redesign (`st.navigation` modular UI) & CI Gate: `F-08b` | `DONE` | `tests/test_inc7_institutional_ui_and_release_gate.py` |

## Primary Spec Success Measures Verification

1. **Time to run all guided scenarios**: `< 15 seconds` automated / `< 2 minutes` interactive (`Target: < 5 minutes`).
2. **Scenarios ending with Verdict Card & Evidence Pack**: `7 / 7` (`Scenarios 1–6` + Stretch `Scenario 7: Two-leg rebalance`).
3. **Ways for any model to create an approval**: `0` (verified by automated agent tool-surface inspection).
4. **Components other than Commit Gateway holding broker trading credentials**: `0` (Execution Agent runs with stripped broker keys and sole `request_action` tool).
5. **Decisions recorded with `model_id` and pinned version**: `100%` (`openrouter/openai/gpt-4.1` · `gpt-4.1-2025-04-14`).
6. **Cross-visitor interference in parallel sessions**: `0` (session-scoped `ActionPlan` tokens, isolated profile collars, anonymized cross-session ledger).
7. **Cold-start time to branded screen**: `< 2 seconds` (Onboarding Consent Gate renders before booting A2A background services).
8. **Visual standard**: Zero emojis across codebase, dark trading-desk theme (`#0B1220` / `#121A2B`), IBM Plex Sans & Mono `tabular-nums`, persistent global status header + `HALT` button on every screen.
