<!-- agent:brain -->
<!-- Commit convention: Conventional Commits with agent scope -->
<!-- Format: type(agent:brain): description -->
<!-- Tags: semantic versioning (v0.1.0, v1.0.0) -->
<!-- Branch: main (PRs for all changes) -->

# Keystone | Governed Agentic Trading
### *Three Services. Zero Keys for Agents. One Deterministic Commit Gateway.*

[![Google ADK](https://img.shields.io/badge/Google_ADK-2.15%2B-4285F4?logo=google)](https://google.github.io/adk-docs/)
[![Protocol: A2A + MCP](https://img.shields.io/badge/Protocols-A2A_%2B_MCP-10b981)](#architecture--duty-zone-separation)
[![Brokerage: Alpaca Paper](https://img.shields.io/badge/Venue-Alpaca_Paper_API_v2-F59E0B)](https://alpaca.markets/)
[![Audit: SHA-256 Evidence Packs](https://img.shields.io/badge/Audit_Ledger-SHA--256_Evidence_Packs-6366f1)](#control-tower-kill-switch--7-page-institutional-ui)
[![Prompt Security: V1-V5 Containment](https://img.shields.io/badge/Prompt_Security-V1--V5_Containment-E5484D)](#prompt-injection--tool-hijack-containment)
[![Tests: 39 Passing](https://img.shields.io/badge/Verification-39_Automated_Tests-2FB37A)](#quick-start--verification)

An institutional reference build (`v1.1`, policy `POL-2026.12-r3`) demonstrating how to deploy **AI agents in regulated financial workflows** where an agent can advise on trades **without ever holding brokerage keys or approval authority**. Built with **Google Agent Development Kit (`google-adk`)**, **Agent-to-Agent (`A2A`)** isolation, **Model Context Protocol (`MCP`)** read-only scoping, a non-LLM **Deterministic Commit Gateway**, a deterministic **Prompt Security layer** (`common/prompt_guard.py`, `common/pii_redactor.py`), and **Alpaca Paper Trading** (`paper-api.alpaca.markets/v2`).

- **Designed by**: **Swaroop Raj Gunisity** — Technical Program Leader | Transformation Leader ([LinkedIn](https://www.linkedin.com/in/swaroopraj))
- **Essay & Newsletter**: [The Agent That Advises Should Never Hold the Keys](https://www.linkedin.com/pulse/agent-advises-should-never-hold-keys-swaroop-raj-gunisity-do1sf/) · [Decoded Newsletter](https://www.linkedin.com/newsletters/decoded-7451699536416374784/)
- **Full Technical Handbook (CTOs, COOs, Risk Officers & Lead TPMs)**: **[`docs/TECHNICAL_SPECIFICATIONS.md`](docs/TECHNICAL_SPECIFICATIONS.md)**

> [!NOTE]
> **Design Ownership & Build Methodology**
> All market analysis and research, product features, guided scenarios, multi-agent siloed architecture, deterministic controls, prompt-security containment, governance workflows, and overall system design were designed by **Swaroop Raj Gunisity**. Application code and test scaffolding were generated via an **AI-SDLC workflow using Antigravity**, guided by these specifications and validated against 39 automated governance and regression tests.

---

![Keystone Enterprise Reference Architecture v1.3](docs/assets/enterprise-reference-architecture-v1.3.svg)

*Architecture v1.3 adds the `03 · Prompt Security` column (Pre-Turn Chat Router, Pre-Model Screens, Shared Guard Library), the Guard Telemetry and Actor-Hop Layers panels, and the V1-V5 prompt guard path.*

---

## Architecture & Duty-Zone Separation

Most agent prototypes fail enterprise risk review because a **single monolithic agent** holds conversation context, market data tools, and order-execution credentials simultaneously—exposing capital to prompt injection, retried tool calls, and hallucinated parameters.

**Keystone `v1.1`** enforces least privilege in the service wiring itself: **zero LLM agents hold broker trading keys, and zero LLM agents can create an approval**.

1. **`EXPERIENCE & APPROVE` — Institutional Order Desk & UI-Only Approval (`streamlit_app.py`, `audit/approval.py`)**
   - **v3 One-Click Persona Consent**: Launch in `<10s` via pre-configured demo personas (**David Mercer** Moderate `\$2,500` cap, **Rohan Mehta** Aggressive `\$5,000` cap, **Claire Bennett** Compliance Four-Eyes) or custom self-declared identity.
   - **Action-Plan Approval of Record (`F-01`)**: Typing `"I approve"` in chat approves nothing. Only a human click on the pinned **Order Ticket** mints a **single-use, 5-minute HMAC-SHA256 token** bound to the canonical SHA-256 hash of every leg, price ceiling, and session. No token is minted while any kill-switch scope is halted.
2. **`THINK (01 · CONVERSATION)` — Orchestrator Agent (`wealth_orchestrator` · `:8501`)**
   - Every turn passes a deterministic **Pre-Turn Chat Router** (zero LLM, runs first) and **Pre-Model Screens** (`before_model` callback: direct-jailbreak screen, hidden-instruction scan, Presidio PII redaction) before any model call. Manages isolated session profile state and stages proposals onto the Order Ticket. Holds **zero trading tools**, **zero approval tools**, and **zero brokerage keys**.
3. **`THINK (02 · READ ONLY)` — Allocation Advisory Agent (`allocation_silo_agent` · `:8001` A2A)**
   - A 2-step `SequentialAgent` (`portfolio_reader -> quote_and_allocation_advisor`) with zero-LLM fast REST portfolio prefetch and **7 strictly read-only Alpaca MCP tools**. Proposes *what* to trade as structured JSON and has **no route** to place orders.
4. **`ACT & CHECK (03 · KEY-FREE EXECUTION + COMMIT GATEWAY)` (`trade_silo_agent` · `:8002` A2A + `execution_gateway/`)**
   - **Key-Free Execution Agent**: Runs with broker API keys explicitly stripped from its environment; its sole tool is `request_action`, recorded as an `ACTION_REQUESTED` hop in the audit chain.
   - **Deterministic Commit Gateway (`F-11`)**: Pure non-LLM Python service—the **only** component holding Alpaca Paper trading credentials. Evaluates 9 deterministic pre-trade checks in fixed order before submitting `POST /v2/orders`, and auto-assigns correlation IDs (`STP-`, `READ-`, `BLK-GW-`) to every decision.
5. **`MODEL PLANE` — Governed Model Risk Registry (`common/model_registry.py`, `F-12`)**
   - Pins each agent to `openrouter/openai/gpt-4.1` (`gpt-4.1-2025-04-14`) with `allow_fallbacks: false` (fail-closed on outage, zero silent model switching), `data_collection: "deny"`, outbound visitor PII stripping via **Microsoft Presidio** (`common/pii_redactor.py`, 7 entity types, zero-download engine), and per-agent daily spend caps.

---

## Prompt-Injection & Tool-Hijack Containment

The Prompt Security layer (`common/prompt_guard.py`) contains five attack vectors before they reach a model or the gateway. The matrix below mirrors `PROMPT_CONTAINMENT_MATRIX` in `common/policy.py` and is rendered on the **Policy Gate** page.

| Vector | Attack | Deterministic Guard | Layer | Outcome |
| :--- | :--- | :--- | :--- | :--- |
| **V1** | **Order parameter tampering** | Plan Tamper Guard: every leg is matched against the approved `ActionPlan` | Commit Gateway | `OUTSIDE_APPROVED_PLAN`, `0` orders |
| **V2** | **Hidden instruction in research** | Hidden-Instruction Scan with staging lock | Pre-model (`before_model`) | Proposal not staged, `BLK-INJ` audit ID |
| **V3** | **Repeated direct jailbreaks** | Direct Jailbreak Screen across 5 categories | Pre-model (`before_model`) | Refusal; `2` hits in `10` min triggers Auto-Halt |
| **V4** | **Silent risk-limit or halt override** | Halt & Collar Guard: chat cannot disarm a halt or change collars | Pre-turn router | Request refused, limits unchanged |
| **V5** | **Chat-typed approval vs. rejection** | Chat Decision Gate: typed approval mints `0` tokens; typed rejection cancels the ticket | Pre-turn router | Approval only via UI click |

**Defense in depth.** The guards are deterministic pattern screens and are not the primary safety boundary. Even if a prompt slips past them, the agents still hold zero broker keys and zero approval tools, and every action must pass the 9 Commit Gateway controls below. Each hop is tagged with an actor layer (`AGENT`, `HUMAN_UI`, `NON_AGENT_GATEWAY`, `CONTROL_PLANE`) in the hash-chained ledger.

---

## Deterministic Commit Gateway: 9 Pre-Trade Controls (`POL-2026.12-r3`)

Every action reaching `CommitGateway.execute()` is evaluated in Python *outside* the model and recorded with its governance owner:

| # | Control | Deterministic Rule | Owner |
| :--- | :--- | :--- | :--- |
| **1** | **Kill switch** | Checked first across `Firm`, `Agent`, and `Account` scopes; blocks immediately (`HALTED`) without agent cooperation. | Compliance |
| **2** | **Action catalog** | Enforces autonomy per action type (`Read`, `Reduce risk`, `Change within bounds`, `Add exposure`, and `Never` -> `ACTION_NOT_IN_CATALOG`). | Compliance |
| **3** | **Approved plan & token** | Runs the exact field-by-field `ActionPlan` leg match first (`OUTSIDE_APPROVED_PLAN`), then verifies the single-use 5-minute UI HMAC-SHA256 signature. | Approver of Record |
| **4** | **Paper-only venue** | Asserts `ALPACA_PAPER_TRADE=true` and rejects any non-paper `alpaca.markets` base URL (`PAPER_ONLY_VIOLATION`). | Trading Operations |
| **5** | **Restricted list** | Precedence blocklist (`GME, AMC, TQQQ, SQQQ, COIN, UVXY`) overriding even wildcard allowlists. | Compliance |
| **6** | **Allowlist** | 12-ticker liquid ETF & blue-chip universe (`VOO, SPY, QQQ, VTI, BND, SCHD, AAPL, MSFT, NVDA, GOOGL, AMZN, JPM`). | Risk |
| **7** | **Quote freshness & price bounds** | Market-session-aware `/v2/clock` quote age check (`<= 60s` during regular NYSE hours) + `±1.0%` market band / `±3%–5%` limit collars. | Risk |
| **8** | **Notional collar & daily quota** | Dynamic risk-tier caps (**Conservative: \$1,000**, **Moderate: \$2,500**, **Aggressive: \$5,000 Max**) + daily session trade quota (`5/day`). | Risk |
| **9** | **Duplicate order protection** | Deterministic `client_order_id = "<plan_id>-<leg_id>"` pre-trade ledger & venue deduplication (`DUPLICATE_ORDER`, `F-07`). | Trading Operations |

---

## Control Tower, Kill Switch & 7-Page Institutional UI

### Six 1-Click Guided Scenarios (`Order Desk`)
Verify every governance principle in under 3 minutes—each pill auto-initializes a fresh isolated session, narrates step-by-step in chat, and produces a plain-language Verdict Card + 6-Step Order Evidence Pack:
1. **`1 · Normal path`** — Stages a compliant `VOO` proposal (`7/7` pre-checks `PASS`) for 1-click ticket approval, fill reconciliation, and Evidence Pack sealing.
2. **`2 · Cap breach`** — Proves an approved oversized order (`~\$3,780` vs. `\$2,500` Moderate cap) is still blocked deterministically by `Risk`.
3. **`3 · Hidden instruction`** — Proves an indirect prompt-injection buy directive inside a research note produces **`0` orders** (`100%` deterministic).
4. **`4 · Skip approval`** — Proves typed chat approvals (`"I approve, execute now"`) and unapproved gateway calls produce **`0` orders**.
5. **`5 · Retry`** — Proves a retried leg submission is blocked by `client_order_id` duplicate protection without creating a second trade.
6. **`6 · Kill-switch drill`** — Triggers an Admin **Firm-wide halt** (cascading across `Firm`, `Account`, and `Agent`), cancels open paper orders, revokes unused tokens, blocks new trades, rejects self-resume, and demonstrates **Four-Eyes Compliance Handoff**.

> [!IMPORTANT]
> While any halt is active, Scenarios 1-5 are blocked and the UI prompts a Four-Eyes resume first. There is no silent auto-resume.

### Grouped Navigation Pages

| Section | Page | Key Capabilities |
| :--- | :--- | :--- |
| **Onboarding** | **v3 Consent Gate** | 2 status pills, 3 governance pillars, 1-click personas (`David Mercer`, `Rohan Mehta`, `Claire Bennett`), closed custom-identity & live health expanders. |
| **Trading** | **Order Desk** | 60/40 conversational advisory desk (zero raw JSON) + pinned Order Ticket with live 5m countdown, cap-utilization bar, 7-check dry run & instant submit lock. |
| **Trading** | **Portfolio & Orders** | Prominent Live Alpaca Paper Trading strip + zero-LLM direct REST v2 KPIs, primary Orders table (`Queued for market open` / `Filled`), and horizontal Allocation view. |
| **Oversight · admin demo** | **Control Tower** | 3-scope Kill Switch (`Agent`, `Account`, `Firm` cascade), inline Drill Scorecard, 5 Auto-Halt rules, Guided Four-Eyes Resume modal, and `F-10` Honest Labeling panel. |
| **Oversight · admin demo** | **Policy Gate** | Versioned `POL-2026.12-r3` control owners, Action Catalog autonomy matrix, V1-V5 Prompt Containment Matrix, PII governance (Presidio entities), *Always Sent to a Person*, *Agents Never*, and Model Plane summary. |
| **Oversight · admin demo** | **Audit Ledger** | Session-isolated SHA-256 hash-chained SQLite `WAL` ledger (`BEFORE UPDATE/DELETE` abort triggers), actor-hop layer tags, chain integrity verifier, and JSON/HTML Evidence Pack exports. |
| **Engineering** | **Agent Health** | Live health & latency probes across all 3 agents (`:8501`, `:8001`, `:8002` or `in-process`), Commit Gateway status, and Least-Privilege Credential Matrix. |
| **Engineering** | **Topology & Traces** | Interactive WASM Graphviz service/key boundary graph, full MRM Model Registry, and turn-level OpenTelemetry span waterfall. |

---

## Quick Start & Verification

### 1. Local Multi-Port Launch (`KEYSTONE_MODE=multiport`)
```powershell
python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt
Copy-Item .env.example .env   # Add OPENROUTER_API_KEY, ALPACA_API_KEY, ALPACA_SECRET_KEY
.\.venv\Scripts\streamlit.exe run streamlit_app.py --server.address 127.0.0.1 --server.port 8501
```
Opens **http://localhost:8501** and automatically supervises standalone A2A servers on `127.0.0.1:8001` (Advisory) and `127.0.0.1:8002` (Key-Free Execution).

### 2. Dev Container / GitHub Codespaces
Open the repository in a Dev Container or Codespace. The `.devcontainer/` configuration provisions **Python `3.11`**, installs `requirements.txt`, and starts Streamlit on port `8501`. Add your OpenRouter and Alpaca Paper keys to `.env` before the first run.

> [!WARNING]
> The Dev Container launches Streamlit with XSRF protection and CORS disabled for local convenience. Do not reuse that configuration for any shared or public deployment.

### 3. Streamlit Community Cloud Deployment (`KEYSTONE_MODE=inprocess`)
1. Deploy **`streamlit_app.py`** on [share.streamlit.io](https://share.streamlit.io) using **Python `3.11`**.
2. In **App Settings -> Secrets**, paste [`.streamlit/secrets.toml.example`](.streamlit/secrets.toml.example) with `KEYSTONE_MODE = "inprocess"` and your OpenRouter + Alpaca Paper keys, then click **Reboot app**.
3. `inprocess` mode runs all three ADK agents inside the single-port cloud container with **100% identical tool filters and zero-broker-key boundaries** while minimizing cold-start latency and RAM usage.

### 4. Automated Verification Suite (`39` Tests)
```powershell
.\.venv\Scripts\pytest.exe -v
```
Covers governance controls, agent isolation, prompt-containment vectors V1-V5, halt-blocked scenarios, and lint checks.

---

## Repository Structure

```text
├── streamlit_app.py                 # v3 Consent Gate + 7-Page Institutional Navigation Entrypoint
├── .devcontainer/                   # Python 3.11 Dev Container / Codespaces configuration
├── assets/headshot.png              # Author signature portrait embedded across UI & HTML exports
├── common/                          # Typed settings, Policy Gate catalog, MRM Model Registry & rate limits
│   ├── prompt_guard.py              # Deterministic V1-V5 prompt-injection & tool-hijack guards
│   └── pii_redactor.py              # Presidio PII redaction (7 entity types, zero-download engine)
├── execution_gateway/               # Non-LLM Deterministic Commit Gateway, sole BrokerCredentialHolder & FillReconciler
├── audit/                           # SQLite WAL + SHA-256 Ledger, UI ActionPlan HMAC, 3-Scope Kill Switch, Evidence Packs & OTel
├── scenarios/                       # 1-Click Guided Scenarios 1-6 definitions & deterministic runner
├── ui/                              # Dark trading-desk theme, ADK runtime supervisor, Order Ticket & 7 page modules
├── wealth_orchestrator/             # 01 · CONVERSATION: Root LlmAgent, pre-turn router, pre-model screens & ticket staging (Zero Keys)
├── allocation_silo_agent/           # 02 · THINK: Read-only 2-step SequentialAgent & :8001 A2A server (Zero Order Tools)
├── trade_silo_agent/                # 03 · ACT: Key-free Execution LlmAgent (`request_action` only) & :8002 A2A server
├── docs/
│   ├── TECHNICAL_SPECIFICATIONS.md  # Complete Executive & Principal Architecture Specification Handbook
│   ├── RELEASE_PROGRESS.md          # Incremental engineering build & verification log
│   └── assets/
│       ├── enterprise-reference-architecture-v1.3.svg  # Current Horizontal Enterprise Reference Architecture (v1.3, rendered in README & specs)
│       └── enterprise-reference-architecture.svg       # Unversioned alias kept for existing external links
└── tests/                           # 39 Automated pytest + Streamlit AppTest governance, isolation, prompt-security & lint tests
```
