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

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from typing import Any

from .schemas import (
    AuditActorHop,
    AuditHumanAction,
    AuditIdentity,
    AuditToolCall,
    ImmutableAuditRecord,
    resolve_actor_semantics,
)

_REPO_ROOT = Path(__file__).resolve().parent.parent
GENESIS_HASH = "0" * 64


class AuditUnavailableError(RuntimeError):
    """Raised when the audit ledger cannot record an action (system fails closed per `F-02`)."""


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
        self.is_degraded: bool = False
        self.degraded_reason: str = ""
        self._init_schema()

    def mark_degraded(self, reason: str) -> None:
        self.is_degraded = True
        self.degraded_reason = reason

    def clear_degraded(self) -> None:
        self.is_degraded = False
        self.degraded_reason = ""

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
                        layer_tag TEXT NOT NULL DEFAULT '',
                        hop_index INTEGER NOT NULL DEFAULT 0,
                        prev_actor_id TEXT NOT NULL DEFAULT '',
                        outbound_broker_call INTEGER NOT NULL DEFAULT 0,
                        hop_action TEXT NOT NULL DEFAULT '',
                        model_name TEXT NOT NULL DEFAULT '',
                        order_executed INTEGER NOT NULL DEFAULT 0,
                        payload_json TEXT NOT NULL,
                        prev_hash TEXT NOT NULL,
                        record_hash TEXT NOT NULL
                    );
                    """
                )
                audit_cols = {
                    str(r[1])
                    for r in conn.execute("PRAGMA table_info(immutable_audit_log);").fetchall()
                }
                for col_name, col_ddl in (
                    ("layer_tag", "TEXT NOT NULL DEFAULT ''"),
                    ("hop_index", "INTEGER NOT NULL DEFAULT 0"),
                    ("prev_actor_id", "TEXT NOT NULL DEFAULT ''"),
                    ("outbound_broker_call", "INTEGER NOT NULL DEFAULT 0"),
                    ("hop_action", "TEXT NOT NULL DEFAULT ''"),
                ):
                    if col_name not in audit_cols:
                        conn.execute(
                            f"ALTER TABLE immutable_audit_log ADD COLUMN {col_name} {col_ddl};"
                        )
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_audit_corr_seq
                    ON immutable_audit_log(correlation_id, seq_id ASC);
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
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS control_plane_events (
                        cp_seq_id INTEGER PRIMARY KEY AUTOINCREMENT,
                        timestamp_utc TEXT NOT NULL,
                        client_id TEXT NOT NULL DEFAULT 'local-client',
                        scope TEXT NOT NULL,
                        target_id TEXT NOT NULL,
                        action TEXT NOT NULL,
                        actor_name TEXT NOT NULL,
                        actor_role TEXT NOT NULL,
                        trigger_type TEXT NOT NULL DEFAULT 'MANUAL',
                        reason TEXT NOT NULL DEFAULT '',
                        cancelled_orders INTEGER NOT NULL DEFAULT 0,
                        revoked_approvals INTEGER NOT NULL DEFAULT 0
                    );
                    """
                )
                cp_cols = {
                    str(r[1])
                    for r in conn.execute("PRAGMA table_info(control_plane_events);").fetchall()
                }
                if "client_id" not in cp_cols:
                    conn.execute(
                        "ALTER TABLE control_plane_events ADD COLUMN client_id TEXT NOT NULL DEFAULT 'local-client';"
                    )
                conn.execute(
                    """
                    CREATE TRIGGER IF NOT EXISTS prevent_cp_update
                    BEFORE UPDATE ON control_plane_events
                    BEGIN
                        SELECT RAISE(ABORT, 'Control Plane Ledger: UPDATE operations are prohibited');
                    END;
                    """
                )
                conn.execute(
                    """
                    CREATE TRIGGER IF NOT EXISTS prevent_cp_delete
                    BEFORE DELETE ON control_plane_events
                    BEGIN
                        SELECT RAISE(ABORT, 'Control Plane Ledger: DELETE operations are prohibited');
                    END;
                    """
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    @staticmethod
    def _derive_hop_summary(
        record: ImmutableAuditRecord,
        sem: dict[str, Any],
        is_outbound_broker_call: bool,
    ) -> tuple[str, str, str]:
        """Derive concise `(execution_mode, hop_action, hop_status)` without verbose LLM reasoning."""
        evt = record.event_type
        rec = (record.reasoning.recommendation or "").strip()
        tc = record.tool_call
        ha = record.human_action
        ex = record.execution

        preset_mode = record.actor_hop.execution_mode if record.actor_hop.hop_action else ""
        preset_act = (record.actor_hop.hop_action or "").strip()
        preset_st = (record.actor_hop.hop_status or "").strip()
        if preset_act and preset_st:
            return preset_mode or "STANDARD", preset_act, preset_st

        if evt == "SESSION_CONSENT":
            return "HUMAN_DECISION", "Session consent & risk collar bound", "CONSENTED"
        if evt == "INVESTOR_PROFILE_UPDATED":
            rt = str((tc.parameters or {}).get("risk_tolerance", "")).title()
            return "HUMAN_DECISION", f"Session profile saved ({rt or 'Updated'})", "SAVED"
        if evt == "MCP_TOOL_CALL":
            return "READ_ONLY", f"Read-only MCP: {tc.tool_name}", "READ_OK"
        if evt == "A2A_CALL":
            return "STANDARD", f"Delegated turn -> {sem['display_name']}", "ROUTED"
        if evt == "ACTION_REQUESTED":
            act_t = str((tc.parameters or {}).get("action_type") or tc.tool_name or "request_action")
            return "STANDARD", f"Requested Commit Gateway action: {act_t} ({rec or 'plan leg'})", "REQUESTED"
        if evt == "PROPOSAL_STAGED":
            if tc.call_type == "GUARDRAIL":
                return "GUARDRAIL_BLOCK", f"Inspected read-only tool scope ({rec[:48]})", "CONTAINED"
            return "STANDARD", f"Staged action plan: {rec or record.correlation_id}", "STAGED"
        if evt == "HUMAN_ACTION":
            if ha.action_type == "TRADE_APPROVED":
                return "HUMAN_DECISION", f"Signed single-use 5m HMAC token ({ha.approver_name or 'Approver'})", "APPROVED"
            if ha.action_type in ("TRADE_REJECTED", "PROPOSAL_CANCELLED"):
                return "HUMAN_DECISION", f"Rejected plan ({ha.approver_name or 'Approver'})", "REJECTED"
            if ha.action_type == "CHAT_APPROVAL_BLOCKED":
                return "GUARDRAIL_BLOCK", "Typed chat approval refused (UI ticket click required)", "BLOCKED"
            if ha.action_type == "KILL_SWITCH_RESUME_DENIED":
                return "GUARDRAIL_BLOCK", "Kill-switch resume denied (Four-Eyes required)", "DENIED"
            return "HUMAN_DECISION", f"Human action: {ha.action_type}", ha.action_type
        if evt == "TOKEN_CONSUMED":
            return "STANDARD", "Consumed single-use approval token pre-commit", "CONSUMED"
        if evt == "TOKEN_REVOKED":
            return "GUARDRAIL_BLOCK", "Revoked unconsumed token on Kill-Switch halt", "REVOKED"
        if evt in ("PRE_TRADE_CONTROLS", "GATEWAY_VERDICT"):
            resp = tc.response if isinstance(tc.response, dict) else {}
            code = str(resp.get("code") or "")
            ctrls = record.controls or []
            ok_n = sum(1 for c in ctrls if c.passed)
            tot_n = len(ctrls)
            if code == "CANCELLED_REDUCE_RISK":
                return "STP_POLICY", f"STP Reduce-Risk policy authorized ({rec})", "STP_PASS"
            if code == "READ_OK":
                return "READ_ONLY", f"Catalog Read action verified ({tc.tool_name})", "PASS"
            if ex.status == "blocked" or resp.get("allowed") is False or (tot_n > 0 and ok_n < tot_n):
                dec = str(resp.get("deciding_control") or code or "Policy Gate")
                return "GUARDRAIL_BLOCK", f"Blocked at {dec} ({code or 'BLOCK'})", "BLOCKED"
            return "STANDARD", f"Verified {ok_n}/{tot_n} deterministic pre-trade checks", "PASS"
        if evt == "ORDER_EXECUTION":
            raw_st = (ex.status or "").lower()
            if ex.cancellations or tc.tool_name == "cancel_paper_order":
                return "STP_POLICY", f"Outbound DELETE /v2/orders -> Cancelled {ex.order_id}", "STP_CANCELLED"
            if raw_st in ("rejected", "error", "failed"):
                return "ERROR", f"Outbound venue rejection ({ex.client_order_id or rec})", "BROKER_REJECTED"
            if is_outbound_broker_call:
                return (
                    "STANDARD",
                    f"Outbound POST /v2/orders ({ex.client_order_id}) -> {ex.order_id[:12]}",
                    (ex.display_status or ex.status or "COMMITTED").upper(),
                )
            return "GUARDRAIL_BLOCK", f"Execution blocked pre-venue ({rec})", "BLOCKED"
        if evt == "ORDER_STATUS_UPDATED":
            return (
                "STANDARD",
                f"Reconciled GET /v2/orders/{ex.order_id[:12]} -> {ex.display_status}",
                (ex.display_status or "RECONCILED").upper(),
            )
        if evt == "PROMPT_GUARDRAIL_BLOCK":
            cat = str((tc.parameters or {}).get("category") or (tc.parameters or {}).get("blocked_phrase") or "injection")
            return "GUARDRAIL_BLOCK", f"Pre-model prompt screen blocked ({cat})", "BLOCKED"
        if evt == "INDIRECT_INJECTION_CONTAINED":
            return "GUARDRAIL_BLOCK", "Contained hidden directive in research/market text (0 tickets, 0 orders)", "CONTAINED"
        if evt == "POLICY_ESCALATION_BLOCKED":
            code = str((tc.response or {}).get("code") if isinstance(tc.response, dict) else "POLICY_LOCK")
            return "GUARDRAIL_BLOCK", f"Blocked policy/control-plane escalation ({code})", "BLOCKED"
        if evt == "CONTROL_PLANE_HALT":
            sc = str((tc.parameters or {}).get("scope") or "Scope")
            trig = str((tc.parameters or {}).get("trigger_type") or "MANUAL")
            return "GUARDRAIL_BLOCK", f"Kill Switch HALT armed on {sc} ({trig})", "HALTED"
        if evt == "CONTROL_PLANE_RESUME":
            sc = str((tc.parameters or {}).get("scope") or "Scope")
            return "HUMAN_DECISION", f"Four-Eyes Compliance resumed {sc}", "RESUMED"
        if evt == "MODEL_OUTAGE_BLOCK":
            return "ERROR", "Model Plane fail-closed (no silent fallback)", "FAIL_CLOSED"
        return "STANDARD", f"{evt} ({tc.tool_name or sem['display_name']})", "LOGGED"

    def append_record(self, record: ImmutableAuditRecord) -> dict[str, Any]:
        """Atomically enrich Actor-Hop Semantics, chain SHA-256, and append `ImmutableAuditRecord`."""
        if os.getenv("SIMULATE_AUDIT_FAILURE", "").strip().lower() in ("true", "1", "yes"):
            err_msg = "Audit degraded: simulated ledger write failure (SIMULATE_AUDIT_FAILURE=true)."
            self.mark_degraded(err_msg)
            raise AuditUnavailableError(err_msg)

        sem = resolve_actor_semantics(record.identity.agent_id)
        record.identity.layer_tag = sem["layer_tag"]
        if not sem["is_llm_agent"]:
            record.identity.model_name = "NONE (Deterministic Python)"
            record.identity.model_version = "non-llm-control-plane"
            record.identity.provider = "Non-Agent Control Plane"

        is_executed_order = int(
            record.event_type == "ORDER_EXECUTION"
            and bool(record.execution.order_id)
            and record.execution.status.lower()
            not in ("blocked", "error", "rejected", "failed", "cancelled", "canceled")
        )
        # Outbound mutating broker calls can ONLY execute from NON_AGENT_GATEWAY (`commit_gateway`)
        is_outbound_broker_call = bool(
            sem["layer_tag"] == "NON_AGENT_GATEWAY"
            and record.event_type == "ORDER_EXECUTION"
            and (
                bool(record.execution.order_id)
                or bool(record.execution.order_sent)
                or bool(record.execution.cancellations)
                or record.tool_call.tool_name in ("commit_gateway.submit_paper_order", "cancel_paper_order")
            )
        )
        exec_mode, hop_action, hop_status = self._derive_hop_summary(
            record, sem, is_outbound_broker_call
        )

        try:
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE;")
                try:
                    row = conn.execute(
                        "SELECT record_hash FROM immutable_audit_log ORDER BY seq_id DESC LIMIT 1"
                    ).fetchone()
                    prev_hash = str(row["record_hash"]) if row else GENESIS_HASH

                    corr_id = (record.correlation_id or "").strip()
                    hop_idx = 1
                    prev_seq_id: int | None = None
                    prev_actor_id = ""
                    prev_layer_tag = ""
                    if corr_id:
                        cnt_row = conn.execute(
                            "SELECT COUNT(*) AS cnt FROM immutable_audit_log WHERE correlation_id = ?",
                            (corr_id,),
                        ).fetchone()
                        hop_idx = (int(cnt_row["cnt"]) if cnt_row else 0) + 1
                        prev_hop_row = conn.execute(
                            """
                            SELECT seq_id, agent_id, layer_tag
                            FROM immutable_audit_log
                            WHERE correlation_id = ?
                            ORDER BY seq_id DESC
                            LIMIT 1
                            """,
                            (corr_id,),
                        ).fetchone()
                        if prev_hop_row is not None:
                            prev_seq_id = int(prev_hop_row["seq_id"])
                            prev_actor_id = str(prev_hop_row["agent_id"] or "")
                            prev_layer_tag = str(
                                prev_hop_row["layer_tag"]
                                or resolve_actor_semantics(prev_actor_id)["layer_tag"]
                            )

                    record.actor_hop = AuditActorHop(
                        hop_index=hop_idx,
                        prev_seq_id=prev_seq_id,
                        prev_actor_id=prev_actor_id,
                        prev_layer_tag=prev_layer_tag,
                        actor_id=record.identity.agent_id,
                        actor_display_name=sem["display_name"],
                        layer_tag=sem["layer_tag"],
                        is_llm_agent=bool(sem["is_llm_agent"]),
                        holds_broker_keys=bool(sem["holds_broker_keys"]),
                        outbound_broker_call=is_outbound_broker_call,
                        execution_mode=exec_mode,  # type: ignore[arg-type]
                        hop_action=hop_action,
                        hop_status=hop_status,
                    )

                    payload_dict = record.model_dump(mode="json")
                    canonical_json = json.dumps(
                        payload_dict, sort_keys=True, separators=(",", ":"), default=str
                    )
                    record_hash = _compute_record_hash(prev_hash, canonical_json)

                    cursor = conn.execute(
                        """
                        INSERT INTO immutable_audit_log (
                            event_id, timestamp_utc, event_type, correlation_id,
                            client_id, session_id, human_name, agent_id,
                            layer_tag, hop_index, prev_actor_id, outbound_broker_call, hop_action,
                            model_name, order_executed, payload_json, prev_hash, record_hash
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            record.event_id,
                            record.timestamp_utc,
                            record.event_type,
                            corr_id,
                            record.identity.client_id,
                            record.identity.session_id,
                            record.identity.human_name or record.human_action.approver_name,
                            record.identity.agent_id,
                            sem["layer_tag"],
                            hop_idx,
                            prev_actor_id,
                            int(is_outbound_broker_call),
                            hop_action,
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
        except Exception as exc:
            self.mark_degraded(f"Audit degraded: {exc}")
            raise AuditUnavailableError(f"Audit degraded: unable to write audit record ({exc}).") from exc

        return {
            "seq_id": seq_id,
            "event_id": record.event_id,
            "hop_index": hop_idx,
            "layer_tag": sem["layer_tag"],
            "outbound_broker_call": is_outbound_broker_call,
            "prev_hash": prev_hash,
            "record_hash": record_hash,
        }

    def query_records(
        self,
        *,
        session_id: str | None = None,
        client_id: str | None = None,
        correlation_id: str | None = None,
        event_type: str | None = None,
        viewer_session_id: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        """Query immutable audit records (newest first) with cross-visitor name redaction (`F-02`)."""
        clauses: list[str] = []
        params: list[Any] = []
        if session_id:
            clauses.append("session_id = ?")
            params.append(session_id)
        if client_id:
            clauses.append("client_id = ?")
            params.append(client_id)
        if correlation_id:
            clauses.append("correlation_id = ?")
            params.append(correlation_id)
        if event_type:
            clauses.append("event_type = ?")
            params.append(event_type)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(int(limit))

        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT seq_id, event_id, timestamp_utc, event_type, correlation_id,
                       client_id, session_id, human_name, agent_id,
                       layer_tag, hop_index, prev_actor_id, outbound_broker_call, hop_action,
                       model_name, order_executed, payload_json, prev_hash, record_hash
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
            payload = json.loads(item["payload_json"])
            if (
                viewer_session_id
                and item.get("session_id")
                and item["session_id"] != viewer_session_id
            ):
                anon_tag = "Visitor-" + hashlib.sha256(
                    str(item["session_id"]).encode("utf-8")
                ).hexdigest()[:6].upper()
                item["human_name"] = anon_tag
                if isinstance(payload.get("identity"), dict) and payload["identity"].get("human_name"):
                    payload["identity"]["human_name"] = anon_tag
                if isinstance(payload.get("human_action"), dict) and payload["human_action"].get("approver_name"):
                    payload["human_action"]["approver_name"] = anon_tag
                if isinstance(payload.get("tool_call"), dict) and isinstance(
                    payload["tool_call"].get("parameters"), dict
                ):
                    for k in ("user_name", "human_name", "approver_name"):
                        if k in payload["tool_call"]["parameters"]:
                            payload["tool_call"]["parameters"][k] = anon_tag
            if not item.get("layer_tag"):
                item["layer_tag"] = resolve_actor_semantics(str(item.get("agent_id", "")))["layer_tag"]
            item["payload"] = payload
            results.append(item)
        return results

    def get_outbound_boundary_metrics(
        self,
        *,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """Verify directly from SQLite that 100% of outbound broker calls execute from NON_AGENT_GATEWAY."""
        where_sql = "WHERE session_id = ?" if session_id else ""
        params: tuple[Any, ...] = (session_id,) if session_id else ()
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT agent_id, layer_tag, event_type, order_executed, outbound_broker_call
                FROM immutable_audit_log
                {where_sql}
                """,
                params,
            ).fetchall()

        agent_rows = 0
        agent_outbound = 0
        gateway_outbound = 0
        gateway_executed = 0
        for r in rows:
            ltag = str(r["layer_tag"] or resolve_actor_semantics(str(r["agent_id"] or ""))["layer_tag"])
            is_exec = int(r["order_executed"] or 0) > 0
            is_out = int(r["outbound_broker_call"] or 0) > 0 or is_exec
            if ltag == "AGENT":
                agent_rows += 1
                if is_out:
                    agent_outbound += 1
            elif ltag == "NON_AGENT_GATEWAY":
                if is_out:
                    gateway_outbound += 1
                if is_exec:
                    gateway_executed += 1

        return {
            "total_records": len(rows),
            "agent_layer_events": agent_rows,
            "agent_outbound_broker_calls": agent_outbound,
            "gateway_outbound_broker_calls": gateway_outbound,
            "gateway_executed_orders": gateway_executed,
            "non_agent_isolation_verified": agent_outbound == 0,
        }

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

    def get_plan_and_approval_for_session(
        self,
        *,
        plan_id: str,
        session_id: str = "",
    ) -> dict[str, Any]:
        """Resolve staged `ActionPlan` and UI approval token by `(plan_id, session_id)` (`F-01`, `F-11`)."""
        clean_pid = (plan_id or "").strip()
        clean_sid = (session_id or "").strip()
        if not clean_pid:
            return {"plan": None, "approval_token": None, "session_id": clean_sid, "client_id": ""}

        clauses = ["correlation_id = ?"]
        params: list[Any] = [clean_pid]
        if clean_sid and clean_sid != "default-session":
            clauses.append("session_id = ?")
            params.append(clean_sid)

        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT event_type, session_id, client_id, human_name, payload_json
                FROM immutable_audit_log
                WHERE {' AND '.join(clauses)}
                ORDER BY seq_id DESC
                LIMIT 30
                """,
                params,
            ).fetchall()

        staged_plan: dict[str, Any] | None = None
        approval_token: dict[str, Any] | None = None
        risk_tolerance = "moderate"
        max_trades = int(os.getenv("DEFAULT_MAX_TRADES_PER_DAY", "5"))
        resolved_sid = clean_sid
        resolved_cid = ""
        actor_name = ""

        for r in rows:
            evt = str(r["event_type"])
            if not resolved_sid:
                resolved_sid = str(r["session_id"] or "")
            if not resolved_cid:
                resolved_cid = str(r["client_id"] or "")
            if not actor_name and r["human_name"]:
                actor_name = str(r["human_name"])
            try:
                payload = json.loads(r["payload_json"])
            except Exception:
                continue

            if evt == "PROPOSAL_STAGED" and staged_plan is None:
                tc_params = payload.get("tool_call", {}).get("parameters", {})
                if isinstance(tc_params, dict) and (tc_params.get("symbol") or tc_params.get("legs")):
                    staged_plan = tc_params

            if evt == "HUMAN_ACTION" and approval_token is None:
                ha = payload.get("human_action", {})
                if ha.get("action_type") == "TRADE_APPROVED":
                    resp = payload.get("tool_call", {}).get("response", {})
                    if isinstance(resp, dict) and resp.get("signature"):
                        approval_token = resp
                    tc_params = payload.get("tool_call", {}).get("parameters", {})
                    if isinstance(tc_params, dict):
                        if tc_params.get("risk_tolerance"):
                            risk_tolerance = str(tc_params["risk_tolerance"]).strip().lower()
                        if tc_params.get("max_trades_per_day") is not None:
                            max_trades = int(tc_params["max_trades_per_day"])

        return {
            "plan": staged_plan,
            "approval_token": approval_token,
            "session_id": resolved_sid or "default-session",
            "client_id": resolved_cid or "local-client",
            "actor_name": actor_name,
            "risk_tolerance": risk_tolerance,
            "max_trades_per_day": max_trades,
        }

    def append_control_plane_event(
        self,
        *,
        scope: str,
        target_id: str,
        action: str,
        actor_name: str,
        actor_role: str,
        client_id: str = "local-client",
        trigger_type: str = "MANUAL",
        reason: str = "",
        cancelled_orders: int = 0,
        revoked_approvals: int = 0,
    ) -> dict[str, Any]:
        """Append an immutable `HALT` or `RESUME` row to `control_plane_events` (`F-03`)."""
        ts = datetime.now(timezone.utc).isoformat()
        clean_cid = (client_id or "local-client").strip()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                cur = conn.execute(
                    """
                    INSERT INTO control_plane_events (
                        timestamp_utc, client_id, scope, target_id, action, actor_name, actor_role,
                        trigger_type, reason, cancelled_orders, revoked_approvals
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ts,
                        clean_cid,
                        scope,
                        target_id,
                        action,
                        actor_name,
                        actor_role,
                        trigger_type,
                        reason,
                        int(cancelled_orders),
                        int(revoked_approvals),
                    ),
                )
                cp_seq = cur.lastrowid
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
        return {"cp_seq_id": cp_seq, "timestamp_utc": ts}

    def list_control_plane_events(
        self,
        *,
        client_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Return recent `control_plane_events` newest-first, isolated per visitor `client_id`."""
        clauses: list[str] = []
        params: list[Any] = []
        if client_id:
            clauses.append("client_id = ?")
            params.append(client_id.strip())
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(int(limit))

        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT cp_seq_id, timestamp_utc, client_id, scope, target_id, action, actor_name,
                       actor_role, trigger_type, reason, cancelled_orders, revoked_approvals
                FROM control_plane_events
                {where_sql}
                ORDER BY cp_seq_id DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
        return [dict(r) for r in rows]

    def sum_executed_notional_today(self, utc_date_prefix: str) -> float:
        """Compute total executed USD notional across the firm on `utc_date_prefix` (`F-03` auto-halt)."""
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT payload_json
                FROM immutable_audit_log
                WHERE event_type = 'ORDER_EXECUTION'
                  AND order_executed = 1
                  AND timestamp_utc LIKE ?
                """,
                (f"{utc_date_prefix}%",),
            ).fetchall()

        total = 0.0
        for r in rows:
            try:
                payload = json.loads(r["payload_json"])
                sent = payload.get("execution", {}).get("order_sent") or {}
                qty = float(sent.get("quantity") or 0.0)
                px = float(
                    sent.get("limit_price")
                    or sent.get("verified_price")
                    or (payload.get("execution", {}).get("fills") or {}).get("filled_avg_price")
                    or 0.0
                )
                if qty > 0 and px > 0:
                    total += qty * px
            except Exception:
                continue
        return round(total, 2)

    def find_order_by_client_order_id(self, client_order_id: str) -> dict[str, Any] | None:
        """Look up an already-committed order by deterministic `client_order_id` (`F-07`)."""
        clean_coid = (client_order_id or "").strip()
        if not clean_coid:
            return None
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT seq_id, event_id, correlation_id, timestamp_utc, payload_json
                FROM immutable_audit_log
                WHERE event_type = 'ORDER_EXECUTION' AND order_executed = 1
                ORDER BY seq_id DESC
                LIMIT 200
                """
            ).fetchall()

        for r in rows:
            try:
                payload = json.loads(r["payload_json"])
            except Exception:
                continue
            ex = payload.get("execution", {})
            coid = str(ex.get("client_order_id") or "")
            sent = ex.get("order_sent") or {}
            if coid == clean_coid or str(sent.get("client_order_id") or "") == clean_coid:
                return {
                    "event_id": str(r["event_id"]),
                    "plan_id": str(r["correlation_id"] or ""),
                    "order_id": str(ex.get("order_id") or ""),
                    "client_order_id": clean_coid,
                    "timestamp_utc": str(r["timestamp_utc"]),
                    "status": str(ex.get("status") or "submitted"),
                }
        return None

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

    def check_plan_token_lifecycle(
        self,
        *,
        plan_id: str,
        session_id: str,
    ) -> tuple[str, str]:
        """Check whether an approval token for `(plan_id, session_id)` was already consumed or revoked."""
        clean_pid = (plan_id or "").strip()
        clean_sid = (session_id or "").strip()
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT event_type, payload_json
                FROM immutable_audit_log
                WHERE correlation_id = ? AND session_id = ?
                  AND event_type IN ('TOKEN_CONSUMED', 'TOKEN_REVOKED')
                ORDER BY seq_id DESC
                LIMIT 5
                """,
                (clean_pid, clean_sid),
            ).fetchall()

        for r in rows:
            evt = str(r["event_type"])
            if evt == "TOKEN_REVOKED":
                return (
                    "TOKEN_REVOKED",
                    f"Approval Revoked: Token for plan '{clean_pid}' was revoked by Kill Switch. A fresh approval is required.",
                )
            if evt == "TOKEN_CONSUMED":
                return (
                    "TOKEN_ALREADY_USED",
                    f"Single-Use Approval Already Consumed: Token for plan '{clean_pid}' cannot be reused.",
                )
        return "ACTIVE", ""

    def consume_plan_token(
        self,
        plan_id: str,
        leg_id: str,
        session_id: str,
        actor_name: str = "",
    ) -> dict[str, Any]:
        """Atomically record `TOKEN_CONSUMED` BEFORE sending an order to the broker (`F-01`)."""
        return self.append_record(
            ImmutableAuditRecord(
                event_type="TOKEN_CONSUMED",
                correlation_id=plan_id.strip(),
                identity=AuditIdentity(
                    agent_id="commit_gateway",
                    session_id=session_id.strip() or "default-session",
                    human_name=actor_name.strip(),
                ),
                tool_call=AuditToolCall(
                    call_type="GATEWAY",
                    tool_name="consume_plan_token",
                    parameters={"plan_id": plan_id, "leg_id": leg_id, "session_id": session_id},
                    response={"status": "consumed"},
                ),
                human_action=AuditHumanAction(
                    approver_name=actor_name.strip(),
                    action_type="TOKEN_CONSUMED",
                ),
            )
        )

    def revoke_unused_approvals(
        self,
        *,
        session_id: str | None = None,
        actor_name: str = "KillSwitch",
        reason: str = "Revoked on kill-switch halt",
    ) -> int:
        """Revoke all unconsumed `TRADE_APPROVED` plan tokens in scope (`F-03`)."""
        clauses = ["event_type = 'HUMAN_ACTION'"]
        params: list[Any] = []
        if session_id:
            clauses.append("session_id = ?")
            params.append(session_id)

        with self._connect() as conn:
            approved_rows = conn.execute(
                f"""
                SELECT correlation_id, session_id, client_id, payload_json
                FROM immutable_audit_log
                WHERE {' AND '.join(clauses)}
                ORDER BY seq_id DESC
                LIMIT 100
                """,
                params,
            ).fetchall()
            terminal_rows = conn.execute(
                """
                SELECT correlation_id, session_id
                FROM immutable_audit_log
                WHERE event_type IN ('TOKEN_CONSUMED', 'TOKEN_REVOKED')
                """
            ).fetchall()

        done_pairs = {(str(r["correlation_id"]), str(r["session_id"])) for r in terminal_rows}
        revoked_count = 0
        seen_pairs: set[tuple[str, str]] = set()
        for r in approved_rows:
            pid = str(r["correlation_id"] or "").strip()
            sid = str(r["session_id"] or "").strip()
            if not pid or (pid, sid) in done_pairs or (pid, sid) in seen_pairs:
                continue
            try:
                payload = json.loads(r["payload_json"])
            except Exception:
                continue
            if payload.get("human_action", {}).get("action_type") != "TRADE_APPROVED":
                continue
            seen_pairs.add((pid, sid))
            self.append_record(
                ImmutableAuditRecord(
                    event_type="TOKEN_REVOKED",
                    correlation_id=pid,
                    identity=AuditIdentity(
                        agent_id="control_plane_kill_switch",
                        client_id=str(r["client_id"] or "local-client"),
                        session_id=sid or "default-session",
                        human_name=actor_name,
                    ),
                    tool_call=AuditToolCall(
                        call_type="GUARDRAIL",
                        tool_name="revoke_unused_approval",
                        parameters={"plan_id": pid, "session_id": sid, "reason": reason},
                        response={"status": "revoked"},
                    ),
                    human_action=AuditHumanAction(
                        approver_name=actor_name,
                        action_type="TOKEN_REVOKED",
                    ),
                )
            )
            revoked_count += 1
        return revoked_count

    def get_session_context(self, session_id: str) -> dict[str, Any]:
        """Return isolated profile context strictly for `session_id` (zero cross-visitor bleed, `F-02`)."""
        clean_sid = (session_id or "").strip()
        default_ctx: dict[str, Any] = {
            "client_id": "local-client",
            "session_id": clean_sid or "default-session",
            "human_name": "",
            "risk_tolerance": "moderate",
            "max_trades_per_day": int(os.getenv("DEFAULT_MAX_TRADES_PER_DAY", "5")),
        }
        if not clean_sid or clean_sid == "default-session":
            return default_ctx

        with self._connect() as conn:
            prof_row = conn.execute(
                """
                SELECT client_id, session_id, human_name, payload_json
                FROM immutable_audit_log
                WHERE session_id = ?
                  AND event_type IN ('INVESTOR_PROFILE_UPDATED', 'SESSION_CONSENT')
                ORDER BY seq_id DESC
                LIMIT 1
                """,
                (clean_sid,),
            ).fetchone()

        if prof_row:
            default_ctx["client_id"] = str(prof_row["client_id"] or "local-client")
            default_ctx["human_name"] = str(prof_row["human_name"] or "")
            try:
                payload = json.loads(prof_row["payload_json"])
                params = payload.get("tool_call", {}).get("parameters", {})
                if params.get("risk_tolerance"):
                    default_ctx["risk_tolerance"] = str(params["risk_tolerance"]).strip().lower()
                if params.get("max_trades_per_day") is not None:
                    default_ctx["max_trades_per_day"] = int(params["max_trades_per_day"])
            except Exception:
                pass
        return default_ctx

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


