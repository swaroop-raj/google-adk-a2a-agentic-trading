"""Unified 6-Step Order Evidence Pack Assembler, Exporter & Cached Chain Verifier (F-04).

Answers 'show me one record from advice to fill' for any plan, order, or blocked attempt:
  1. Proposal & Rationale (with `model_id` and `model_version` from `F-12`)
  2. Policy Checks (each control's result, threshold, owner, and `policy_version`)
  3. Approval (who, when, 5-minute expiry, consumption/revocation state)
  4. Broker Submission (`client_order_id`, `broker_order_id`, venue)
  5. Fill or Cancellation (`Filled`, `Queued for market open`, `Cancelled`, or `Blocked` — never raw `new`/`pending_new`)
  6. Audit-Chain Verification (`Verified` or `Chain broken` with SHA-256 hashes)
"""

from __future__ import annotations

from datetime import datetime, timezone
import html
import json
import time
from typing import Any

from common.model_registry import get_agent_model_metadata
import common.settings as _settings_mod
from common.settings import get_settings

from .alpaca_rest import format_institutional_order_status
from .store import get_audit_store

_INTEGRITY_CACHE: dict[str, Any] = {"checked_at_mono": 0.0, "db_path": "", "result": None}


def clear_integrity_cache() -> None:
    _INTEGRITY_CACHE["checked_at_mono"] = 0.0
    _INTEGRITY_CACHE["db_path"] = ""
    _INTEGRITY_CACHE["result"] = None


def verify_ledger_integrity_cached(*, force: bool = False, ttl_seconds: float = 60.0) -> dict[str, Any]:
    """Verify full SHA-256 hash chain with a 60s TTL cache (`force=True` on manual Verify button)."""
    store = get_audit_store()
    now_mono = time.monotonic()
    db_str = str(store.db_path)
    if (
        not force
        and _INTEGRITY_CACHE["result"] is not None
        and _INTEGRITY_CACHE["db_path"] == db_str
        and (now_mono - float(_INTEGRITY_CACHE["checked_at_mono"])) < ttl_seconds
    ):
        return dict(_INTEGRITY_CACHE["result"])

    res = store.verify_integrity()
    res["verified_at_utc"] = datetime.now(timezone.utc).strftime("%H:%M:%S UTC")
    res["ledger_since_utc"] = _settings_mod.CONTAINER_BOOT_UTC
    _INTEGRITY_CACHE["checked_at_mono"] = now_mono
    _INTEGRITY_CACHE["db_path"] = db_str
    _INTEGRITY_CACHE["result"] = dict(res)
    return res


