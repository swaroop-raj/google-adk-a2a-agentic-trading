"""Institutional Dark Trading-Desk Theme, Author Signature & Reusable HTML Primitives (F-08b).

Visual standards enforced:
  - Dark trading-desk surfaces (`#0B1220` canvas, `#0E1626` / `#121A2B` cards, `#22304A` hairline borders).
  - Brand blue (`#4C8DFF`) for interactive actions; green (`#2FB37A`), amber (`#E0A43A`), and
    red (`#E5484D`) reserved strictly for PASS/ONLINE, WARNING/PAPER, and BLOCK/HALT states.
  - IBM Plex Sans + IBM Plex Mono with `tabular-nums` for prices, quantities, and IDs.
  - Minimum body text `13px`; zero text below `12px` anywhere.
  - Zero emojis anywhere; every status badge combines color, shape/icon symbol, and text.
"""

from __future__ import annotations

import base64
from functools import lru_cache
import html
from pathlib import Path

import streamlit as st

_REPO_ROOT = Path(__file__).resolve().parent.parent
_HEADSHOT_PATH = _REPO_ROOT / "assets" / "headshot.png"

AUTHOR_NAME = "Swaroop Raj Gunisity"
AUTHOR_TITLE = "Technical Program Leader | Transformation Leader"
AUTHOR_LINKEDIN_URL = "https://www.linkedin.com/in/swaroopraj"
AUTHOR_NEWSLETTER_URL = "https://www.linkedin.com/newsletters/decoded-7451699536416374784/"
AUTHOR_ARTICLE_URL = (
    "https://www.linkedin.com/pulse/agent-advises-should-never-hold-keys-swaroop-raj-gunisity-do1sf/"
)


@lru_cache(maxsize=4)
def _load_headshot_uri_by_mtime(mtime_ns: int) -> str:
    del mtime_ns
    b64 = base64.b64encode(_HEADSHOT_PATH.read_bytes()).decode("ascii")
    return f"data:image/png;base64,{b64}"


def get_author_headshot_data_uri() -> str:
    """Return base64 `data:image/png;base64,...` URI for `assets/headshot.png` (auto-refreshes on file update)."""
    if _HEADSHOT_PATH.is_file():
        return _load_headshot_uri_by_mtime(_HEADSHOT_PATH.stat().st_mtime_ns)
    fallback_svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="64" height="64" viewBox="0 0 64 64">'
        '<circle cx="32" cy="32" r="31" fill="#17253F" stroke="#4C8DFF" stroke-width="2"/>'
        '<text x="50%" y="54%" dominant-baseline="middle" text-anchor="middle" '
        'fill="#E6EDF7" font-family="sans-serif" font-size="22" font-weight="700">SR</text>'
        "</svg>"
    )
    return "data:image/svg+xml;base64," + base64.b64encode(fallback_svg.encode("utf-8")).decode("ascii")


def build_author_signature_html(*, avatar_px: int = 44) -> str:
    """Return the top-right `BUILT BY Swaroop Raj Gunisity` HTML block for headers & linked HTML exports."""
    avatar_uri = get_author_headshot_data_uri()
    return (
        f'<div class="ks-author-sig">'
        f'<img src="{avatar_uri}" alt="{html.escape(AUTHOR_NAME)}" '
        f'style="width:{avatar_px}px;height:{avatar_px}px;border-radius:50%;'
        f'border:1.5px solid #2E4369;object-fit:cover;flex-shrink:0;" />'
        f'<div class="ks-author-meta">'
        f'<div class="ks-author-kicker">BUILT BY</div>'
        f'<div class="ks-author-name">{html.escape(AUTHOR_NAME)}</div>'
        f'<div class="ks-author-role">{html.escape(AUTHOR_TITLE)}</div>'
        f'<div class="ks-author-links">'
        f'<a href="{AUTHOR_LINKEDIN_URL}" target="_blank" rel="noopener noreferrer" class="ks-sig-link">'
        f"LinkedIn &rsaquo;</a>"
        f'<span style="color:#475569;margin:0 0.38rem;">&middot;</span>'
        f'<a href="{AUTHOR_NEWSLETTER_URL}" target="_blank" rel="noopener noreferrer" class="ks-sig-link">'
        f"Read the Decoded newsletter &rsaquo;</a>"
        f"</div>"
        f"</div>"
        f"</div>"
    )


