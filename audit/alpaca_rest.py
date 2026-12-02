"""Zero-LLM Direct Alpaca Paper Trading REST Client for the Live Portfolio Dashboard.

Queries `https://paper-api.alpaca.markets/v2` directly via `httpx` (no LLM calls,
no token usage) so investors can inspect real-time paper account equity, cash,
open positions, and order fills immediately inside Streamlit.
"""

from __future__ import annotations

import os
from typing import Any

import httpx

PAPER_TRADING_BASE_URL = "https://paper-api.alpaca.markets"


def _alpaca_headers() -> tuple[dict[str, str], str | None]:
    api_key = os.getenv("ALPACA_API_KEY", "").strip()
    secret_key = os.getenv("ALPACA_SECRET_KEY", "").strip()
    if not api_key or not secret_key or api_key.startswith("PASTE_"):
        return {}, "ALPACA_API_KEY / ALPACA_SECRET_KEY are not configured."
    return {
        "APCA-API-KEY-ID": api_key,
        "APCA-API-SECRET-KEY": secret_key,
    }, None


def fetch_live_alpaca_dashboard(orders_limit: int = 25) -> dict[str, Any]:
    """Fetch live account KPIs, open positions, and recent orders directly from Alpaca REST v2."""
    headers, err = _alpaca_headers()
    base_url = os.getenv("ALPACA_PAPER_BASE_URL", PAPER_TRADING_BASE_URL).rstrip("/")
    if err:
        return {
            "ok": False,
            "error": err,
            "endpoint": f"{base_url}/v2",
            "account": {},
            "positions": [],
            "orders": [],
        }

    try:
        with httpx.Client(timeout=10.0, headers=headers) as client:
            acct_resp = client.get(f"{base_url}/v2/account")
            acct_resp.raise_for_status()
            acct_raw = acct_resp.json()

            pos_resp = client.get(f"{base_url}/v2/positions")
            pos_resp.raise_for_status()
            pos_raw = pos_resp.json()

            ord_resp = client.get(
                f"{base_url}/v2/orders",
                params={"status": "all", "limit": int(orders_limit), "direction": "desc"},
            )
            ord_resp.raise_for_status()
            ord_raw = ord_resp.json()
    except httpx.HTTPStatusError as exc:
        return {
            "ok": False,
            "error": f"Alpaca API HTTP {exc.response.status_code}: {exc.response.text[:250]}",
            "endpoint": f"{base_url}/v2",
            "account": {},
            "positions": [],
            "orders": [],
        }
    except Exception as exc:
        return {
            "ok": False,
            "error": f"Alpaca API connection error: {exc}",
            "endpoint": f"{base_url}/v2",
            "account": {},
            "positions": [],
            "orders": [],
        }

    equity = float(acct_raw.get("equity", 0.0) or 0.0)
    last_equity = float(acct_raw.get("last_equity", equity) or equity)
    cash = float(acct_raw.get("cash", 0.0) or 0.0)
    buying_power = float(acct_raw.get("buying_power", 0.0) or 0.0)
    day_pl_usd = equity - last_equity
    day_pl_pct = ((day_pl_usd / last_equity) * 100.0) if last_equity > 0 else 0.0

    account_summary = {
        "account_number": acct_raw.get("account_number", ""),
        "status": acct_raw.get("status", "UNKNOWN"),
        "currency": acct_raw.get("currency", "USD"),
        "equity": round(equity, 2),
        "cash": round(cash, 2),
        "buying_power": round(buying_power, 2),
        "last_equity": round(last_equity, 2),
        "day_pl_usd": round(day_pl_usd, 2),
        "day_pl_pct": round(day_pl_pct, 2),
        "cash_weight_pct": round((cash / equity) * 100.0, 2) if equity > 0 else 0.0,
        "trading_blocked": bool(acct_raw.get("trading_blocked", False)),
        "pattern_day_trader": bool(acct_raw.get("pattern_day_trader", False)),
    }

    positions: list[dict[str, Any]] = []
    for p in pos_raw if isinstance(pos_raw, list) else []:
        mkt_val = float(p.get("market_value", 0.0) or 0.0)
        positions.append(
            {
                "symbol": p.get("symbol", ""),
                "qty": float(p.get("qty", 0.0) or 0.0),
                "side": p.get("side", "long"),
                "avg_entry_price": round(float(p.get("avg_entry_price", 0.0) or 0.0), 2),
                "current_price": round(float(p.get("current_price", 0.0) or 0.0), 2),
                "market_value": round(mkt_val, 2),
                "cost_basis": round(float(p.get("cost_basis", 0.0) or 0.0), 2),
                "unrealized_pl": round(float(p.get("unrealized_pl", 0.0) or 0.0), 2),
                "unrealized_pl_pct": round(float(p.get("unrealized_plpc", 0.0) or 0.0) * 100.0, 2),
                "weight_pct": round((mkt_val / equity) * 100.0, 2) if equity > 0 else 0.0,
            }
        )

    orders: list[dict[str, Any]] = []
    for o in ord_raw if isinstance(ord_raw, list) else []:
        filled_avg = o.get("filled_avg_price")
        limit_px = o.get("limit_price")
        orders.append(
            {
                "id": o.get("id", ""),
                "submitted_at": o.get("submitted_at", ""),
                "filled_at": o.get("filled_at") or "",
                "symbol": o.get("symbol", ""),
                "side": o.get("side", ""),
                "type": o.get("type", ""),
                "time_in_force": o.get("time_in_force", ""),
                "qty": o.get("qty") or o.get("notional") or "",
                "filled_qty": o.get("filled_qty", "0"),
                "filled_avg_price": (
                    round(float(filled_avg), 2) if filled_avg not in (None, "") else None
                ),
                "limit_price": (
                    round(float(limit_px), 2) if limit_px not in (None, "") else None
                ),
                "status": o.get("status", ""),
            }
        )

    return {
        "ok": True,
        "error": None,
        "endpoint": f"{base_url}/v2",
        "account": account_summary,
        "positions": positions,
        "orders": orders,
    }
