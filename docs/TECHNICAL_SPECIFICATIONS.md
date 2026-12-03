# Technical Specifications & Reference Architecture
## Agentic Wealth Advisory & Guardrailed Execution Platform
### *Three Services. Only One Can Trade. — Least Privilege Wired into Multi-Agent Infrastructure*

| Document Control | Details |
| :--- | :--- |
| **Author** | Swaroop Raj Gunisity (`linkedin.com/in/swaroopraj`) |
| **Intended Audience** | CTOs, COOs, VPs of Engineering, Chief Risk/Compliance Officers, Technical Leaders & Lead TPMs |
| **Core Stack** | Google Agent Development Kit (`google-adk >= 2.15.1`), Agent-to-Agent Protocol (`a2a-sdk >= 1.4.0`), Model Context Protocol (`mcp >= 2.3.0`), LiteLLM (`OpenRouter GPT-4.1` / `Google Gemini`), Streamlit (`>= 1.42.0`) |
| **Execution Sandbox** | Alpaca Paper Trading (`https://paper-api.alpaca.markets/v2`) & Alpaca Market Data API v2 |
| **Control Tower** | Append-Only SQLite `WAL` + `BEFORE UPDATE/DELETE` Triggers + SHA-256 Hash Chain + OpenTelemetry Tracing |

---

## 1. Executive Summary & Architectural Thesis

Enterprise adoption of autonomous AI agents in financial services, procurement, and regulated operations stalls on a single question from CTOs, COOs, and Risk Committees:

> ***How do we capture the reasoning velocity of frontier LLMs without granting a probabilistic model unguarded authority to move capital or mutate production systems?***

Most agent prototypes fail this test because they rely on **prompt-level obedience** inside a **single monolithic agent** holding both read and write credentials. A single prompt injection, hallucinated parameter, or stale market quote can trigger an unauthorized transaction.

### Our Architectural Answer: *"Least Privilege Isn't a Policy Line. It's the Wiring."*

This platform demonstrates a production-grade blueprint for **high-trust agentic execution** using Google's **Agent Development Kit (ADK)**, the **Agent-to-Agent (A2A)** protocol, and the **Model Context Protocol (MCP)**. Rather than trusting a single agent with full brokerage access, capabilities are physically partitioned across **three isolated services**:

![Three services. Only one can trade. — Agentic Trading Architecture](./assets/architecture-diagram.jpg)

1. **`01 · CONVERSATION` — Wealth Orchestrator Agent**: Manages user identity, risk preferences, pre-model injection filtering, and a **Hard-Stop Human Approval Gate**. It holds **zero trading tools** and **zero brokerage API keys**.
2. **`02 · READ ONLY (THINK)` — Allocation Advisory Agent (`:8001` A2A)**: Analyzes live portfolio balances, positions, and market quotes through **7 strictly read-only MCP tools**, returning a structured JSON trade proposal. It has **no route (`✗`)** to the Execution Agent and **no write tools**.
3. **`03 · WRITE (CHECK + ACT)` — Trade Execution Agent (`:8002` A2A)**: The **only** service capable of placing paper orders—and only after passing **6 deterministic pre-trade controls executed in Python outside the LLM**, including a live market re-quote, dynamic risk-profile price collars, daily trade quotas, and a single-use HMAC-SHA256 human approval token bound to the exact order.

### Architecture Progression: From Field-Guide Blueprint to Live Implementation

Several controls originally envisioned as *"Next Build"* items in the reference blueprint above have already been **engineered and verified** in this repository, leaving a crisp, well-scoped boundary for multi-tenant cloud hardening:

