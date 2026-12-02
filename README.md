# Siloed A2A Wealth Advisory & Guardrailed Order Executor (Google ADK + Alpaca MCP + Streamlit)

A public-portfolio-ready **Agentic Wealth Advisory & Paper Trading Platform** built with **Google Agent Development Kit (`google-adk`)**, **Agent-to-Agent (`A2A`) Micro-Silos**, **Alpaca Paper Trading (`MCP` + Direct REST v2)**, **OpenTelemetry Tracing**, and a **SQLite WAL + SHA-256 Immutable Audit Trail**.

---

## Key Capabilities

- **5-Tab Public Portfolio Streamlit UI (`streamlit_app.py`)**:
  1. **Advisor Chat & Human Approval**: Session-start consent gate with named **Human Approver Identity**, conversational portfolio analysis, and an interactive **Approve / Reject Trade Ticket**.
  2. **Live Alpaca Portfolio Dashboard (Zero LLM Calls)**: Loads real-time paper equity, cash, buying power, today's P&L, asset-allocation donut chart, open positions, and recent orders directly from `https://paper-api.alpaca.markets/v2`.
  3. **Deterministic Pre-Trade Controls**:
     - **Executable Scope**: 12 diversified ETFs & equities (`VOO, SPY, QQQ, VTI, BND, SCHD, AAPL, MSFT, NVDA, GOOGL, AMZN, JPM`)
     - **Restricted List**: Precedence blocklist (`GME, AMC, TQQQ, SQQQ, COIN, UVXY`)
     - **Price Collars**: `$5,000` single-order maximum cap per Alpaca invocation + `±5%` limit-order collar
     - **Trade Limits**: Configurable daily trade cap saved to user profile session (`5` trades/day default)
     - **Human Approval Workflow**: Single-use HMAC-SHA256 approval signature bound to the human's name & order parameters
     - **Least-Privilege Credentials**: Zero Alpaca keys in Orchestrator; 7 read-only MCP tools in `:8001`; 5 quote/order tools in `:8002`
  4. **Live ADK Graph & Turn-Level Traces**: Interactive dark-mode Agent Graph Tree (with live turn highlights & expandable A2A silos) + OpenTelemetry Span Waterfall timeline.
  5. **Immutable Audit Trail**: Append-only SQLite `WAL` ledger protected by `BEFORE UPDATE` / `BEFORE DELETE` abort triggers, cryptographic SHA-256 hash chaining, 1-click ledger integrity verification, and JSONL export.

---

## Run Locally (Single Command via Streamlit)

```powershell
python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt
Copy-Item .env.example .env   # Fill in OPENROUTER_API_KEY, ALPACA_API_KEY, ALPACA_SECRET_KEY
.\start_streamlit.ps1
```
- Opens **http://localhost:8501** and automatically boots the loopback A2A silos (`127.0.0.1:8001` & `127.0.0.1:8002`).

*(Optional)* You can also run the 3 services manually in separate terminals using `.\start_advisory_a2a.ps1`, `.\start_execution_a2a.ps1`, and `.\start_adk_web.ps1`.

---

## Deploying to Streamlit Community Cloud (`streamlit.io`)

1. Push this repository to GitHub (`main` branch).
2. In [share.streamlit.io](https://share.streamlit.io), click **Create app**, select your repo, branch `main`, and main file path **`streamlit_app.py`** (Python `3.11+`).
3. Open **Advanced settings -> Secrets** and paste the contents of [`.streamlit/secrets.toml.example`](./.streamlit/secrets.toml.example) with your `OPENROUTER_API_KEY`, `ALPACA_API_KEY`, `ALPACA_SECRET_KEY`, and a custom `AUDIT_APPROVAL_SECRET`.
4. Click **Deploy** — `streamlit_app.py` automatically bridges `st.secrets` to environment variables, starts both A2A micro-silos on container loopback (`127.0.0.1:8001` & `:8002`), and initializes the writable SQLite WAL immutable audit ledger.

---

## Automated Tests
```powershell
.\.venv\Scripts\python.exe -m pytest -v
```
