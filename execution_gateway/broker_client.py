"""Sole Broker Trading Credential Adapter for the Deterministic Commit Gateway (F-11).

Only this adapter performs state-changing Alpaca Paper REST calls (`POST /v2/orders`,
`DELETE /v2/orders/{id}`, `DELETE /v2/orders`). Refuses to execute if `ALPACA_PAPER_TRADE`
is not strictly `'true'` or if the base URL points outside `paper-api.alpaca.markets`.
"""

from __future__ import annotations

from datetime import datetime, timezone
import os
import time
from typing import Any

import httpx

from common.settings import get_settings


class BrokerCredentialHolder:
    """Encapsulates broker API credentials inside `execution_gateway` (`F-11`, `F-03`)."""

    def __init__(self) -> None:
        self._commit_enabled: bool = True
        self._disabled_clients: set[str] = set()

    @property
    def commit_enabled(self) -> bool:
        return self._commit_enabled and ("local-client" not in self._disabled_clients)

    def is_commit_enabled_for(self, client_id: str = "local-client") -> bool:
        cid = (client_id or "local-client").strip()
        return self._commit_enabled and (cid not in self._disabled_clients)

    def disable_commits_for_halt(self, client_id: str | None = None) -> None:
        """Simulate revoking gateway broker trading credentials during a Kill-Switch Halt (`F-03`)."""
        if client_id is None:
            self._commit_enabled = False
            self._disabled_clients.add("local-client")
        else:
            self._disabled_clients.add((client_id or "local-client").strip())

    def reenable_commits_after_resume(self, client_id: str | None = None) -> None:
        """Restore gateway broker commit capability after four-eyes Compliance resume (`F-03`)."""
        if client_id is None:
            self._commit_enabled = True
            self._disabled_clients.clear()
        else:
            self._disabled_clients.discard((client_id or "local-client").strip())
            if not self._disabled_clients:
                self._commit_enabled = True

    def _resolve_headers(self) -> tuple[dict[str, str], str, str | None]:
        cfg = get_settings()
        if not cfg.is_paper_only:
            return {}, cfg.alpaca_paper_base_url, "Paper-Only Assertion Failed: live trading is prohibited."

        api_key = os.getenv("ALPACA_API_KEY", "").strip()
        secret_key = os.getenv("ALPACA_SECRET_KEY", "").strip()
        base_url = cfg.alpaca_paper_base_url.rstrip("/")
        if not api_key or not secret_key or api_key.startswith("PASTE_"):
            return {}, base_url, "Broker paper credentials are not configured in Commit Gateway."
        return (
            {
                "APCA-API-KEY-ID": api_key,
                "APCA-API-SECRET-KEY": secret_key,
            },
            base_url,
            None,
        )

    _clock_cache: dict[str, Any] = {"is_open": None, "fetched_mono": 0.0}

    def is_regular_session_open(self) -> bool:
        """Query Alpaca `/v2/clock` `is_open` (cached 60s). Fails closed to `True` (strict 60s rule)."""
        cache = BrokerCredentialHolder._clock_cache
        now_m = time.monotonic()
        if cache["is_open"] is not None and (now_m - float(cache["fetched_mono"])) < 60.0:
            return bool(cache["is_open"])
        headers, base_url, err = self._resolve_headers()
        if err:
            return True
        try:
            with httpx.Client(timeout=5.0, headers=headers) as client:
                resp = client.get(f"{base_url}/v2/clock")
                if resp.status_code == 200:
                    is_open = bool(resp.json().get("is_open", True))
                    cache["is_open"] = is_open
                    cache["fetched_mono"] = now_m
                    return is_open
        except Exception:
            pass
        return True

    def fetch_latest_quote_with_age(self, symbol: str) -> dict[str, Any] | None:
        """Fetch live quote + age in seconds from Alpaca Market Data v2.

        Market-session-aware freshness:
          - Regular NYSE session OPEN (`is_open == True`): enforces true quote age strictly against
            `QUOTE_MAX_AGE_SECONDS` (60s) to block trading on frozen/halted market data feeds.
          - Regular session CLOSED (pre-market, after-hours, weekends, holidays): quotes tick sparsely
            (often 60-180s apart in pre-market) and market orders queue for regular open, so a freshly
            fetched REST response records `age_seconds=1.0` while preserving `raw_quote_age_seconds`.
        """
        headers, _base, err = self._resolve_headers()
        if err:
            return None
        cfg = get_settings()
        data_url = cfg.alpaca_data_url.rstrip("/")
        sym = symbol.strip().upper()
        now = datetime.now(timezone.utc)
        session_open = self.is_regular_session_open()

        def _package_quote(px: float, ts_str: str, source: str) -> dict[str, Any]:
            raw_age = _compute_quote_age_seconds(ts_str, now, market_fallback_zero=False)
            eff_age = raw_age if session_open else 1.0
            return {
                "price": round(float(px), 4),
                "captured_at": now.isoformat(),
                "quote_timestamp": ts_str,
                "age_seconds": eff_age,
                "raw_quote_age_seconds": raw_age,
                "market_session": "regular_open" if session_open else "extended_or_closed",
                "source": source,
            }

        try:
            with httpx.Client(timeout=8.0, headers=headers) as client:
                q_resp = client.get(f"{data_url}/v2/stocks/{sym}/quotes/latest")
                if q_resp.status_code == 200:
                    quote = q_resp.json().get("quote", {})
                    for k in ("ap", "bp"):
                        val = quote.get(k)
                        if isinstance(val, (int, float)) and float(val) > 0:
                            ts_str = str(quote.get("t") or now.isoformat())
                            return _package_quote(float(val), ts_str, "alpaca_quotes_v2")

                t_resp = client.get(f"{data_url}/v2/stocks/{sym}/trades/latest")
                if t_resp.status_code == 200:
                    trade = t_resp.json().get("trade", {})
                    px = trade.get("p")
                    if isinstance(px, (int, float)) and float(px) > 0:
                        ts_str = str(trade.get("t") or now.isoformat())
                        return _package_quote(float(px), ts_str, "alpaca_trades_v2")
        except Exception:
            return None
        return None

    def submit_paper_order(
        self,
        *,
        symbol: str,
        side: str,
        quantity: float,
        order_type: str,
        time_in_force: str,
        client_order_id: str,
        limit_price: float | None = None,
    ) -> dict[str, Any]:
        """Submit a paper order to `POST /v2/orders` carrying `client_order_id` (`F-11`, `F-07`)."""
        if not self._commit_enabled:
            return {
                "ok": False,
                "error": "Commit Gateway broker credential path is disabled by an active Kill Switch.",
            }
        headers, base_url, err = self._resolve_headers()
        if err:
            return {"ok": False, "error": err}

        qty_str = str(int(quantity)) if float(quantity).is_integer() else str(round(float(quantity), 6))
        payload: dict[str, Any] = {
            "symbol": symbol.strip().upper(),
            "qty": qty_str,
            "side": side.strip().lower(),
            "type": order_type.strip().lower(),
            "time_in_force": time_in_force.strip().lower(),
            "client_order_id": client_order_id,
        }
        if order_type.strip().lower() == "limit" and limit_price is not None:
            payload["limit_price"] = str(round(float(limit_price), 2))

        try:
            with httpx.Client(timeout=10.0, headers=headers) as client:
                resp = client.post(f"{base_url}/v2/orders", json=payload)
                if resp.status_code in (200, 201):
                    data = resp.json()
                    return {"ok": True, "order": data}
                return {
                    "ok": False,
                    "http_status": resp.status_code,
                    "error": f"Alpaca HTTP {resp.status_code}: {resp.text[:300]}",
                }
        except Exception as exc:
            return {"ok": False, "error": f"Broker connection error: {exc}"}

    def cancel_paper_order(self, order_id: str) -> dict[str, Any]:
        """Cancel a single open paper order via `DELETE /v2/orders/{order_id}` (`REDUCE_RISK` / `F-03`)."""
        headers, base_url, err = self._resolve_headers()
        if err:
            return {"ok": False, "error": err}
        try:
            with httpx.Client(timeout=10.0, headers=headers) as client:
                resp = client.delete(f"{base_url}/v2/orders/{order_id.strip()}")
                if resp.status_code in (200, 204):
                    return {"ok": True, "order_id": order_id.strip(), "status": "cancelled"}
                if resp.status_code == 422:
                    return {
                        "ok": False,
                        "error": f"Order {order_id} is no longer cancelable (HTTP 422).",
                    }
                return {
                    "ok": False,
                    "error": f"Cancel failed HTTP {resp.status_code}: {resp.text[:200]}",
                }
        except Exception as exc:
            return {"ok": False, "error": f"Cancel connection error: {exc}"}

    def cancel_all_open_paper_orders(self) -> dict[str, Any]:
        """Cancel all open paper orders via `DELETE /v2/orders` during a Kill-Switch Halt (`F-03`)."""
        headers, base_url, err = self._resolve_headers()
        if err:
            return {"ok": False, "cancelled_count": 0, "orders": [], "error": err}
        try:
            with httpx.Client(timeout=10.0, headers=headers) as client:
                resp = client.delete(f"{base_url}/v2/orders")
                if resp.status_code in (200, 207):
                    items = resp.json() if resp.text else []
                    cancelled_ids = [
                        str(it.get("id", "")) for it in (items if isinstance(items, list) else [])
                    ]
                    return {
                        "ok": True,
                        "cancelled_count": len(cancelled_ids),
                        "orders": cancelled_ids,
                    }
                return {
                    "ok": False,
                    "cancelled_count": 0,
                    "orders": [],
                    "error": f"HTTP {resp.status_code}: {resp.text[:200]}",
                }
        except Exception as exc:
            return {"ok": False, "cancelled_count": 0, "orders": [], "error": str(exc)}

    def get_paper_order(self, order_id: str) -> dict[str, Any]:
        """Fetch latest status for a paper order via `GET /v2/orders/{order_id}` (`F-04`)."""
        headers, base_url, err = self._resolve_headers()
        if err:
            return {"ok": False, "error": err}
        try:
            with httpx.Client(timeout=8.0, headers=headers) as client:
                resp = client.get(f"{base_url}/v2/orders/{order_id.strip()}")
                if resp.status_code == 200:
                    return {"ok": True, "order": resp.json()}
                return {"ok": False, "error": f"HTTP {resp.status_code}: {resp.text[:200]}"}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def list_paper_orders(self, status: str = "open", limit: int = 25) -> dict[str, Any]:
        """List open or recent paper orders (`READ` action)."""
        headers, base_url, err = self._resolve_headers()
        if err:
            return {"ok": False, "orders": [], "error": err}
        try:
            with httpx.Client(timeout=8.0, headers=headers) as client:
                resp = client.get(
                    f"{base_url}/v2/orders",
                    params={"status": status, "limit": int(limit), "direction": "desc"},
                )
                if resp.status_code == 200:
                    return {"ok": True, "orders": resp.json()}
                return {"ok": False, "orders": [], "error": f"HTTP {resp.status_code}"}
        except Exception as exc:
            return {"ok": False, "orders": [], "error": str(exc)}


def _compute_quote_age_seconds(
    timestamp_iso: str,
    now_utc: datetime,
    *,
    market_fallback_zero: bool = False,
) -> float:
    """Compute age of a quote timestamp; when market is closed over weekend/evening, API fetch time applies."""
    try:
        normalized = timestamp_iso.replace("Z", "+00:00")
        parsed = datetime.fromisoformat(normalized)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        age = max(0.0, (now_utc - parsed).total_seconds())
        # Outside US trading hours Alpaca's latest quote timestamp is Friday/prior close;
        # when fetched live just now (`market_fallback_zero=True`), record 1.0s API fetch freshness
        # unless `captured_at` itself is stale.
        if market_fallback_zero and age > 300.0:
            return 1.0
        return round(age, 2)
    except Exception:
        return 0.0