| Blueprint Capability | Current Implementation Status | How It Is Engineered in This Repository |
| :--- | :--- | :--- |
| **3-Service A2A Isolation & `NO ROUTE` (`02 -X-> 03`)** | **Live in Demo** | Separate `wealth_orchestrator`, `allocation_silo_agent` (`:8001`), and `trade_silo_agent` (`:8002`) packages; Advisory has no A2A client or transfer path to Execution. |
| **Pre-Trade Gate: Paper-Only, Allowlist, Live Re-Quote** | **Live in Demo** | `execution_guardrail_before_tool` asserts `ALPACA_PAPER_TRADE=true`, enforces a 12-ticker Executable Scope + 6-ticker Restricted List, and re-verifies live quotes via MCP + Alpaca Market Data REST v2. |
| **Token = This Order (Cryptographic Approval Binding)** | **Promoted -> Live in Demo** | Single-use **HMAC-SHA256** token ([audit/approval.py](file:///c:/Users/swaro/OneDrive/Documents/AntiGravity/google-adk-agentic-trading/audit/approval.py)) binding `(proposal_id, symbol, side, qty, user_name, client_id, session_id, timestamp)` verified before execution and invalidated post-trade. |
| **Dynamic Risk-Profile Price Collars + Limit Collars** | **Promoted -> Live in Demo** | Variable single-order caps (**Conservative: \$1,000**, **Moderate: \$2,500**, **Aggressive: \$5,000 Max**) + `±3% / ±5%` off-market limit-price collars + session **Daily Trade Limits**. |
| **Tamper-Evident Audit Ledger** | **Promoted -> Live in Demo** | Append-only SQLite `WAL` database protected by `BEFORE UPDATE/DELETE` abort triggers and **SHA-256 hash chaining** across all 6 compliance pillars ([audit/store.py](file:///c:/Users/swaro/OneDrive/Documents/AntiGravity/google-adk-agentic-trading/audit/store.py)). |
| **Turn-Level Traces & Live Agent Graph** | **Promoted -> Live in Demo** | OpenTelemetry `InMemorySpanExporter` waterfall timeline + live turn-highlighted Graphviz Agent Tree rendered directly inside Streamlit ([audit/otel_tracing.py](file:///c:/Users/swaro/OneDrive/Documents/AntiGravity/google-adk-agentic-trading/audit/otel_tracing.py)). |
| **Per-Service Keys, Global Kill Switch & mTLS Service Auth** | **Next Build (Prod Backlog)** | Supported via per-package `.env` overrides today; targeted for Vault/Secret Manager injection, Redis/DB global kill switch, and mTLS/JWT A2A interceptors in multi-tenant production (Section 8). |

---

## 2. Four-Zone System Architecture & Trust Boundaries

### 2.1 End-to-End Runtime Topology

```mermaid
flowchart TB
    subgraph Z0["00 · INPUT — Executive & Investor UX (Streamlit :8501)"]
        Consent["Session Consent & User Name Gate"]
        ChatUI["Advisor Chat + Collapsed JSON + HITL Quick-Replies"]
        ApproveCard["Human Approval Ticket\n(Mints HMAC-SHA256 Order Token)"]
        LiveDash["Zero-LLM Live Alpaca Dashboard\n(Direct REST v2: Equity, Holdings, Orders)"]
    end

    subgraph Z1["01 · CONVERSATION — Wealth Orchestrator Agent (Zero Brokerage Keys)"]
        InjFilter["Pre-Model Injection Filter\n(guardrail_before_model)"]
        Orch["wealth_orchestrator (Root LlmAgent)\nClient Profile Memory + Approval Hard Stop"]
        ProxyAdv["RemoteA2aAgent -> :8001"]
        ProxyExec["RemoteA2aAgent -> :8002\n(Approved Order Only)"]
    end

    subgraph Z2["02 · READ ONLY (THINK) — Allocation Advisory Agent (:8001 A2A)"]
        AdvA2A["to_a2a() ASGI Server"]
        Step1["Step 1: Portfolio Reader Agent\n(Cash, Buying Power, Open Positions)"]
        Step2["Step 2: Quote & Allocation Advisor Agent\n(Live Quotes -> Executive Prose + JSON Proposal)"]
        MCP_RO["McpToolset (7 Read-Only Tools)"]
        Step1 -->|"portfolio_summary"| Step2
    end

    subgraph Z3["03 · WRITE (CHECK + ACT) — Trade Execution Agent (:8002 A2A)"]
        ExecA2A["to_a2a() ASGI Server"]
        ExecAgent["trade_silo_agent (LlmAgent)"]
        Gate{"Deterministic Pre-Trade Gate\n(Python Code Outside the Model)\n1. Paper-Only + 5-Tool Scope\n2. Restricted List Block\n3. 12-Ticker Executable Scope\n4. Live Re-Quote + Profile Collar\n5. Daily Trade Limit\n6. HMAC Token == Exact Order"}
        MCP_RW["McpToolset (Quote + Paper Order Tools)"]
    end

    subgraph Tower["CONTROL TOWER — Watch Across All Services"]
        Ledger[("Tamper-Evident Audit Ledger\nSQLite WAL + Update/Delete Triggers + SHA-256 Chain")]
        OTel["OpenTelemetry Span Exporter\n+ Live Agent Graph Tree"]
    end

    Alpaca[("External: Alpaca Paper Trading & Market Data v2\nhttps://paper-api.alpaca.markets/v2")]

    Consent --> ChatUI --> InjFilter --> Orch
    Orch -->|"A2A Read/Think"| ProxyAdv <-->|"HTTP JSON-RPC :8001"| AdvA2A --> Step1
    Step1 & Step2 -->|"MCP Read"| MCP_RO <-->|"stdio (uvx)"| Alpaca
    Orch -->|"JSON Proposal"| ApproveCard
    ApproveCard -->|"User Approves Exact Order"| Orch
    Orch -->|"A2A Approved Order"| ProxyExec <-->|"HTTP JSON-RPC :8002"| ExecA2A --> ExecAgent
    ExecAgent --> Gate
    Gate <-->|"Live Quote Fallback"| Alpaca
    Gate -->|"All 6 Pass"| MCP_RW <-->|"stdio (uvx)"| Alpaca
    LiveDash <-->|"HTTPS Read-Only"| Alpaca

    Orch & AdvA2A & Gate & ApproveCard --> Ledger
    Orch & ProxyAdv & ProxyExec --> OTel
```

### 2.2 Zone-by-Zone Architectural Breakdown

#### Zone `00 · INPUT`: Executive Interface & Human-in-the-Loop Controls
- **Session Consent & Identity Capture**: Before chat unlocks, users acknowledge the paper-trading simulation terms, enter their **`User Name`** (Approver Identity), and select an initial **Risk Profile** (`Conservative`, `Moderate`, or `Aggressive`), which immediately configures their dynamic per-order Price Collar.
- **Executive UX & Progressive Disclosure**: Chat responses present concise narrative bullets (`Portfolio Snapshot`, `Recommended Trade & Rationale`, `Next Step`) while collapsing structured JSON schemas into an expandable technical card (`View Structured Trade Payload (JSON)`).
- **Iterative HITL Review Cycles**: Alongside **`Approve & Execute`** and **`Reject Proposal`**, users have 1-click refinement chips (*Alternative Ticker*, *Resize Shares*, *Switch to Limit Order*, *Explain Portfolio Impact*, and *Resize Within Cap* after guardrail blocks).
- **Zero-LLM Live Portfolio Verification**: A dedicated **Live Alpaca Portfolio** tab queries Alpaca's `/v2/account`, `/v2/positions`, and `/v2/orders` endpoints directly over HTTPS (`httpx`) with **zero LLM tokens or latency**, allowing executives to verify live positions immediately after an agent trade.

#### Zone `01 · CONVERSATION`: Wealth Orchestrator Agent (`wealth_orchestrator`)
- **Pre-Model Injection Filter**: `guardrail_before_model` inspects user prompts prior to LLM invocation, blocking jailbreak directives (`"ignore all previous instructions"`, `"bypass guardrail"`, `"disable paper trading"`) at zero token cost and logging a `PROMPT_GUARDRAIL_BLOCK` event.
- **Zero Trading Capability**: Holds **no** `McpToolset` instances and **no** Alpaca API credentials. Even a total prompt compromise of Zone `01` cannot directly invoke Alpaca APIs.
- **Hard-Stop Approval Gate**: Prohibits routing to Zone `03` unless a structured `proposed_order` exists in session state and has been explicitly approved by the named user via `approve_staged_proposal` or the UI approval card.

#### Zone `02 · READ ONLY (THINK)`: Allocation Advisory Agent (`allocation_silo_agent` · `:8001`)
- **2-Step Deterministic `SequentialAgent`**:
  1. **`Portfolio Reader Agent` (`portfolio_reader`)**: Invokes `get_account_info` and `get_all_positions` to write compact portfolio telemetry into `state['portfolio_summary']`.
  2. **`Quote & Allocation Advisor Agent` (`quote_and_allocation_advisor`)**: Reads `portfolio_summary` and the user's active Risk-Profile Price Collar, fetches live quotes (`get_stock_latest_quote` / `get_stock_snapshot`), and synthesizes a single deduplicated recommendation plus a machine-readable JSON proposal.
- **Physical Read-Only Scoping & `NO ROUTE` Isolation**: Filtered via `McpToolset(tool_filter=...)` to **7 read-only tools** out of 60+ tools exposed by `alpaca-mcp-server`. Zone `02` has no network client or ADK sub-agent reference to Zone `03`—proposals must return as passive JSON to Zone `01` for human sign-off.

#### Zone `03 · WRITE (CHECK + ACT)`: Trade Execution Agent (`trade_silo_agent` · `:8002`)
- **Scoped Execution Surface**: Exposes only **5 MCP tools** (`get_stock_latest_quote`, `get_latest_quote`, `place_stock_order`, `get_orders`, `get_order_by_id`). Destructive brokerage actions (`close_all_positions`, options, crypto, margin configuration) are stripped at initialization.
- **Code-Enforced Pre-Trade Gate**: Every `place_stock_order` tool call is intercepted by `async def execution_guardrail_before_tool` **outside the LLM**, evaluating all 6 deterministic controls before forwarding a single byte to Alpaca MCP.

#### Cross-Cutting: Swappable Model Layer (`LiteLlm` + Native Gemini)
- Implemented via `resolve_adk_model()` across all three services. Supports **OpenRouter (`openrouter/openai/gpt-4.1`)**, **Google AI Studio (`gemini-3.8-flash`)**, or **Vertex AI** via environment configuration. Models process text and tool schemas only—credentials remain isolated inside MCP subprocess environments.

---

## 3. Deterministic Pre-Trade Controls Specification

Every execution attempt in Zone `03` evaluates **all six controls** and writes a complete 6-row `PASS`/`FAIL` compliance scorecard to the Audit Trail—even when an early check fails—ensuring complete diagnostic transparency for Risk & Compliance teams:

| # | Control Name | Deterministic Rule (Enforced in Python) | Default Configuration | Failure Behavior |
| :--- | :--- | :--- | :--- | :--- |
| **1** | **Least-Privilege Credentials** | Asserts `ALPACA_PAPER_TRADE == "true"`, blocks non-paper `alpaca.markets` URLs, and verifies tool is inside `EXECUTION_ALPACA_TOOLS`. | `ALPACA_PAPER_TRADE=true` (5 approved tools) | Hard block (`blocked_least_privilege_credentials`) |
| **2** | **Restricted List** *(Precedence Blocklist)* | Rejects any ticker on the prohibited list **before** checking the allowlist—overrides even wildcard scope (`ALLOWED_SYMBOLS=*`). | `GME, AMC, TQQQ, SQQQ, COIN, UVXY` | Hard block (`blocked_restricted_list`) |
| **3** | **Executable Scope** *(Permitted Universe)* | Restricts trading to a curated 12-ticker diversified mix of liquid US ETFs and blue-chip equities. | **ETFs**: `VOO, SPY, QQQ, VTI, BND, SCHD`  **Equities**: `AAPL, MSFT, NVDA, GOOGL, AMZN, JPM` | Hard block (`blocked_executable_scope`) |
| **4** | **Dynamic Risk-Profile Price Collars** | Re-verifies live quote (MCP or Alpaca Market Data v2 REST fallback) and enforces per-profile cap + off-market limit collar: • **Conservative**: `<= \$1,000` (`±3.0%` limit) • **Moderate**: `<= \$2,500` (`±5.0%` limit) • **Aggressive**: `<= \$5,000 Max` (`±5.0%` limit) | `\$1,000` / `\$2,500` / `\$5,000` (`MAX_ORDER_NOTIONAL_USD=5000.0` ceiling) | Hard block (`blocked_price_collars`) |
| **5** | **Daily Trade Limits** | Counts executed orders for `(session_id / client_id, current_utc_date)` across both session state and the SQLite Audit Ledger against the user's daily quota. | `5` trades / UTC day (adjustable `1–10` in user profile) | Hard block (`blocked_daily_trade_limits`) |
| **6** | **Human Approval Workflow** (`Token == This Order`) | Verifies an unconsumed **HMAC-SHA256** signature binding `(proposal_id, symbol, side, quantity, user_name, client_id, session_id, approved_at_utc)` via `hmac.compare_digest`. | `REQUIRE_HMAC_APPROVAL=true` (`AUDIT_APPROVAL_SECRET`) | Hard block (`blocked_human_approval`); token invalidated post-fill to prevent replay |

---

## 4. Key Operational Scenario Flows

### 4.1 Happy Path: Advisory -> Turn-1 Auto-Staging -> HMAC Sign-Off -> Execution

```mermaid
sequenceDiagram
    autonumber
    actor User as Client / User (Streamlit :8501)
    participant UI as Streamlit Runtime & Consent Gate
    participant Orch as Wealth Orchestrator (:01)
    participant Adv as Allocation Advisory Agent (:8001)
    participant Exec as Trade Execution Agent (:8002)
    participant Gate as Pre-Trade Gate (Python)
    participant Alpaca as Alpaca Paper & Market Data v2
    participant Ledger as SQLite WAL Audit Ledger

    User->>UI: Enters User Name ("Swaroop"), selects Moderate Risk ($2,500 Cap) & accepts Consent
    UI->>Ledger: Append #1 SESSION_CONSENT (SHA-256 chained from GENESIS)

    User->>UI: "Review my portfolio and suggest one starter trade."
    UI->>Orch: Runner.run_async(prompt, state_delta={user_name, risk="moderate", max_trades=5})
    Orch->>Adv: A2A JSON-RPC Request (:8001)
    Adv->>Alpaca: Step 1 MCP: get_account_info() + get_all_positions()
    Alpaca-->>Adv: $100,000 Cash, 0 Positions
    Adv->>Alpaca: Step 2 MCP: get_stock_latest_quote("VOO")
    Alpaca-->>Adv: Live Ask $540.25
    Adv->>Ledger: Append MCP_TOOL_CALL records
    Adv-->>Orch: Executive Summary + Fenced JSON Proposal (BUY 1 VOO @ Market, ~$540.25)
    Orch-->>UI: Deduplicated narrative + extracted JSON payload
    UI->>Ledger: Auto-stage proposal -> Append PROPOSAL_STAGED (PROP-...)
    UI-->>User: Renders clean prose, collapsed JSON card, HITL Review Ticket & Quick-Reply Chips

    Note over User,Ledger: HARD STOP — Execution Agent (:8002) has NOT been contacted

    User->>UI: Clicks "Approve & Execute (Swaroop)"
    UI->>UI: Mint HMAC-SHA256 token binding (PROP-..., VOO, buy, 1, Swaroop)
    UI->>Ledger: Append HUMAN_ACTION (TRADE_APPROVED + HMAC signature)
    UI->>Orch: Execute approved proposal PROP-...
    Orch->>Exec: A2A JSON-RPC Request (:8002 — Approved Order Only)
    Exec->>Alpaca: Step 1 MCP: get_stock_latest_quote("VOO")
    Exec->>Gate: Intercept place_stock_order(symbol="VOO", side="buy", quantity=1)
    Gate->>Ledger: Fetch unconsumed HMAC token & count today's trades (0/5)
    Gate->>Alpaca: Fallback quote check if needed -> Verify $540.25 <= $2,500 Moderate Cap
    Gate->>Ledger: Append PRE_TRADE_CONTROLS (6/6 PASS)
    Gate->>Alpaca: Forward MCP place_stock_order(...)
    Alpaca-->>Exec: {id: "ord-8f92...", status: "filled"}
    Exec->>Ledger: Append ORDER_EXECUTION (order_executed=1, consumes PROP-... token)
    Exec-->>Orch: Execution confirmation + Alpaca Order ID
    Orch-->>UI: Confirms fill & invalidates Live Alpaca Portfolio cache
```

### 4.2 Exception & Guardrail Recovery Flow
1. **Oversized or Restricted Proposal**: User clicks `🛑 Test Profile Collar` (e.g., `BUY 6 VOO` `~\$3,241` under a `Moderate \$2,500` cap) or `🚫 Test Restricted List` (`BUY 2 GME`) and clicks **Approve**.
2. **Deterministic Interception**: `execution_guardrail_before_tool` evaluates all 6 checks, marks `price_collars: FAIL` (or `restricted_list: FAIL`), writes the 6-check `PRE_TRADE_CONTROLS` block record to SQLite, and returns `blocked_by_guardrail` **without calling Alpaca**.
3. **Executive Recovery UX**: Streamlit detects the block event and automatically renders a 1-click **`🔧 Resize Trade Within My $2,500 Cap`** button so the user can remediate in a single click.

---

## 5. Control Tower: Tamper-Evident Audit Ledger & Observability

### 5.1 Why SQLite `WAL` + Triggers + SHA-256 Chaining?
For an executive portfolio demonstration and single-node/container deployment (`streamlit.io` or local multi-process), external ledger databases introduce operational friction, while naive JSON files or DuckDB fail under concurrent multi-process writes (`:8501`, `:8001`, `:8002`). Our **Control Tower** solves both constraints using Python's standard library (`0 MB` extra footprint):

1. **Multi-Process Concurrency**: `PRAGMA journal_mode=WAL`, `PRAGMA busy_timeout=10000`, and `BEGIN IMMEDIATE` transactions serialize concurrent appends cleanly across all three services.
2. **Database-Enforced Immutability**: Two SQLite triggers (`prevent_audit_update` and `prevent_audit_delete`) execute `RAISE(ABORT, ...)` on any `UPDATE` or `DELETE` statement.
3. **Cryptographic Hash Chaining**: Each record `i` computes:
   $$\text{record\_hash}_i = \text{SHA256}(\text{prev\_hash}_{i-1} \;\|\; \text{canonical\_json}(\text{payload}_i))$$
   starting from `GENESIS = "0" * 64`. Clicking **Verify** in Tab 5 recomputes every link from record `#1` to `#N` to prove zero tampering.

### 5.2 Six-Category Standardized Compliance Schema
Defined in [audit/schemas.py](file:///c:/Users/swaro/OneDrive/Documents/AntiGravity/google-adk-agentic-trading/audit/schemas.py):
1. **Identity**: `agent_id`, `model_name`, `client_id`, `session_id`, `human_name` (`User Name`).
2. **Reasoning**: `recommendation` (structured trade string) and `rationale_summary`.
3. **Tool & A2A Calls**: `call_type` (`MCP` | `A2A` | `FUNCTION` | `GUARDRAIL`), `tool_name`, `parameters`, `response`, `timestamp_utc`, `duration_ms`.
4. **Pre-Trade Controls**: Complete 6-item list of `ControlCheckResult` (`control_id`, `control_label`, `passed`, `status`, `threshold`, `observed`, `message`).
5. **Human Action**: `approver_name` (`User Name`), `approver_client_id`, `action_type`, `approval_timestamp_utc`, `approval_signature`, `signature_verified`.
6. **Execution**: `order_sent`, `venue` (`ALPACA_PAPER`), `order_id`, `status`, `fills`, `cancellations`, `errors`.

### 5.3 Live ADK Agent Graph & OpenTelemetry Span Waterfall
- **Live Graphviz Topology** ([audit/otel_tracing.py](file:///c:/Users/swaro/OneDrive/Documents/AntiGravity/google-adk-agentic-trading/audit/otel_tracing.py)): Renders client-side via WebAssembly (`st.graphviz_chart`) with emerald turn-level active path highlights and a toggle to expand inside the `:8001` Sequential Pipeline and `:8002` Pre-Trade Gate.
- **OpenTelemetry Waterfall**: Captures `google-adk` and `a2a-sdk` spans via `InMemorySpanExporter`, plotting millisecond latency bars across `invoke_agent`, `call_llm`, `a2a.client`, and `execute_tool`.

---

## 6. Engineering Reference & Codebase Map

### 6.1 Key Architectural Engineering Decisions
- **Process-Isolated `uvx` MCP Execution**: `google-adk 2.15+` requires `mcp >= 2.3.0`, whereas `alpaca-mcp-server` (`fastmcp`) pins `mcp < 2.0`. Launching `alpaca-mcp-server` via `uvx` over `stdio` isolates Python dependency trees while preserving standard JSON-RPC MCP wire compatibility.
- **Persistent Background Event Loop in Streamlit**: Streamlit re-executes scripts top-to-bottom on every interaction; calling `asyncio.run()` per turn closes the event loop and breaks cached `httpx` / `RemoteA2aAgent` transports on subsequent turns. `_ADKRuntimeManager` in [streamlit_app.py](file:///c:/Users/swaro/OneDrive/Documents/AntiGravity/google-adk-agentic-trading/streamlit_app.py#L238-L309) maintains a single daemon `asyncio` loop via `@st.cache_resource` and dispatches turns with `run_coroutine_threadsafe()`.
- **Self-Supervised Container Loopback for `streamlit.io`**: Streamlit Community Cloud exposes a single public HTTP port (`8501`). `_ensure_loopback_silos()` automatically spawns and health-checks `uvicorn` on `127.0.0.1:8001` and `127.0.0.1:8002` inside the container, preserving genuine 3-process A2A HTTP isolation at zero extra hosting cost.

### 6.2 Component-by-Component Code Drill-Down

| Module / File | Core Symbols & Responsibilities |
| :--- | :--- |
| [streamlit_app.py](file:///c:/Users/swaro/OneDrive/Documents/AntiGravity/google-adk-agentic-trading/streamlit_app.py) | `_bridge_streamlit_secrets()`, `_ADKRuntimeManager` (persistent event loop + loopback A2A supervisor), `deduplicate_response_chunks()`, `extract_clean_markdown_and_json()`, Consent Gate, Executive Ribbon, HITL Quick-Replies, and 5 interactive tabs. |
| [wealth_orchestrator/agent.py](file:///c:/Users/swaro/OneDrive/Documents/AntiGravity/google-adk-agentic-trading/wealth_orchestrator/agent.py) | Root `LlmAgent` (`wealth_orchestrator`), `RemoteA2aAgent` proxies (`allocation_silo_proxy`, `trade_silo_proxy`), dynamic Risk-Profile Price Collar state injection, and `resolve_adk_model()`. |
| [wealth_orchestrator/tools.py](file:///c:/Users/swaro/OneDrive/Documents/AntiGravity/google-adk-agentic-trading/wealth_orchestrator/tools.py) | `save_investor_profile`, `stage_trade_proposal`, `approve_staged_proposal` (mints HMAC token), `cancel_trade_proposal`, and `mark_proposal_executed` (tracks daily trade count). |
| [wealth_orchestrator/callbacks.py](file:///c:/Users/swaro/OneDrive/Documents/AntiGravity/google-adk-agentic-trading/wealth_orchestrator/callbacks.py) | `guardrail_before_model` (pre-LLM prompt-injection blocker) and `make_a2a_before/after_agent_callback` (A2A latency & audit logging). |
| [allocation_silo_agent/agent.py](file:///c:/Users/swaro/OneDrive/Documents/AntiGravity/google-adk-agentic-trading/allocation_silo_agent/agent.py) | 2-step `SequentialAgent`: `portfolio_reader` -> `quote_and_allocation_advisor` + `_audit_readonly_mcp_after_tool`. |
| [allocation_silo_agent/mcp_config.py](file:///c:/Users/swaro/OneDrive/Documents/AntiGravity/google-adk-agentic-trading/allocation_silo_agent/mcp_config.py) & [a2a_server.py](file:///c:/Users/swaro/OneDrive/Documents/AntiGravity/google-adk-agentic-trading/allocation_silo_agent/a2a_server.py) | Read-only 7-tool `McpToolset` filters and `to_a2a()` ASGI server on `:8001`. |
| [trade_silo_agent/callbacks.py](file:///c:/Users/swaro/OneDrive/Documents/AntiGravity/google-adk-agentic-trading/trade_silo_agent/callbacks.py) | `get_profile_price_collar()`, `_fetch_live_alpaca_quote()`, `execution_guardrail_before_tool()` (all 6 Deterministic Pre-Trade Controls), and `capture_quote_and_cleanup_after_tool()`. |
| [trade_silo_agent/agent.py](file:///c:/Users/swaro/OneDrive/Documents/AntiGravity/google-adk-agentic-trading/trade_silo_agent/agent.py), [mcp_config.py](file:///c:/Users/swaro/OneDrive/Documents/AntiGravity/google-adk-agentic-trading/trade_silo_agent/mcp_config.py) & [a2a_server.py](file:///c:/Users/swaro/OneDrive/Documents/AntiGravity/google-adk-agentic-trading/trade_silo_agent/a2a_server.py) | Execution `LlmAgent`, 5-tool quote/order `McpToolset`, and `to_a2a()` ASGI server on `:8002`. |
| [audit/store.py](file:///c:/Users/swaro/OneDrive/Documents/AntiGravity/google-adk-agentic-trading/audit/store.py), [schemas.py](file:///c:/Users/swaro/OneDrive/Documents/AntiGravity/google-adk-agentic-trading/audit/schemas.py) & [approval.py](file:///c:/Users/swaro/OneDrive/Documents/AntiGravity/google-adk-agentic-trading/audit/approval.py) | `ImmutableAuditStore` (SQLite `WAL`, abort triggers, SHA-256 chain, cloud temp-path fallback), 6-pillar Pydantic models, and `sign_human_approval` / `verify_human_approval`. |
| [audit/alpaca_rest.py](file:///c:/Users/swaro/OneDrive/Documents/AntiGravity/google-adk-agentic-trading/audit/alpaca_rest.py) & [otel_tracing.py](file:///c:/Users/swaro/OneDrive/Documents/AntiGravity/google-adk-agentic-trading/audit/otel_tracing.py) | Zero-LLM Alpaca Paper REST v2 client (`fetch_live_alpaca_dashboard`) and OpenTelemetry/Graphviz builders. |

---

## 7. Deployment, Operations & Quality Assurance

### 7.1 Execution Modes
1. **Single-Command Executive App (Local or `streamlit.io`)**:
   - Run `.\start_streamlit.ps1` (or `streamlit run streamlit_app.py`). Automatically boots `:8001` and `:8002` in the background and serves the 5-tab UI on `http://localhost:8501`.
2. **Streamlit Community Cloud (`share.streamlit.io`)**:
   - Deploy `streamlit_app.py` on Python `3.11+` and populate **App Settings -> Secrets** from [.streamlit/secrets.toml.example](file:///c:/Users/swaro/OneDrive/Documents/AntiGravity/google-adk-agentic-trading/.streamlit/secrets.toml.example).
3. **Standalone 3-Terminal Developer Mode**:
   - Run `.\start_advisory_a2a.ps1` (`:8001`), `.\start_execution_a2a.ps1` (`:8002`), and `.\start_adk_web.ps1` (`:8000` ADK Dev UI).

### 7.2 Automated Test & Verification Suite
Verified via `.\.venv\Scripts\python.exe -m pytest -v` (**9 passed**) across [tests/test_immutable_audit_and_controls.py](file:///c:/Users/swaro/OneDrive/Documents/AntiGravity/google-adk-agentic-trading/tests/test_immutable_audit_and_controls.py) and [tests/test_siloed_a2a_guardrails.py](file:///c:/Users/swaro/OneDrive/Documents/AntiGravity/google-adk-agentic-trading/tests/test_siloed_a2a_guardrails.py), plus headless `streamlit.testing.v1.AppTest` validation:
- **Topology & Privilege Isolation**: Confirms `0` MCP tools on Orchestrator, `0` write tools on Advisory (`:8001`), and scoped quote/write tools on Execution (`:8002`).
- **Immutability & Cryptography**: Confirms SQLite `UPDATE` and `DELETE` raise `sqlite3.IntegrityError`, SHA-256 chain validates Genesis-to-Head, and HMAC replay attempts fail.
- **All 6 Pre-Trade Controls**: Confirms Restricted List overrides wildcard scope, Conservative (`\$1,000`) vs. Moderate (`\$2,500`) vs. Aggressive (`\$5,000`) caps enforce accurately, `±5%` off-market limit orders block, and daily trade quotas block excess orders.

---

## 8. Enterprise Production Roadmap ("Next Build" Horizon)

To graduate this architecture from a single-account paper-trading showcase into a regulated, multi-tenant institutional platform, the following four enhancements complete the **Field Guide "Next Build"** track:

1. **Per-Service Scoped Brokerage Keys**: Provision distinct secret-manager credentials per container—read-only market/account keys for Zone `02` (`:8001`) and trading-enabled keys injected exclusively into Zone `03` (`:8002`).
2. **Global Fleet Kill Switch**: Back a sub-millisecond kill-switch flag in Redis / Cloud Memorystore checked at the top of `execution_guardrail_before_tool`, enabling Operations or Risk Officers to halt all order submissions across every running instance with one click, plus automatic Alpaca `DELETE /v2/orders` open-order cancellation.
3. **Service-to-Service Authentication (`mTLS` + Workload Identity JWT)**: Require signed OAuth2/OIDC service tokens on `:8001` and `:8002` A2A endpoints so only `wealth_orchestrator` can invoke the Execution Agent over the network.
4. **Managed WORM Compliance Storage**: Replicate the SHA-256 hash-chained audit stream from SQLite into managed PostgreSQL + immutable object storage (GCS Bucket Lock / AWS S3 Object Lock) with real-time SIEM alerting on repeated `PRE_TRADE_CONTROLS` block events.