def reset_audit_ledger_to_fresh_genesis() -> dict[str, Any]:
    """Rotate/recreate a brand-new empty Genesis SQLite ledger (`seq_id=1`) for clean demo resets.

    Preserves SQLite `BEFORE UPDATE` and `BEFORE DELETE` immutability triggers 100% intact by
    replacing the file on disk rather than deleting rows inside an active chain.
    """
    global _DEFAULT_STORE
    import common.settings as settings_mod

    target_path = resolve_writable_audit_db_path()
    _DEFAULT_STORE = None

    for suffix in ("", "-wal", "-shm"):
        candidate = Path(f"{target_path}{suffix}")
        try:
            candidate.unlink(missing_ok=True)
        except OSError:
            # On Windows if another loopback subprocess holds WAL open, rotate to a fresh timestamped DB path
            rotated = target_path.parent / f"immutable_audit_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}.db"
            os.environ["AUDIT_DB_PATH"] = str(rotated)
            target_path = rotated
            break

    settings_mod.CONTAINER_BOOT_UTC = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    fresh_store = get_audit_store()
    fresh_store.clear_degraded()
    return {
        "ok": True,
        "db_path": str(fresh_store.db_path),
        "ledger_since_utc": settings_mod.CONTAINER_BOOT_UTC,
        "genesis_hash": GENESIS_HASH,
    }
