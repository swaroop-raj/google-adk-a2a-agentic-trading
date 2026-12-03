# Agentic Wealth Advisory & Guardrailed Execution
### *Three Services. Only One Can Trade. — Least privilege isn't a policy line. It's the wiring.*

[![Google ADK](https://img.shields.io/badge/Google_ADK-2.15%2B-4285F4?logo=google)](https://google.github.io/adk-docs/)
[![Protocol: A2A + MCP](https://img.shields.io/badge/Protocols-A2A_%2B_MCP-10b981)](#architecture-overview)
[![Brokerage: Alpaca Paper](https://img.shields.io/badge/Sandbox-Alpaca_Paper_API_v2-F59E0B)](https://alpaca.markets/)
[![Audit: SQLite WAL + SHA256](https://img.shields.io/badge/Audit_Ledger-Tamper--Evident_SHA--256-6366f1)](#control-tower--observability)

An executive reference architecture demonstrating how to deploy **autonomous AI agents in regulated financial workflows** without granting an LLM unguarded authority to move capital. Built with **Google Agent Development Kit (`google-adk`)**, **Agent-to-Agent (`A2A`)** service isolation, **Model Context Protocol (`MCP`)** tool scoping, and **Alpaca Paper Trading**.

> **Deep-Dive Blueprint (For CTOs, COOs, Technical Leaders & Lead TPMs):**  
> Read the full specification in **[`docs/TECHNICAL_SPECIFICATIONS.md`](docs/TECHNICAL_SPECIFICATIONS.md)**.

---

![Three services. Only one can trade. — Agentic Trading Architecture](docs/assets/architecture-diagram.jpg)

---

## Use Case & Core Thesis

Most agentic trading and enterprise operations prototypes fail enterprise risk review because a **single monolithic agent** holds conversation history, market research tools, and order-execution credentials simultaneously—exposing the system to prompt injection, hallucinated order sizes, and stale quotes.

This platform solves that problem structurally by wiring **least privilege directly into the service topology**:

1. **`00 · INPUT` — Client & Human-in-the-Loop UX (`streamlit_app.py`)**: Captures session consent, **`User Name`** (approver identity), and **Risk Profile**; renders clean executive summaries (with raw JSON collapsed into expandable cards), 1-click iterative review options, and an interactive **Approval Ticket** that mints an order-bound cryptographic token.
2. **`01 · CONVERSATION` — Wealth Orchestrator Agent (`wealth_orchestrator`)**: Runs a pre-model prompt-injection filter, manages client profile memory, and enforces a **Hard-Stop Approval Gate**. Holds **zero trading tools** and **zero brokerage credentials**.
3. **`02 · READ ONLY (THINK)` — Allocation Advisory Agent (`allocation_silo_agent` · `:8001` A2A)**: A 2-step `SequentialAgent` (`Portfolio Reader Agent` -> `Quote & Allocation Advisor Agent`) restricted to **7 read-only Alpaca MCP tools**. Outputs a structured JSON trade proposal and has **no route (`✗`)** to the Execution Agent.
4. **`03 · WRITE (CHECK + ACT)` — Trade Execution Agent (`trade_silo_agent` · `:8002` A2A)**: The **only** service permitted to submit paper orders—gated by **6 Deterministic Pre-Trade Controls** running in Python *outside* the LLM before any call reaches Alpaca.
5. **Swappable Model Layer (`LiteLlm`)**: Supports **OpenRouter (`openai/gpt-4.1`)** or **Google Gemini (`gemini-3.8-flash`)** interchangeably. Models hold **no credentials**.

---

## Deterministic Pre-Trade Gate (Code Outside the Model)

Every order reaching the Execution Agent (`:8002`) is evaluated against all six controls and logged as a 6-row `PASS`/`FAIL` scorecard:

| Control | Enforcement Summary |
| :--- | :--- |
| **1. Least-Privilege & Paper-Only** | Asserts `ALPACA_PAPER_TRADE=true` (`https://paper-api.alpaca.markets/v2`) and restricts `:8002` to 5 scoped quote/order tools (`close_all_positions`, options, and crypto stripped). |
| **2. Restricted List** | Precedence blocklist (`GME, AMC, TQQQ, SQQQ, COIN, UVXY`) evaluated before the allowlist. |
| **3. Executable Scope** | 12-ticker diversified ETF & blue-chip universe (`VOO, SPY, QQQ, VTI, BND, SCHD, AAPL, MSFT, NVDA, GOOGL, AMZN, JPM`). |
| **4. Dynamic Risk-Profile Price Collars** | Live market re-quote (MCP + Alpaca Market Data v2 fallback) enforcing variable caps by Risk Profile (**Conservative: \$1,000 / ±3%**, **Moderate: \$2,500 / ±5%**, **Aggressive: \$5,000 Max / ±5%**). |
| **5. Daily Trade Limits** | Enforces per-session daily trade quotas (`5` trades/day default) cross-verified against the immutable ledger. |
| **6. Order-Bound Human Approval (`Token = This Order`)** | Single-use **HMAC-SHA256** token binding `(proposal_id, symbol, side, qty, user_name, timestamp)`—invalidated immediately after fill to prevent replay. |

---

## Control Tower & 5-Tab Executive Streamlit App

| Tab | Capability |
| :--- | :--- |
| **`💬 Advisor Chat & Approval`** | Deduplicated executive prose, collapsed JSON payload cards, inline Approval Ticket, and 1-click HITL refinement chips (*Alternative Ticker*, *Resize Shares*, *Limit Order*, *Portfolio Impact*). |
| **`📊 Live Alpaca Portfolio`** | **Zero-LLM direct REST v2 dashboard** showing real-time equity, cash, buying power, daily P&L, asset-allocation donut chart, open holdings, and recent paper orders. |
| **`🛡️ Deterministic Pre-Trade Controls`** | Live policy overview (including active Risk-Profile Price Collar) and latest 6-check evaluation scorecard. |
| **`🕸️ Live ADK Graph & Traces`** | Interactive dark-mode Agent Graph Tree (with live turn path highlights & expandable A2A silos) + OpenTelemetry Span Waterfall timeline. |
| **`📜 Audit Trail`** | Guided **6-Category Compliance Explorer** (*Identity, Reasoning, Tool/A2A Calls, Controls, Human Action, Execution*) backed by an append-only SQLite `WAL` database with `BEFORE UPDATE/DELETE` abort triggers and **SHA-256 hash-chain verification**. |

---

## Quick Start

### 1. Local Launch (Single Command)
```powershell
python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt
Copy-Item .env.example .env   # Add OPENROUTER_API_KEY, ALPACA_API_KEY, ALPACA_SECRET_KEY
.\start_streamlit.ps1
```
Opens **http://localhost:8501** and automatically supervises the loopback A2A services (`127.0.0.1:8001` & `127.0.0.1:8002`).

### 2. Public Cloud Deployment (`streamlit.io`)
1. Deploy **`streamlit_app.py`** from this repository on [share.streamlit.io](https://share.streamlit.io) (Python `3.11+`).
2. Paste [`.streamlit/secrets.toml.example`](.streamlit/secrets.toml.example) with your API keys into **App Settings -> Secrets**.
3. `streamlit_app.py` automatically bridges `st.secrets` to environment variables and boots both loopback A2A micro-silos inside the container.

### 3. Automated Verification Suite
```powershell
.\.venv\Scripts\python.exe -m pytest -v
```

---

## Repository Structure

```text
├── streamlit_app.py                 # 5-Tab Executive UI + Loopback A2A Process Supervisor
├── wealth_orchestrator/             # Zone 01: Root LlmAgent, Memory, HITL Gate (Zero Keys)
├── allocation_silo_agent/           # Zone 02: Read-Only 2-Step SequentialAgent (:8001 A2A)
├── trade_silo_agent/                # Zone 03: 6 Pre-Trade Controls + Paper Execution (:8002 A2A)
├── audit/                           # Control Tower: SQLite WAL + SHA-256 Ledger, HMAC, OTel, REST
├── docs/
│   ├── TECHNICAL_SPECIFICATIONS.md  # Full Executive & Engineering Specification Handbook
│   └── assets/architecture-diagram.jpg
└── tests/                           # 9 Automated Topology, Immutability & Guardrail Tests
```