def render_brand_and_signature_bar(*, avatar_px: int = 46) -> None:
    """Render top brand title (`[K] Keystone | Governed Agentic Trading`) + top-right author signature."""
    sig_html = build_author_signature_html(avatar_px=avatar_px)
    st.html(
        f"""
        <div class="ks-brand-sig-bar">
            <div class="ks-brand-left">
                <span class="ks-brand-mark">K</span>
                <div>
                    <span class="ks-brand-strong">Keystone</span>
                    <span class="ks-brand-sep">|</span>
                    <span class="ks-brand-light">Governed Agentic Trading</span>
                </div>
            </div>
            {sig_html}
        </div>
        """
    )


def render_author_footer() -> None:
    """Render persistent attribution & paper-trading disclaimer footer (`>= 12.5px`)."""
    st.html(
        f"""
        <div class="ks-global-footer">
            <div>
                &copy; 2026 {html.escape(AUTHOR_NAME)} &middot;
                <a href="{AUTHOR_LINKEDIN_URL}" target="_blank" rel="noopener noreferrer" class="ks-footer-link">
                    linkedin.com/in/swaroopraj
                </a>
            </div>
            <div>Paper trading only &middot; Virtual funds &middot; Not investment advice</div>
        </div>
        """
    )


def inject_institutional_css() -> None:
    """Inject single shared `ks-` scoped trading-desk stylesheet via `st.html`."""
    st.html(
        """
        <style>
        @import url('https://fonts.googleapis.com/css2?family=IBM+Plex+Mono:wght@400;500;600&family=IBM+Plex+Sans:wght@400;500;600;700&display=swap');

        html, body, [class*="css"] {
            font-family: 'IBM Plex Sans', -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
            font-size: 14px;
        }
        /* Slim Streamlit's fixed top chrome bar and add top clearance so Brand + Signature never clip */
        header[data-testid="stHeader"] {
            height: 2.5rem !important;
            min-height: 2.5rem !important;
            background: rgba(11, 18, 32, 0.88) !important;
        }
        .block-container,
        [data-testid="stMainBlockContainer"],
        [data-testid="stAppViewBlockContainer"] {
            padding-top: 3.15rem !important;
            padding-bottom: 1.35rem !important;
            max-width: 1380px !important;
        }
        code, pre, .ks-mono {
            font-family: 'IBM Plex Mono', Consolas, monospace !important;
            font-variant-numeric: tabular-nums;
        }

        /* Top Brand + Author Signature Bar (Consent & All App Pages) */
        .ks-brand-sig-bar {
            display: flex;
            flex-wrap: wrap;
            align-items: center;
            justify-content: space-between;
            gap: 1rem;
            padding: 0.35rem 0.15rem 0.65rem 0.15rem;
            border-bottom: 1px solid #1A2740;
            margin-bottom: 0.65rem;
        }
        .ks-brand-left {
            display: flex;
            align-items: center;
            gap: 0.68rem;
        }
        .ks-brand-mark {
            display: inline-flex;
            align-items: center;
            justify-content: center;
            width: 32px;
            height: 32px;
            border-radius: 8px;
            border: 1.5px solid #4C8DFF;
            background: rgba(76, 141, 255, 0.12);
            color: #7DB4FF;
            font-family: 'IBM Plex Mono', monospace;
            font-size: 14px;
            font-weight: 700;
        }
        .ks-brand-strong {
            font-size: 1.24rem;
            font-weight: 700;
            color: #F8FAFC;
            letter-spacing: -0.01em;
        }
        .ks-brand-sep {
            color: #3B4F73;
            margin: 0 0.45rem;
            font-size: 1.18rem;
            font-weight: 300;
        }
        .ks-brand-light {
            font-size: 1.14rem;
            font-weight: 400;
            color: #8FA1BD;
        }

        /* Author Signature Component */
        .ks-author-sig {
            display: flex;
            align-items: center;
            gap: 0.72rem;
        }
        .ks-author-meta {
            display: flex;
            flex-direction: column;
            line-height: 1.3;
        }
        .ks-author-kicker {
            font-size: 12px;
            font-weight: 600;
            letter-spacing: 0.06em;
            color: #7E92B2;
            text-transform: uppercase;
        }
        .ks-author-name {
            font-size: 14.5px;
            font-weight: 700;
            color: #F8FAFC;
        }
        .ks-author-role {
            font-size: 12.5px;
            color: #94A3B8;
        }
        .ks-author-links {
            font-size: 12.5px;
            margin-top: 0.1rem;
        }
        a.ks-sig-link {
            color: #6EA8FE !important;
            text-decoration: none !important;
            font-weight: 600;
        }
        a.ks-sig-link:hover {
            color: #9EC5FE !important;
            text-decoration: underline !important;
        }

        /* Consent Screen Header, Status Pills & 3 Short Pillars */
        .ks-consent-hdr {
            display: flex;
            flex-wrap: wrap;
            justify-content: space-between;
            align-items: flex-start;
            gap: 1rem;
            margin-bottom: 0.85rem;
        }
        .ks-consent-title {
            font-size: 1.38rem;
            font-weight: 700;
            color: #F8FAFC;
            margin: 0 0 0.25rem 0;
        }
        .ks-consent-sub {
            font-size: 13.5px;
            color: #94A3B8;
            margin: 0;
        }
        .ks-consent-status-col {
            display: flex;
            flex-direction: column;
            align-items: flex-end;
            gap: 0.35rem;
        }
        .ks-consent-acct {
            font-family: 'IBM Plex Mono', monospace;
            font-size: 12.5px;
            color: #8FA1BD;
        }
        .ks-pillars-grid {
            display: grid;
            grid-template-columns: repeat(3, 1fr);
            gap: 0.75rem;
            margin: 0.65rem 0 1.05rem 0;
        }
        @media (max-width: 900px) {
            .ks-pillars-grid {
                grid-template-columns: 1fr;
            }
        }
        .ks-pillar-box {
            background: #0B1322;
            border: 1px solid #1E2D47;
            border-radius: 10px;
            padding: 0.7rem 0.9rem;
        }
        .ks-pillar-kicker {
            font-family: 'IBM Plex Mono', monospace;
            font-size: 12px;
            font-weight: 600;
            letter-spacing: 0.05em;
            text-transform: uppercase;
            margin-bottom: 0.22rem;
        }
        .ks-pillar-val {
            font-size: 14px;
            font-weight: 700;
            color: #F8FAFC;
        }
        .ks-section-kicker {
            font-size: 12px;
            font-weight: 700;
            letter-spacing: 0.07em;
            color: #7E92B2;
            text-transform: uppercase;
            margin: 0.2rem 0 0.5rem 0;
        }

        /* Persona Cards (Matching v3 Wireframe) */
        .ks-persona-v3 {
            background: #0F182A;
            border: 1px solid #22324F;
            border-radius: 11px;
            padding: 0.85rem 0.95rem 0.7rem 0.95rem;
            margin-bottom: 0.5rem;
            min-height: 118px;
        }
        .ks-persona-v3-primary {
            background: linear-gradient(180deg, rgba(76, 141, 255, 0.08) 0%, #0F182A 100%);
            border: 1.5px solid #4C8DFF;
            box-shadow: 0 0 0 1px rgba(76, 141, 255, 0.14);
        }
        .ks-persona-top {
            display: flex;
            justify-content: space-between;
            align-items: center;
            margin-bottom: 0.42rem;
        }
        .ks-persona-name {
            font-size: 1.05rem;
            font-weight: 700;
            color: #F8FAFC;
        }
        .ks-start-chip {
            font-size: 12px;
            font-weight: 600;
            padding: 0.12rem 0.55rem;
            border-radius: 999px;
            background: rgba(47, 179, 122, 0.16);
            border: 1px solid rgba(47, 179, 122, 0.55);
            color: #5CE0A8;
        }
        .ks-persona-desc {
            font-size: 13px;
            color: #9FB0CA;
            line-height: 1.42;
            margin-top: 0.48rem;
        }

        /* Enabled Visual Styling for All Persona Launch Buttons */
        div.st-key-persona_btn_david_mercer button {
            font-weight: 700 !important;
            font-size: 13.5px !important;
            border-radius: 8px !important;
            min-height: 40px !important;
        }
        div.st-key-persona_btn_rohan_mehta button,
        div.st-key-persona_btn_claire_bennett button {
            background-color: #132038 !important;
            border: 1px solid #2E456E !important;
            color: #F1F5F9 !important;
            font-weight: 700 !important;
            font-size: 13.5px !important;
            border-radius: 8px !important;
            min-height: 40px !important;
        }
        div.st-key-persona_btn_rohan_mehta button:hover,
        div.st-key-persona_btn_claire_bennett button:hover {
            background-color: #1B2E4F !important;
            border-color: #5B9BFF !important;
            color: #FFFFFF !important;
        }

        /* 3-Row Compact Health List (Inside Topology Expander & Agent Health Page) */
        .ks-health-list {
            display: flex;
            flex-direction: column;
            gap: 0.48rem;
        }
        .ks-health-row {
            display: flex;
            flex-wrap: wrap;
            justify-content: space-between;
            align-items: center;
            gap: 0.5rem;
            background: #0D1526;
            border: 1px solid #1F2F4C;
            border-radius: 8px;
            padding: 0.55rem 0.8rem;
            font-size: 13px;
        }

        /* Global Top Status Header Bar */
        .ks-topbar {
            background: #0E1729;
            border: 1px solid #22304A;
            border-radius: 8px;
            padding: 0.48rem 0.85rem;
            display: flex;
            flex-wrap: wrap;
            align-items: center;
            justify-content: space-between;
            gap: 0.55rem;
            margin-bottom: 0.6rem;
        }
        .ks-pill-row {
            display: flex;
            flex-wrap: wrap;
            align-items: center;
            gap: 0.42rem;
        }
        .ks-pill {
            display: inline-flex;
            align-items: center;
            gap: 0.35rem;
            padding: 0.18rem 0.58rem;
            border-radius: 999px;
            font-size: 12.5px;
            font-weight: 600;
            letter-spacing: 0.01em;
            border: 1px solid #293856;
            background: #142038;
            color: #DCE6F7;
            font-variant-numeric: tabular-nums;
        }
        .ks-pill-paper {
            background: rgba(224, 164, 58, 0.14);
            border-color: rgba(224, 164, 58, 0.55);
            color: #F3C36B;
        }
        .ks-pill-pass {
            background: rgba(47, 179, 122, 0.14);
            border-color: rgba(47, 179, 122, 0.55);
            color: #5CE0A8;
        }
        .ks-pill-halt {
            background: rgba(229, 72, 77, 0.18);
            border-color: rgba(229, 72, 77, 0.75);
            color: #FF8589;
        }
        .ks-pill-blue {
            background: rgba(76, 141, 255, 0.14);
            border-color: rgba(76, 141, 255, 0.5);
            color: #93BCFF;
        }

        /* Persistent Halt Alert Banner */
        .ks-halt-banner {
            background: rgba(229, 72, 77, 0.16);
            border: 1px solid #E5484D;
            border-left: 4px solid #E5484D;
            border-radius: 6px;
            padding: 0.55rem 0.85rem;
            color: #FFD7D9;
            font-size: 13.5px;
            font-weight: 500;
            margin-bottom: 0.75rem;
        }

        /* Page Title & Oversight Tag */
        .ks-page-hdr {
            display: flex;
            align-items: baseline;
            flex-wrap: wrap;
            gap: 0.65rem;
            margin-bottom: 0.55rem;
        }
        .ks-page-title {
            font-size: 1.32rem;
            font-weight: 700;
            color: #F1F5F9;
            margin: 0;
        }
        .ks-page-sub {
            font-size: 13.5px;
            color: #8FA1BD;
        }
        .ks-admin-tag {
            font-size: 12px;
            font-weight: 600;
            padding: 0.14rem 0.55rem;
            border-radius: 999px;
            background: rgba(224, 164, 58, 0.14);
            border-color: rgba(224, 164, 58, 0.45);
            border: 1px solid rgba(224, 164, 58, 0.45);
            color: #F3C36B;
        }

        /* Order Ticket Grid & Binding Box (>=12px enforced) */
        .ks-ticket-hdr {
            display: flex;
            justify-content: space-between;
            align-items: center;
            margin-bottom: 0.55rem;
        }
        .ks-ticket-grid {
            display: grid;
            grid-template-columns: 1fr 1fr;
            gap: 0.5rem 0.9rem;
            margin-bottom: 0.65rem;
        }
        .ks-field-lbl {
            font-size: 12px;
            color: #8FA1BD;
            text-transform: uppercase;
            letter-spacing: 0.04em;
        }
        .ks-field-val {
            font-family: 'IBM Plex Mono', Consolas, monospace;
            font-variant-numeric: tabular-nums;
            font-size: 14px;
            font-weight: 600;
            color: #F1F5F9;
        }
        .ks-cap-wrap {
            margin: 0.55rem 0 0.7rem 0;
        }
        .ks-cap-track {
            position: relative;
            height: 9px;
            background: #1B273D;
            border-radius: 5px;
            overflow: hidden;
            border: 1px solid #2A3B5C;
        }
        .ks-cap-fill {
            height: 100%;
            border-radius: 4px;
        }
        .ks-cap-meta {
            display: flex;
            justify-content: space-between;
            font-size: 12px;
            color: #8FA1BD;
            margin-top: 0.22rem;
            font-variant-numeric: tabular-nums;
        }
        .ks-bind-box {
            background: rgba(76, 141, 255, 0.10);
            border: 1px solid rgba(76, 141, 255, 0.48);
            border-radius: 7px;
            padding: 0.6rem 0.75rem;
            margin: 0.6rem 0;
            display: flex;
            justify-content: space-between;
            align-items: center;
            gap: 0.6rem;
        }
        .ks-bind-title {
            font-size: 12px;
            font-weight: 600;
            color: #93BCFF;
            text-transform: uppercase;
            letter-spacing: 0.03em;
        }
        .ks-bind-order {
            font-family: 'IBM Plex Mono', Consolas, monospace;
            font-size: 13.5px;
            font-weight: 600;
            color: #F1F5F9;
            margin: 0.15rem 0;
        }
        .ks-bind-sub {
            font-size: 12px;
            color: #94A3B8;
        }
        .ks-timer {
            font-family: 'IBM Plex Mono', Consolas, monospace;
            font-variant-numeric: tabular-nums;
            font-size: 1.12rem;
            font-weight: 700;
            color: #93BCFF;
            white-space: nowrap;
        }

        /* Pre-Check Row */
        .ks-check-row {
            display: flex;
            justify-content: space-between;
            align-items: center;
            padding: 0.22rem 0;
            border-bottom: 1px solid rgba(34, 48, 74, 0.55);
            font-size: 13px;
        }
        .ks-check-pass {
            color: #2FB37A;
            font-family: 'IBM Plex Mono', monospace;
            font-weight: 600;
            font-size: 12px;
        }
        .ks-check-fail {
            color: #E5484D;
            font-family: 'IBM Plex Mono', monospace;
            font-weight: 600;
            font-size: 12px;
        }

        /* Verdict Cards */
        .ks-verdict-pass {
            background: rgba(47, 179, 122, 0.10);
            border: 1px solid rgba(47, 179, 122, 0.55);
            border-left: 4px solid #2FB37A;
            border-radius: 7px;
            padding: 0.6rem 0.8rem;
            margin: 0.45rem 0;
        }
        .ks-verdict-block {
            background: rgba(229, 72, 77, 0.10);
            border: 1px solid rgba(229, 72, 77, 0.55);
            border-left: 4px solid #E5484D;
            border-radius: 7px;
            padding: 0.6rem 0.8rem;
            margin: 0.45rem 0;
        }

        /* 6-Step Evidence Stepper */
        .ks-stepper {
            display: grid;
            grid-template-columns: repeat(6, 1fr);
            gap: 0.4rem;
            margin: 0.6rem 0;
        }
        .ks-step-node {
            background: #141E33;
            border: 1px solid #243554;
            border-radius: 6px;
            padding: 0.45rem 0.55rem;
        }
        .ks-step-title {
            font-size: 12.5px;
            font-weight: 700;
            color: #E6EDF7;
            margin-bottom: 0.15rem;
        }
        .ks-step-meta {
            font-family: 'IBM Plex Mono', monospace;
            font-size: 12px;
            color: #94A3B8;
            word-break: break-word;
        }

        div[data-testid="stMetric"] {
            background-color: #121A2B;
            border: 1px solid #22304A;
            border-radius: 7px;
            padding: 0.55rem 0.75rem;
        }

        /* Live Alpaca Paper Trading Environment Strip */
        .ks-live-paper-banner {
            background: linear-gradient(90deg, rgba(47, 179, 122, 0.14) 0%, rgba(18, 26, 43, 0.96) 58%);
            border: 1px solid rgba(47, 179, 122, 0.50);
            border-left: 4px solid #2FB37A;
            border-radius: 8px;
            padding: 0.62rem 0.9rem;
            display: flex;
            flex-wrap: wrap;
            align-items: center;
            justify-content: space-between;
            gap: 0.65rem;
            margin-bottom: 0.8rem;
        }
        .ks-live-paper-offline {
            background: linear-gradient(90deg, rgba(224, 164, 58, 0.14) 0%, rgba(18, 26, 43, 0.96) 58%);
            border: 1px solid rgba(224, 164, 58, 0.50);
            border-left: 4px solid #E0A43A;
            border-radius: 8px;
            padding: 0.62rem 0.9rem;
            display: flex;
            flex-wrap: wrap;
            align-items: center;
            justify-content: space-between;
            gap: 0.65rem;
            margin-bottom: 0.8rem;
        }

        /* 3-Agent Multi-Port Cards (Agent Health Tab) */
        .ks-agent-grid {
            display: grid;
            grid-template-columns: repeat(3, 1fr);
            gap: 0.75rem;
            margin-top: 0.45rem;
        }
        @media (max-width: 960px) {
            .ks-agent-grid {
                grid-template-columns: 1fr;
            }
        }
        .ks-agent-card {
            background: #111A2C;
            border: 1px solid #243553;
            border-radius: 10px;
            padding: 0.8rem 0.95rem;
        }
        .ks-agent-card-online {
            border-color: rgba(47, 179, 122, 0.5);
        }
        .ks-agent-hdr {
            display: flex;
            justify-content: space-between;
            align-items: center;
            gap: 0.4rem;
            margin-bottom: 0.4rem;
        }
        .ks-agent-title {
            font-size: 14px;
            font-weight: 700;
            color: #F1F5F9;
        }
        .ks-agent-meta {
            font-size: 13px;
            color: #B4C3DC;
            margin-bottom: 0.3rem;
        }
        .ks-agent-priv {
            font-family: 'IBM Plex Mono', Consolas, monospace;
            font-size: 12px;
            color: #93BCFF;
        }

        /* Persistent Footer */
        .ks-global-footer {
            display: flex;
            flex-wrap: wrap;
            justify-content: space-between;
            align-items: center;
            gap: 0.6rem;
            padding-top: 0.75rem;
            margin-top: 1.1rem;
            border-top: 1px solid #1A2740;
            font-size: 12.5px;
            color: #7E92B2;
        }
        a.ks-footer-link {
            color: #8FB8FF !important;
            text-decoration: none !important;
        }
        a.ks-footer-link:hover {
            text-decoration: underline !important;
        }

        /* Semantic Crimson Red Emergency Halt Buttons */
        div.st-key-global_hdr_halt_btn button,
        div.st-key-ct_halt_Agent button,
        div.st-key-ct_halt_Account button,
        div.st-key-ct_halt_Firm button,
        div.st-key-dlg_confirm_halt_btn button {
            background-color: #D9383E !important;
            border-color: #F2555A !important;
            color: #FFFFFF !important;
            font-weight: 700 !important;
        }
        div.st-key-global_hdr_halt_btn button:hover,
        div.st-key-ct_halt_Agent button:hover,
        div.st-key-ct_halt_Account button:hover,
        div.st-key-ct_halt_Firm button:hover,
        div.st-key-dlg_confirm_halt_btn button:hover {
            background-color: #B8282E !important;
            border-color: #FF7A7E !important;
        }
        </style>
        """
    )