def build_order_evidence_pack(
    plan_id: str,
    *,
    viewer_session_id: str | None = None,
    force_verify_chain: bool = False,
) -> dict[str, Any]:
    """Assemble the 6-step Order Evidence Pack for `plan_id` (`F-04` AC #1, #2, #3)."""
    cfg = get_settings()
    store = get_audit_store()
    clean_pid = (plan_id or "").strip()

    rows = store.query_records(
        correlation_id=clean_pid,
        viewer_session_id=viewer_session_id,
        limit=100,
    )
    # Chronological order (oldest -> newest)
    chron_rows = list(reversed(rows))

    default_meta = get_agent_model_metadata("allocation_silo_agent")
    proposal_step: dict[str, Any] = {
        "present": False,
        "status": "PENDING",
        "recommendation": "",
        "rationale": "",
        "model_id": default_meta["model_id"],
        "model_version": default_meta["model_version"],
        "provider": default_meta["provider"],
        "timestamp_utc": "",
    }
    policy_step: dict[str, Any] = {
        "present": False,
        "status": "PENDING",
        "policy_version": cfg.policy_version,
        "passed_count": 0,
        "total_count": 0,
        "summary": "Not evaluated yet",
        "deciding_control": "",
        "owner": "Risk",
        "controls": [],
    }
    approval_step: dict[str, Any] = {
        "present": False,
        "status": "NONE",
        "approver_name": "",
        "approver_role": "Advisor",
        "approved_at_utc": "",
        "expires_at_utc": "",
        "lifecycle": "UNAPPROVED",
        "signature_excerpt": "",
    }
    submission_step: dict[str, Any] = {
        "present": False,
        "status": "NOT_SUBMITTED",
        "client_order_id": "",
        "broker_order_id": "",
        "venue": "ALPACA_PAPER (https://paper-api.alpaca.markets/v2)",
        "submitted_at_utc": "",
    }
    fill_step: dict[str, Any] = {
        "present": False,
        "status": "NOT_REACHED",
        "display_status": "Not executed",
        "filled_qty": None,
        "filled_avg_price": None,
        "reason": "",
    }

    overall_outcome = "STAGED"
    block_reason = ""

    for r in chron_rows:
        evt = r["event_type"]
        p = r["payload"]
        id_blk = p.get("identity", {})
        rs_blk = p.get("reasoning", {})
        tc_blk = p.get("tool_call", {})
        ct_blk = p.get("controls", [])
        ha_blk = p.get("human_action", {})
        ex_blk = p.get("execution", {})

        if evt == "PROPOSAL_STAGED":
            proposal_step = {
                "present": True,
                "status": "COMPLETE",
                "recommendation": rs_blk.get("recommendation", ""),
                "rationale": rs_blk.get("rationale_summary", ""),
                "model_id": id_blk.get("model_name") or default_meta["model_id"],
                "model_version": id_blk.get("model_version") or default_meta["model_version"],
                "provider": id_blk.get("provider") or default_meta["provider"],
                "timestamp_utc": r["timestamp_utc"],
            }

        elif evt == "HUMAN_ACTION":
            act = ha_blk.get("action_type", "")
            if act == "TRADE_APPROVED":
                sig = str(ha_blk.get("approval_signature") or "")
                approval_step = {
                    "present": True,
                    "status": "COMPLETE",
                    "approver_name": r["human_name"] or ha_blk.get("approver_name", ""),
                    "approver_role": ha_blk.get("approver_role", "Advisor"),
                    "approved_at_utc": ha_blk.get("approval_timestamp_utc", r["timestamp_utc"]),
                    "expires_at_utc": ha_blk.get("expires_at_utc", ""),
                    "lifecycle": "ACTIVE",
                    "signature_excerpt": f"{sig[:16]}..." if sig else "",
                }
                overall_outcome = "APPROVED"
            elif act == "TRADE_REJECTED":
                approval_step["present"] = True
                approval_step["status"] = "REJECTED"
                approval_step["approver_name"] = r["human_name"] or ha_blk.get("approver_name", "")
                approval_step["lifecycle"] = "REJECTED_BY_PERSON"
                overall_outcome = "REJECTED"

        elif evt == "TOKEN_CONSUMED":
            approval_step["lifecycle"] = "CONSUMED"

        elif evt == "TOKEN_REVOKED":
            approval_step["lifecycle"] = "REVOKED"

        elif evt in ("PRE_TRADE_CONTROLS", "GATEWAY_VERDICT"):
            passed_n = sum(1 for c in ct_blk if c.get("passed"))
            total_n = len(ct_blk)
            resp_meta = tc_blk.get("response") if isinstance(tc_blk.get("response"), dict) else {}
            all_ok = passed_n == total_n and total_n > 0 and ex_blk.get("status") != "blocked"
            if not proposal_step["present"] and rs_blk.get("recommendation"):
                proposal_step["present"] = True
                proposal_step["status"] = "COMPLETE"
                proposal_step["recommendation"] = rs_blk.get("recommendation", "")
                proposal_step["rationale"] = "Direct gateway action evaluation"
                proposal_step["timestamp_utc"] = r["timestamp_utc"]

            deciding = str(resp_meta.get("deciding_control") or "")
            owner = str(resp_meta.get("owner") or "Risk")
            if not all_ok:
                failed_first = next((c for c in ct_blk if not c.get("passed")), {})
                deciding = deciding or str(failed_first.get("control_label") or "Policy Gate")
                owner = str(failed_first.get("owner") or owner)
                block_reason = str(ex_blk.get("errors") or rs_blk.get("rationale_summary") or "Blocked by Policy Gate")
                overall_outcome = "BLOCK"
                fill_step = {
                    "present": False,
                    "status": "BLOCKED",
                    "display_status": "Blocked pre-trade",
                    "filled_qty": None,
                    "filled_avg_price": None,
                    "reason": block_reason,
                }
            else:
                overall_outcome = "PASS"

            policy_step = {
                "present": True,
                "status": "PASS" if all_ok else "BLOCK",
                "policy_version": id_blk.get("policy_version") or cfg.policy_version,
                "passed_count": passed_n,
                "total_count": total_n,
                "summary": (
                    f"{passed_n}/{total_n} PASS · {id_blk.get('policy_version') or cfg.policy_version}"
                    if all_ok
                    else f"BLOCK ({deciding}) · {passed_n}/{total_n} passed"
                ),
                "deciding_control": deciding or f"{passed_n}/{total_n} controls",
                "owner": owner,
                "code": str(resp_meta.get("code") or ("PASS" if all_ok else "BLOCK")),
                "reason": block_reason if not all_ok else "All deterministic checks passed.",
                "controls": ct_blk,
            }

        elif evt == "ORDER_EXECUTION":
            raw_st = str(ex_blk.get("status") or "submitted").lower()
            disp_st = ex_blk.get("display_status") or format_institutional_order_status(raw_st)
            coid = str(ex_blk.get("client_order_id") or "")
            oid = str(ex_blk.get("order_id") or "")
            submission_step = {
                "present": bool(oid or coid),
                "status": "SUBMITTED" if oid else ("REJECTED" if raw_st == "rejected" else "NOT_SUBMITTED"),
                "client_order_id": coid,
                "broker_order_id": oid,
                "venue": ex_blk.get("venue") or "ALPACA_PAPER",
                "submitted_at_utc": r["timestamp_utc"],
            }
            fills = ex_blk.get("fills") or {}
            fill_step = {
                "present": True,
                "status": disp_st.upper(),
                "display_status": disp_st,
                "filled_qty": fills.get("filled_qty"),
                "filled_avg_price": fills.get("filled_avg_price"),
                "reason": ex_blk.get("errors") or "",
            }
            overall_outcome = "BLOCK" if raw_st in ("blocked", "rejected", "error") else "COMMITTED"

        elif evt == "ORDER_STATUS_UPDATED":
            raw_st = str(ex_blk.get("status") or "accepted").lower()
            disp_st = ex_blk.get("display_status") or format_institutional_order_status(raw_st)
            fills = ex_blk.get("fills") or {}
            fill_step = {
                "present": True,
                "status": disp_st.upper(),
                "display_status": disp_st,
                "filled_qty": fills.get("filled_qty") or fill_step.get("filled_qty"),
                "filled_avg_price": fills.get("filled_avg_price") or fill_step.get("filled_avg_price"),
                "reason": "",
            }

    integrity = verify_ledger_integrity_cached(force=force_verify_chain)
    chain_valid = bool(integrity["valid"])
    chain_step = {
        "present": len(chron_rows) > 0,
        "status": "VERIFIED" if chain_valid else "CHAIN_BROKEN",
        "label": f"Verified {integrity['verified_at_utc']}" if chain_valid else "Chain broken",
        "valid": chain_valid,
        "reason": integrity["reason"] if chain_valid else f"Chain broken: {integrity['reason']}",
        "record_count": len(chron_rows),
        "head_hash": integrity["head_hash"],
        "ledger_since_utc": _settings_mod.CONTAINER_BOOT_UTC,
        "event_hashes": [
            {
                "seq_id": r["seq_id"],
                "event_id": r["event_id"],
                "event_type": r["event_type"],
                "prev_hash": r["prev_hash"],
                "record_hash": r["record_hash"],
            }
            for r in chron_rows
        ],
    }

    return {
        "plan_id": clean_pid,
        "found": len(chron_rows) > 0,
        "overall_outcome": overall_outcome,
        "policy_version": policy_step["policy_version"],
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "steps": {
            "proposal": proposal_step,
            "policy_checks": policy_step,
            "approval": approval_step,
            "submission": submission_step,
            "fill": fill_step,
            "chain": chain_step,
        },
    }


