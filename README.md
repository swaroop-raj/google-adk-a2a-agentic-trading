# Siloed A2A Wealth Advisory & Order Executor (Google ADK + Alpaca MCP)

A 3-service **Agent-to-Agent (A2A)** + **Model Context Protocol (MCP)** wealth architecture built with **Google Agent Development Kit (`google-adk`)**:

1. **`wealth_orchestrator` (`Port 8000` via `adk web`)** — Root `LlmAgent` with **zero Alpaca credentials**. Manages investor preferences (`user:` state), memory (`PreloadMemoryTool`), HITL confirmation gating, and delegates via `RemoteA2aAgent`.
2. **`allocation_silo_agent` (`Port 8001` via `to_a2a()` + `uvicorn`)** — Isolated **Read-Only** Alpaca MCP silo using a **2-Step `SequentialAgent`** (`portfolio_reader` -> `quote_and_allocation_advisor`).
3. **`trade_silo_agent` (`Port 8002` via `to_a2a()` + `uvicorn`)** — Isolated **Write-Scoped** Alpaca MCP silo that independently re-verifies live quotes (`get_stock_latest_quote`) and enforces deterministic `before_tool_callback` guardrails (`ALPACA_PAPER_TRADE=true`, `ALLOWED_SYMBOLS`, `Notional <= $1,000`).

---

## Quick Start (3 Terminals — Windows + PowerShell)

### 0. Configure `.env`
Copy `.env.example` to `.env` (or place separate `.env` files inside `wealth_orchestrator/`, `allocation_silo_agent/`, and `trade_silo_agent/`) and fill in your **Google AI Studio** key and **Alpaca Paper Trading** keys:
```powershell
Copy-Item .env.example .env
```

### Terminal 1 — Start Advisory A2A Silo (`Port 8001`)
```powershell
.\start_advisory_a2a.ps1
```
- Agent Card: `http://127.0.0.1:8001/.well-known/agent-card.json`

### Terminal 2 — Start Trade Execution A2A Silo (`Port 8002`)
```powershell
.\start_execution_a2a.ps1
```
- Agent Card: `http://127.0.0.1:8002/.well-known/agent-card.json`

### Terminal 3 — Start Wealth Orchestrator ADK Web UI (`Port 8000`)
```powershell
.\start_adk_web.ps1
```
- Open **http://127.0.0.1:8000** and select **`wealth_orchestrator`** in the top-left dropdown.

---

## Automated Unit Tests
```powershell
.\.venv\Scripts\python.exe -m pytest -v
```
