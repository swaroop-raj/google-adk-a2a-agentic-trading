"""Per-session fair-use rate limiting for public Streamlit hosting (F-02)."""

from __future__ import annotations

from collections import defaultdict, deque
import time

from .settings import get_settings

_SESSION_TURN_TIMESTAMPS: dict[str, deque[float]] = defaultdict(deque)
_SESSION_ORDER_COUNTS: dict[str, int] = defaultdict(int)


def check_and_record_session_turn(session_id: str, now_monotonic: float | None = None) -> tuple[bool, str]:
    """Enforce `MAX_TURNS_PER_10_MIN` per visitor session (`F-02` AC #4)."""
    cfg = get_settings()
    sid = (session_id or "default-session").strip()
    now = now_monotonic if now_monotonic is not None else time.monotonic()
    window_start = now - 600.0

    q = _SESSION_TURN_TIMESTAMPS[sid]
    while q and q[0] < window_start:
        q.popleft()

    if len(q) >= cfg.max_turns_per_10_min:
        return (
            False,
            (
                f"Session fair-use message limit reached ({cfg.max_turns_per_10_min} messages "
                "per 10 minutes). Wait briefly or start a new session to continue exploring."
            ),
        )
    q.append(now)
    return True, ""


def check_session_order_allowance(session_id: str) -> tuple[bool, str]:
    """Check whether `session_id` has remaining demo order allowance (`MAX_ORDERS_PER_SESSION`)."""
    cfg = get_settings()
    sid = (session_id or "default-session").strip()
    used = _SESSION_ORDER_COUNTS[sid]
    if used >= cfg.max_orders_per_session:
        return (
            False,
            (
                f"Session fair-use order limit reached ({cfg.max_orders_per_session} paper orders "
                "per session). Start a fresh demo session to test additional executions."
            ),
        )
    return True, ""


def record_session_order_committed(session_id: str) -> int:
    sid = (session_id or "default-session").strip()
    _SESSION_ORDER_COUNTS[sid] += 1
    return _SESSION_ORDER_COUNTS[sid]


def reset_session_rate_limits() -> None:
    _SESSION_TURN_TIMESTAMPS.clear()
    _SESSION_ORDER_COUNTS.clear()