def list_recent_evidence_plans(
    *,
    session_id: str | None = None,
    viewer_session_id: str | None = None,
    limit: int = 25,
) -> list[dict[str, Any]]:
    """List distinct `plan_id` values with summary metadata for Control Tower & Audit Ledger."""
    store = get_audit_store()
    rows = store.query_records(
        session_id=session_id,
        viewer_session_id=viewer_session_id,
        limit=200,
    )
    seen: set[str] = set()
    items: list[dict[str, Any]] = []
    for r in rows:
        cid = str(r.get("correlation_id") or "").strip()
        if not cid or cid in seen or cid.startswith(("HALT-", "RESUME-")):
            continue
        seen.add(cid)
        pack = build_order_evidence_pack(cid, viewer_session_id=viewer_session_id)
        if not pack["found"]:
            continue
        steps = pack["steps"]
        items.append(
            {
                "plan_id": cid,
                "timestamp_utc": r["timestamp_utc"],
                "order": steps["proposal"]["recommendation"] or cid,
                "outcome": pack["overall_outcome"],
                "deciding_control": steps["policy_checks"]["deciding_control"] or "Staged",
                "owner": steps["policy_checks"]["owner"],
                "reason": steps["policy_checks"].get("reason") or steps["proposal"]["rationale"],
                "fill_status": steps["fill"]["display_status"],
                "chain_label": steps["chain"]["label"],
            }
        )
        if len(items) >= limit:
            break
    return items


