"""Append-Only SQLite WAL + SHA-256 Hash-Chained Immutable Audit Store.

Designed for lightweight local & Streamlit Community Cloud (`streamlit.io`) hosting:
  - Zero external server dependencies (`sqlite3` + `hashlib` from Python stdlib).
  - Concurrent multi-process safe across Streamlit (`:8501`), Advisory Silo (`:8001`),
    and Execution Silo (`:8002`) via `PRAGMA journal_mode=WAL` + `BEGIN IMMEDIATE`.
  - Database-level immutability enforced via `BEFORE UPDATE` and `BEFORE DELETE`
    SQL triggers that `RAISE(ABORT, ...)`.
  - Cryptographic tamper-evidence via `record_hash = SHA256(prev_hash || canonical_json)`.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from typing import Any

from .schemas import ImmutableAuditRecord

_REPO_ROOT = Path(__file__).resolve().parent.parent
GENESIS_HASH = "0" * 64


def resolve_writable_audit_db_path() -> Path:
    """Resolve a writable SQLite path for both local dev and Streamlit Community Cloud."""
    explicit = os.getenv("AUDIT_DB_PATH", "").strip()
    if explicit:
        path = Path(explicit)
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    preferred_dir = _REPO_ROOT / "data"
    try:
        preferred_dir.mkdir(parents=True, exist_ok=True)
        probe = preferred_dir / ".write_probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return preferred_dir / "immutable_audit.db"
    except OSError:
        # Fallback if container mounts repository directory read-only
        fallback_dir = Path(tempfile.gettempdir()) / "adk_wealth_audit"
        fallback_dir.mkdir(parents=True, exist_ok=True)
        return fallback_dir / "immutable_audit.db"


def _compute_record_hash(prev_hash: str, canonical_payload_json: str) -> str:
    digest = hashlib.sha256()
    digest.update(prev_hash.encode("utf-8"))
    digest.update(b"|")
    digest.update(canonical_payload_json.encode("utf-8"))
    return digest.hexdigest()


class ImmutableAuditStore:
    """Append-only, trigger-protected, SHA-256 hash-chained SQLite audit store."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self.db_path = Path(db_path) if db_path is not None else resolve_writable_audit_db_path()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=15.0,
            isolation_level=None,  # Manual transaction control for BEGIN IMMEDIATE
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=10000;")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS immutable_audit_log (
                        seq_id INTEGER PRIMARY KEY AUTOINCREMENT,
                        event_id TEXT UNIQUE NOT NULL,
                        timestamp_utc TEXT NOT NULL,
                        event_type TEXT NOT NULL,
                        correlation_id TEXT NOT NULL DEFAULT '',
                        client_id TEXT NOT NULL DEFAULT '',
                        session_id TEXT NOT NULL DEFAULT '',
                        human_name TEXT NOT NULL DEFAULT '',
                        agent_id TEXT NOT NULL DEFAULT '',
                        model_name TEXT NOT NULL DEFAULT '',
                        order_executed INTEGER NOT NULL DEFAULT 0,
                        payload_json TEXT NOT NULL,
                        prev_hash TEXT NOT NULL,
                        record_hash TEXT NOT NULL
                    );
                    """
                )
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_audit_session_ts
                    ON immutable_audit_log(session_id, seq_id DESC);
                    """
                )
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_audit_client_date
                    ON immutable_audit_log(client_id, timestamp_utc);
                    """
                )
                conn.execute(
                    """
                    CREATE TRIGGER IF NOT EXISTS prevent_audit_update
                    BEFORE UPDATE ON immutable_audit_log
                    BEGIN
                        SELECT RAISE(ABORT, 'Immutable Audit Trail: UPDATE operations are prohibited');
                    END;
                    """
                )
                conn.execute(
                    """
                    CREATE TRIGGER IF NOT EXISTS prevent_audit_delete
                    BEFORE DELETE ON immutable_audit_log
                    BEGIN
                        SELECT RAISE(ABORT, 'Immutable Audit Trail: DELETE operations are prohibited');
                    END;
                    """
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def append_record(self, record: ImmutableAuditRecord) -> dict[str, Any]:
        """Atomically chain and append an `ImmutableAuditRecord`."""
        payload_dict = record.model_dump(mode="json")
        canonical_json = json.dumps(payload_dict, sort_keys=True, separators=(",", ":"), default=str)

        is_executed_order = int(
            record.event_type == "ORDER_EXECUTION"
            and bool(record.execution.order_id)
            and record.execution.status.lower() not in ("blocked", "error", "rejected", "failed")
        )

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                row = conn.execute(
                    "SELECT record_hash FROM immutable_audit_log ORDER BY seq_id DESC LIMIT 1"
                ).fetchone()
                prev_hash = str(row["record_hash"]) if row else GENESIS_HASH
                record_hash = _compute_record_hash(prev_hash, canonical_json)

                cursor = conn.execute(
                    """
                    INSERT INTO immutable_audit_log (
                        event_id, timestamp_utc, event_type, correlation_id,
                        client_id, session_id, human_name, agent_id, model_name,
                        order_executed, payload_json, prev_hash, record_hash
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        record.event_id,
                        record.timestamp_utc,
                        record.event_type,
                        record.correlation_id,
                        record.identity.client_id,
                        record.identity.session_id,
                        record.identity.human_name or record.human_action.approver_name,
                        record.identity.agent_id,
                        record.identity.model_name,
                        is_executed_order,
                        canonical_json,
                        prev_hash,
                        record_hash,
                    ),
                )
                seq_id = cursor.lastrowid
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

        return {
            "seq_id": seq_id,
            "event_id": record.event_id,
            "prev_hash": prev_hash,
            "record_hash": record_hash,
        }

    def query_records(
        self,
        *,
        session_id: str | None = None,
        client_id: str | None = None,
        event_type: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        """Query immutable audit records (newest first) with parsed payloads."""
        clauses: list[str] = []
        params: list[Any] = []
        if session_id:
            clauses.append("session_id = ?")
            params.append(session_id)
        if client_id:
            clauses.append("client_id = ?")
            params.append(client_id)
        if event_type:
            clauses.append("event_type = ?")
            params.append(event_type)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(int(limit))

        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT seq_id, event_id, timestamp_utc, event_type, correlation_id,
                       client_id, session_id, human_name, agent_id, model_name,
                       order_executed, payload_json, prev_hash, record_hash
                FROM immutable_audit_log
                {where_sql}
                ORDER BY seq_id DESC
                LIMIT ?
                """,
                params,
            ).fetchall()

        results: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            item["payload"] = json.loads(item["payload_json"])
            results.append(item)
        return results

    def count_executed_trades_today(
        self,
        *,
        session_id: str | None = None,
        client_id: str | None = None,
        utc_date_prefix: str,
    ) -> int:
        """Count executed orders on `utc_date_prefix` ('YYYY-MM-DD') for Daily Trade Limit check."""
        clauses = ["order_executed = 1", "timestamp_utc LIKE ?"]
        params: list[Any] = [f"{utc_date_prefix}%"]
        if session_id:
            clauses.append("session_id = ?")
            params.append(session_id)
        elif client_id:
            clauses.append("client_id = ?")
            params.append(client_id)

        with self._connect() as conn:
            row = conn.execute(
                f"SELECT COUNT(*) AS cnt FROM immutable_audit_log WHERE {' AND '.join(clauses)}",
                params,
            ).fetchone()
        return int(row["cnt"]) if row else 0

    def verify_integrity(self) -> dict[str, Any]:
        """Recompute the entire SHA-256 hash chain from Genesis to detect any tampering."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT seq_id, event_id, payload_json, prev_hash, record_hash
                FROM immutable_audit_log
                ORDER BY seq_id ASC
                """
            ).fetchall()

        expected_prev = GENESIS_HASH
        head_hash = GENESIS_HASH
        for r in rows:
            if r["prev_hash"] != expected_prev:
                return {
                    "valid": False,
                    "total_records": len(rows),
                    "broken_at_seq_id": r["seq_id"],
                    "reason": f"prev_hash mismatch at seq_id={r['seq_id']}",
                    "head_hash": head_hash,
                }
            recomputed = _compute_record_hash(expected_prev, r["payload_json"])
            if recomputed != r["record_hash"]:
                return {
                    "valid": False,
                    "total_records": len(rows),
                    "broken_at_seq_id": r["seq_id"],
                    "reason": f"SHA-256 payload hash mismatch at seq_id={r['seq_id']}",
                    "head_hash": head_hash,
                }
            expected_prev = recomputed
            head_hash = recomputed

        return {
            "valid": True,
            "total_records": len(rows),
            "broken_at_seq_id": None,
            "reason": "All SHA-256 hash-chain links verified intact.",
            "head_hash": head_hash,
        }

    def get_latest_session_context(self) -> dict[str, Any]:
        """Return the most recently active `(client_id, session_id, human_name, max_trades_per_day)`."""
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT client_id, session_id, human_name, payload_json
                FROM immutable_audit_log
                WHERE session_id != '' AND session_id != 'default-session'
                ORDER BY seq_id DESC
                LIMIT 1
                """
            ).fetchone()
            prof_row = conn.execute(
                """
                SELECT payload_json
                FROM immutable_audit_log
                WHERE event_type IN ('INVESTOR_PROFILE_UPDATED', 'SESSION_CONSENT')
                ORDER BY seq_id DESC
                LIMIT 1
                """
            ).fetchone()

        ctx: dict[str, Any] = {
            "client_id": str(row["client_id"]) if row else "local-client",
            "session_id": str(row["session_id"]) if row else "default-session",
            "human_name": str(row["human_name"]) if row else "Investor",
            "risk_tolerance": "moderate",
            "max_trades_per_day": int(os.getenv("DEFAULT_MAX_TRADES_PER_DAY", "5")),
        }
        if prof_row:
            try:
                prof_payload = json.loads(prof_row["payload_json"])
                params = prof_payload.get("tool_call", {}).get("parameters", {})
                if params.get("max_trades_per_day") is not None:
                    ctx["max_trades_per_day"] = int(params["max_trades_per_day"])
                if params.get("risk_tolerance"):
                    ctx["risk_tolerance"] = str(params["risk_tolerance"]).strip().lower()
            except Exception:
                pass
        return ctx

    def get_latest_unconsumed_approval(
        self,
        *,
        symbol: str,
        side: str,
        quantity: float,
    ) -> dict[str, Any] | None:
        """Find the most recent unconsumed `TRADE_APPROVED` token matching `(symbol, side, quantity)`."""
        sym_up = symbol.strip().upper()
        side_lo = side.strip().lower()
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT correlation_id, payload_json
                FROM immutable_audit_log
                WHERE event_type = 'HUMAN_ACTION'
                ORDER BY seq_id DESC
                LIMIT 30
                """
            ).fetchall()
            executed_rows = conn.execute(
                """
                SELECT correlation_id
                FROM immutable_audit_log
                WHERE event_type = 'ORDER_EXECUTION' AND order_executed = 1 AND correlation_id != ''
                """
            ).fetchall()

        consumed_ids = {str(r["correlation_id"]) for r in executed_rows}
        for r in rows:
            corr_id = str(r["correlation_id"] or "")
            if corr_id and corr_id in consumed_ids:
                continue
            try:
                payload = json.loads(r["payload_json"])
            except Exception:
                continue
            ha = payload.get("human_action", {})
            if ha.get("action_type") != "TRADE_APPROVED":
                continue
            token = payload.get("tool_call", {}).get("response", {})
            if not isinstance(token, dict):
                continue
            if (
                str(token.get("symbol", "")).strip().upper() == sym_up
                and str(token.get("side", "")).strip().lower() == side_lo
                and abs(float(token.get("quantity", -1)) - float(quantity)) <= 1e-6
            ):
                return {
                    "token": token,
                    "reasoning": payload.get("reasoning", {}),
                    "max_trades_per_day": payload.get("tool_call", {})
                    .get("parameters", {})
                    .get("max_trades_per_day"),
                    "risk_tolerance": payload.get("tool_call", {})
                    .get("parameters", {})
                    .get("risk_tolerance"),
                }
        return None


_DEFAULT_STORE: ImmutableAuditStore | None = None


def get_audit_store() -> ImmutableAuditStore:
    """Return process-wide `ImmutableAuditStore` instance (re-resolving if `AUDIT_DB_PATH` changed)."""
    global _DEFAULT_STORE
    desired_path = resolve_writable_audit_db_path()
    if _DEFAULT_STORE is None or _DEFAULT_STORE.db_path != desired_path:
        _DEFAULT_STORE = ImmutableAuditStore(desired_path)
    return _DEFAULT_STORE
