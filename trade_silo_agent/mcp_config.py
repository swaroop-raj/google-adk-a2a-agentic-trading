"""Write-Scoped + Live Quote Verification Alpaca MCP Toolset for `trade_silo_agent` (Port 8002)."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import sys

from dotenv import load_dotenv
from google.adk.tools.mcp_tool import McpToolset
from google.adk.tools.mcp_tool.mcp_session_manager import StdioConnectionParams
from mcp import StdioServerParameters

_PACKAGE_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _PACKAGE_DIR.parent
load_dotenv(_REPO_ROOT / ".env", override=False)
load_dotenv(_PACKAGE_DIR / ".env", override=True)

# Includes `get_stock_latest_quote` so Process 3 independently verifies live market price
# before `place_stock_order` passes the $1,000 notional cap guardrail.
EXECUTION_ALPACA_TOOLS: list[str] = [
    "get_stock_latest_quote",
    "get_latest_quote",
    "place_stock_order",
    "get_orders",
    "get_order_by_id",
]


def resolve_alpaca_mcp_command() -> tuple[str, list[str]]:
    """Resolve CLI binary and arguments to launch `alpaca-mcp-server` over stdio."""
    explicit_cmd = os.getenv("ALPACA_MCP_COMMAND", "").strip()
    if explicit_cmd:
        raw_args = os.getenv("ALPACA_MCP_ARGS", "alpaca-mcp-server,serve")
        return explicit_cmd, [a.strip() for a in raw_args.split(",") if a.strip()]

    scripts_dir = Path(sys.executable).resolve().parent
    exe_suffixes = (".exe", "") if os.name == "nt" else ("",)

    for suffix in exe_suffixes:
        candidate = scripts_dir / f"alpaca-mcp-server{suffix}"
        if candidate.is_file():
            return str(candidate), ["serve"]
    if found := shutil.which("alpaca-mcp-server"):
        return found, ["serve"]

    for suffix in exe_suffixes:
        candidate = scripts_dir / f"uvx{suffix}"
        if candidate.is_file():
            return str(candidate), ["alpaca-mcp-server", "serve"]
    if found := shutil.which("uvx"):
        return found, ["alpaca-mcp-server", "serve"]

    return "uvx", ["alpaca-mcp-server", "serve"]


def _build_stdio_connection_params(timeout: float = 30.0) -> StdioConnectionParams:
    command, args = resolve_alpaca_mcp_command()
    env = dict(os.environ)
    env["ALPACA_PAPER_TRADE"] = os.getenv("ALPACA_PAPER_TRADE", "true")
    if "ALPACA_API_KEY" in os.environ:
        env["ALPACA_API_KEY"] = os.environ["ALPACA_API_KEY"]
    if "ALPACA_SECRET_KEY" in os.environ:
        env["ALPACA_SECRET_KEY"] = os.environ["ALPACA_SECRET_KEY"]

    return StdioConnectionParams(
        server_params=StdioServerParameters(command=command, args=args, env=env),
        timeout=timeout,
    )


def create_execution_mcp_toolset() -> McpToolset:
    """Return Alpaca MCP toolset for `trade_silo_agent` (quote verify + order write + order status)."""
    return McpToolset(
        connection_params=_build_stdio_connection_params(),
        tool_filter=EXECUTION_ALPACA_TOOLS,
        tool_list_cache_ttl_seconds=300.0,
        require_confirmation=False,
    )
