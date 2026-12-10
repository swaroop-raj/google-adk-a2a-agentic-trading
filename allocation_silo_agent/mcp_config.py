"""Read-Only Alpaca MCP Toolset builder for `allocation_silo_agent` (Port 8001)."""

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

READONLY_PORTFOLIO_TOOLS: list[str] = [
    "get_account_info",
    "get_all_positions",
    "get_open_position",
]

READONLY_QUOTE_TOOLS: list[str] = [
    "get_stock_latest_quote",
    "get_latest_quote",
    "get_stock_snapshot",
    "get_market_clock",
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


_ALLOWED_STDIO_ENV_KEYS = (
    "PATH",
    "PATHEXT",
    "SYSTEMROOT",
    "COMSPEC",
    "WINDIR",
    "TEMP",
    "TMP",
    "USERPROFILE",
    "HOME",
    "APPDATA",
    "LOCALAPPDATA",
    "UV_CACHE_DIR",
    "UV_TOOL_DIR",
    "VIRTUAL_ENV",
    "SSL_CERT_FILE",
    "REQUESTS_CA_BUNDLE",
)


def build_scoped_readonly_mcp_env() -> dict[str, str]:
    """Build strict allowlisted environment for `:8001` Read-Only MCP (never leaks LLM/HMAC secrets)."""
    env: dict[str, str] = {}
    for k in _ALLOWED_STDIO_ENV_KEYS:
        if k in os.environ:
            env[k] = os.environ[k]
    env["ALPACA_PAPER_TRADE"] = "true"
    if "ALPACA_API_KEY" in os.environ:
        env["ALPACA_API_KEY"] = os.environ["ALPACA_API_KEY"]
    if "ALPACA_SECRET_KEY" in os.environ:
        env["ALPACA_SECRET_KEY"] = os.environ["ALPACA_SECRET_KEY"]
    return env


def _build_stdio_connection_params(timeout: float = 30.0) -> StdioConnectionParams:
    command, args = resolve_alpaca_mcp_command()
    env = build_scoped_readonly_mcp_env()

    return StdioConnectionParams(
        server_params=StdioServerParameters(command=command, args=args, env=env),
        timeout=timeout,
    )


def create_portfolio_readonly_toolset() -> McpToolset:
    """Strictly Read-Only Alpaca MCP toolset for account balances & positions."""
    return McpToolset(
        connection_params=_build_stdio_connection_params(),
        tool_filter=READONLY_PORTFOLIO_TOOLS,
        tool_list_cache_ttl_seconds=300.0,
        require_confirmation=False,
    )


def create_quote_readonly_toolset() -> McpToolset:
    """Strictly Read-Only Alpaca MCP toolset for live stock/ETF quotes."""
    return McpToolset(
        connection_params=_build_stdio_connection_params(),
        tool_filter=READONLY_QUOTE_TOOLS,
        tool_list_cache_ttl_seconds=300.0,
        require_confirmation=False,
    )