def export_evidence_pack_json(pack: dict[str, Any]) -> str:
    """Serialize an Order Evidence Pack as pretty-printed JSON (`F-04` AC #4)."""
    return json.dumps(pack, indent=2, default=str)


def export_evidence_pack_html(pack: dict[str, Any]) -> str:
    """Render a standalone printable HTML compliance report for an Order Evidence Pack (`F-04` AC #4)."""
    from ui.theme import get_author_headshot_data_uri

    cfg = get_settings()
    avatar_uri = get_author_headshot_data_uri()
    steps = pack["steps"]
    prop = steps["proposal"]
    pol = steps["policy_checks"]
    appr = steps["approval"]
    sub = steps["submission"]
    fill = steps["fill"]
    chain = steps["chain"]

    ctrl_rows_html = "".join(
        f"<tr><td>{html.escape(str(c.get('control_label', '')))}</td>"
        f"<td><strong>{html.escape(str(c.get('status', '')))}</strong></td>"
        f"<td>{html.escape(str(c.get('owner', 'Risk')))}</td>"
        f"<td>{html.escape(str(c.get('threshold', '')))}</td>"
        f"<td>{html.escape(str(c.get('observed', '')))}</td></tr>"
        for c in pol.get("controls", [])
    ) or "<tr><td colspan='5'>No policy checks evaluated.</td></tr>"

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <title>Evidence Pack · {html.escape(str(pack['plan_id']))}</title>
  <style>
    body {{ font-family: 'IBM Plex Sans', -apple-system, BlinkMacSystemFont, sans-serif; color: #0B1220; margin: 2rem; line-height: 1.45; }}
    .topbar {{ display: flex; justify-content: space-between; align-items: flex-start; flex-wrap: wrap; gap: 1rem; border-bottom: 1px solid #CBD5E1; padding-bottom: 0.9rem; margin-bottom: 1.1rem; }}
    .sig {{ text-align: right; font-size: 0.84rem; color: #334155; }}
    .sig a {{ color: #1D4ED8; text-decoration: none; font-weight: 600; }}
    h1 {{ font-size: 1.35rem; margin: 0 0 0.2rem 0; }}
    .sub {{ color: #475569; font-size: 0.88rem; margin-bottom: 0.2rem; }}
    .grid {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 0.85rem; margin-bottom: 1.25rem; }}
    .card {{ border: 1px solid #CBD5E1; border-radius: 6px; padding: 0.75rem 0.9rem; background: #F8FAFC; }}
    .card h3 {{ font-size: 0.82rem; text-transform: uppercase; color: #334155; margin: 0 0 0.35rem 0; }}
    .mono {{ font-family: 'IBM Plex Mono', monospace; font-size: 0.86rem; }}
    table {{ width: 100%; border-collapse: collapse; margin-top: 0.5rem; font-size: 0.86rem; }}
    th, td {{ border: 1px solid #CBD5E1; padding: 0.45rem 0.6rem; text-align: left; }}
    th {{ background: #E2E8F0; }}
    .footer {{ display: flex; justify-content: space-between; flex-wrap: wrap; border-top: 1px solid #CBD5E1; margin-top: 1.5rem; padding-top: 0.75rem; font-size: 0.82rem; color: #475569; }}
  </style>
</head>
<body>
  <div class="topbar">
    <div>
      <h1>{html.escape(cfg.app_brand_name)} — Order Evidence Pack</h1>
      <div class="sub">
        Plan ID: <span class="mono">{html.escape(str(pack['plan_id']))}</span> ·
        Outcome: <strong>{html.escape(str(pack['overall_outcome']))}</strong> ·
        Policy: <span class="mono">{html.escape(str(pack['policy_version']))}</span> ·
        Generated: <span class="mono">{html.escape(str(pack['generated_at_utc']))}</span>
      </div>
    </div>
    <div class="sig" style="display:flex;align-items:center;gap:0.65rem;">
      <img src="{avatar_uri}" alt="Swaroop Raj Gunisity" style="width:44px;height:44px;border-radius:50%;border:1.5px solid #94A3B8;object-fit:cover;" />
      <div style="text-align:left;">
        <div style="font-size:0.75rem;letter-spacing:0.05em;color:#64748B;font-weight:700;">BUILT BY</div>
        <div style="font-weight:700;color:#0F172A;">Swaroop Raj Gunisity</div>
        <div>Technical Program Leader | Transformation Leader</div>
        <div>
          <a href="https://www.linkedin.com/in/swaroopraj" target="_blank" rel="noopener noreferrer">LinkedIn &rsaquo;</a> ·
          <a href="https://www.linkedin.com/newsletters/decoded-7451699536416374784/" target="_blank" rel="noopener noreferrer">Read the Decoded newsletter &rsaquo;</a>
        </div>
      </div>
    </div>
  </div>
  <div class="grid">
    <div class="card">
      <h3>1. Proposal &amp; Model</h3>
      <div><strong>{html.escape(str(prop['recommendation'] or '—'))}</strong></div>
      <div>{html.escape(str(prop['rationale'] or '—'))}</div>
      <div class="mono">Model: {html.escape(str(prop['model_id']))} ({html.escape(str(prop['model_version']))})</div>
    </div>
    <div class="card">
      <h3>2. Policy Gate</h3>
      <div><strong>{html.escape(str(pol['summary']))}</strong></div>
      <div>Owner: {html.escape(str(pol['owner']))}</div>
      <div>{html.escape(str(pol.get('reason', '')))}</div>
    </div>
    <div class="card">
      <h3>3. Approval of Record</h3>
      <div>Approver: <strong>{html.escape(str(appr['approver_name'] or 'None'))}</strong> ({html.escape(str(appr['approver_role']))})</div>
      <div class="mono">State: {html.escape(str(appr['lifecycle']))}</div>
      <div class="mono">Expires: {html.escape(str(appr['expires_at_utc'] or '—'))}</div>
    </div>
    <div class="card">
      <h3>4. Broker Submission</h3>
      <div class="mono">Client Ref: {html.escape(str(sub['client_order_id'] or '—'))}</div>
      <div class="mono">Broker ID: {html.escape(str(sub['broker_order_id'] or '—'))}</div>
      <div>Venue: {html.escape(str(sub['venue']))}</div>
    </div>
    <div class="card">
      <h3>5. Fill / Terminal Status</h3>
      <div><strong>{html.escape(str(fill['display_status']))}</strong></div>
      <div class="mono">Fill Qty: {html.escape(str(fill['filled_qty'] or '—'))} · Avg Px: {html.escape(str(fill['filled_avg_price'] or '—'))}</div>
    </div>
    <div class="card">
      <h3>6. Audit-Chain Integrity</h3>
      <div><strong>{html.escape(str(chain['label']))}</strong></div>
      <div class="mono">Records: {chain['record_count']} · Head: {html.escape(str(chain['head_hash'])[:20])}...</div>
    </div>
  </div>
  <h3>Deterministic Policy Check Breakdown</h3>
  <table>
    <thead><tr><th>Control</th><th>Result</th><th>Owner</th><th>Threshold</th><th>Observed</th></tr></thead>
    <tbody>{ctrl_rows_html}</tbody>
  </table>
  <div class="footer">
    <div>&copy; 2026 Swaroop Raj Gunisity · <a href="https://www.linkedin.com/in/swaroopraj" target="_blank" rel="noopener noreferrer">linkedin.com/in/swaroopraj</a></div>
    <div>Paper trading only · Virtual funds · Not investment advice</div>
  </div>
</body>
</html>"""
