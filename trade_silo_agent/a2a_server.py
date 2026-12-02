"""A2A ASGI Server entrypoint for `trade_silo_agent` (Port 8002).

Publishes:
  - Agent Card discovery: http://127.0.0.1:8002/.well-known/agent-card.json
  - A2A JSON-RPC endpoint: http://127.0.0.1:8002/
"""

from __future__ import annotations

from pathlib import Path

from dotenv import load_dotenv
from google.adk.a2a.utils.agent_to_a2a import to_a2a

_PACKAGE_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _PACKAGE_DIR.parent
load_dotenv(_REPO_ROOT / ".env", override=False)
load_dotenv(_PACKAGE_DIR / ".env", override=True)

from .agent import root_agent  # noqa: E402

a2a_app = to_a2a(
    root_agent,
    host="127.0.0.1",
    port=8002,
    protocol="http",
)
