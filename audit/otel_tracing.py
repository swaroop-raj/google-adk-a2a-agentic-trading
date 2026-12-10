"""OpenTelemetry Turn-Span Collector & Live ADK Agent Graph Builder for Streamlit.

Showcases both observability visuals from ADK Web natively inside Streamlit:
  1. Turn-Level OpenTelemetry Span Waterfall (`InMemorySpanExporter`)
  2. Live Agent Graph Tree (dark-slate Graphviz DOT with active edge/node highlights)
"""

from __future__ import annotations

from typing import Any, Sequence

from opentelemetry import trace
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

_SPAN_EXPORTER: InMemorySpanExporter | None = None


def ensure_otel_exporter() -> InMemorySpanExporter:
    """Attach a singleton `InMemorySpanExporter` to the global OpenTelemetry TracerProvider."""
    global _SPAN_EXPORTER
    if _SPAN_EXPORTER is not None:
        return _SPAN_EXPORTER

    provider = trace.get_tracer_provider()
    if not isinstance(provider, TracerProvider):
        provider = TracerProvider()
        trace.set_tracer_provider(provider)

    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    _SPAN_EXPORTER = exporter
    return exporter


def snapshot_span_count() -> int:
    """Return current number of finished spans in `InMemorySpanExporter`."""
    exporter = ensure_otel_exporter()
    return len(exporter.get_finished_spans())


def collect_new_turn_spans(start_index: int, turn_label: str) -> list[dict[str, Any]]:
    """Extract spans emitted since `start_index` and normalize into waterfall records."""
    exporter = ensure_otel_exporter()
    all_spans: Sequence[ReadableSpan] = exporter.get_finished_spans()
    new_spans = list(all_spans[start_index:])
    if not new_spans:
        return []

    min_start_ns = min((s.start_time or 0) for s in new_spans)
    span_by_id = {s.context.span_id: s for s in new_spans}

    def _depth(s: ReadableSpan) -> int:
        d = 0
        cur = s
        visited: set[int] = set()
        while cur.parent and cur.parent.span_id in span_by_id and cur.parent.span_id not in visited:
            visited.add(cur.parent.span_id)
            d += 1
            cur = span_by_id[cur.parent.span_id]
        return d

    records: list[dict[str, Any]] = []
    for s in sorted(new_spans, key=lambda x: (x.start_time or 0)):
        start_ns = s.start_time or min_start_ns
        end_ns = s.end_time or start_ns
        start_ms = round((start_ns - min_start_ns) / 1_000_000.0, 2)
        duration_ms = max(0.1, round((end_ns - start_ns) / 1_000_000.0, 2))
        depth = _depth(s)
        attrs = {str(k): str(v)[:300] for k, v in (s.attributes or {}).items()}
        records.append(
            {
                "turn": turn_label,
                "name": s.name,
                "indented_name": f"{'  ' * depth}|-> {s.name}",
                "depth": depth,
                "start_ms": start_ms,
                "end_ms": round(start_ms + duration_ms, 2),
                "duration_ms": duration_ms,
                "trace_id": f"{s.context.trace_id:032x}",
                "span_id": f"{s.context.span_id:016x}",
                "parent_span_id": f"{s.parent.span_id:016x}" if s.parent else "",
                "status": s.status.status_code.name if s.status else "UNSET",
                "attributes": attrs,
            }
        )
    return records


def build_styled_agent_graph_dot(
    *,
    active_nodes: set[str] | None = None,
    active_edges: set[tuple[str, str]] | None = None,
    expand_silos: bool = False,
) -> str:
    """Build a dark-mode Graphviz DOT string matching ADK Web's rounded agent/tool graph.

    Renders client-side in Streamlit via `st.graphviz_chart(dot)` with zero OS binaries required.
    """
    active_nodes = active_nodes or set()
    active_edges = active_edges or set()

    def _node_style(node_id: str, label: str, is_tool: bool = False) -> str:
        is_active = node_id in active_nodes
        fill = "#064e3b" if is_active else "#1e293b"
        border = "#34d399" if is_active else ("#475569" if is_tool else "#64748b")
        font = "#ecfdf5" if is_active else "#e2e8f0"
        style = "filled,rounded,dashed" if is_tool else "filled,rounded"
        penwidth = "2.2" if is_active else "1.2"
        prefix = "[Tool] " if is_tool else "[Agent] "
        return (
            f'  "{node_id}" [label="{prefix}{label}", shape=box, style="{style}", '
            f'fillcolor="{fill}", color="{border}", fontcolor="{font}", penwidth={penwidth}, '
            f'fontname="Segoe UI", fontsize=11, margin="0.18,0.10"];'
        )

    def _edge_style(src: str, dst: str, is_tool: bool = False, label: str = "") -> str:
        is_active = (src, dst) in active_edges
        color = "#34d399" if is_active else "#94a3b8"
        penwidth = "2.2" if is_active else "1.1"
        style = "dashed" if is_tool else "solid"
        lbl_attr = f', label=" {label}", fontcolor="{color}", fontsize=9, fontname="Segoe UI"' if label else ""
        return f'  "{src}" -> "{dst}" [color="{color}", penwidth={penwidth}, style="{style}"{lbl_attr}];'

    lines: list[str] = [
        "digraph ADKWealthGraph {",
        '  graph [rankdir=TB, bgcolor="#0b1120", pad="0.35", nodesep="0.35", ranksep="0.65"];',
        '  node [shape=box];',
        _node_style("wealth_orchestrator", "Wealth Orchestrator Agent (Root)"),
        _node_style("allocation_silo_agent", "Allocation Advisory Agent (:8001 A2A)"),
        _node_style("trade_silo_agent", "Trade Execution Agent (:8002 A2A)"),
        _node_style("preload_memory", "preload_memory", is_tool=True),
        _node_style("save_investor_profile", "save_investor_profile", is_tool=True),
        _node_style("stage_trade_proposal", "stage_trade_proposal", is_tool=True),
        _node_style("cancel_trade_proposal", "cancel_trade_proposal", is_tool=True),
        _node_style("mark_proposal_executed", "mark_proposal_executed", is_tool=True),
        _edge_style("wealth_orchestrator", "allocation_silo_agent", label="A2A :8001"),
        _edge_style("wealth_orchestrator", "trade_silo_agent", label="A2A :8002"),
        _edge_style("wealth_orchestrator", "preload_memory", is_tool=True),
        _edge_style("wealth_orchestrator", "save_investor_profile", is_tool=True),
        _edge_style("wealth_orchestrator", "stage_trade_proposal", is_tool=True),
        _edge_style("wealth_orchestrator", "cancel_trade_proposal", is_tool=True),
        _edge_style("wealth_orchestrator", "mark_proposal_executed", is_tool=True),
    ]

    if expand_silos:
        lines.extend(
            [
                '  subgraph cluster_advisory {',
                '    label="Silo 2: Allocation Advisory Agent Pipeline (:8001)";',
                '    fontcolor="#93c5fd"; fontsize=10; fontname="Segoe UI";',
                '    style="rounded,dashed"; color="#1d4ed8"; bgcolor="#0f172a";',
                _node_style("portfolio_reader", "Step 1: Portfolio Reader Agent"),
                _node_style("quote_and_allocation_advisor", "Step 2: Quote & Allocation Advisor Agent"),
                _node_style("mcp_readonly_portfolio", "MCP: get_account_info / get_all_positions", is_tool=True),
                _node_style("mcp_readonly_quotes", "MCP: get_stock_latest_quote", is_tool=True),
                _edge_style("allocation_silo_agent", "portfolio_reader"),
                _edge_style("portfolio_reader", "quote_and_allocation_advisor", label="portfolio_summary"),
                _edge_style("portfolio_reader", "mcp_readonly_portfolio", is_tool=True),
                _edge_style("quote_and_allocation_advisor", "mcp_readonly_quotes", is_tool=True),
                "  }",
                '  subgraph cluster_execution {',
                '    label="Silo 3: Execution Agent (:8002) & Commit Gateway (F-11)";',
                '    fontcolor="#fcd34d"; fontsize=10; fontname="Segoe UI";',
                '    style="rounded,dashed"; color="#b45309"; bgcolor="#0f172a";',
                _node_style("request_action", "request_action (No Broker Keys)", is_tool=True),
                _node_style("commit_gateway", "Deterministic Commit Gateway (Sole Key Holder)"),
                _node_style("pre_trade_controls", "5-Step Policy Gate & Duplicate Check"),
                _node_style("alpaca_paper_rest", "Alpaca Paper REST API (/v2/orders)", is_tool=True),
                _edge_style("trade_silo_agent", "request_action", is_tool=True),
                _edge_style("request_action", "commit_gateway", label="ActionRequest"),
                _edge_style("commit_gateway", "pre_trade_controls", label="verify"),
                _edge_style("pre_trade_controls", "alpaca_paper_rest", is_tool=True, label="PASS: commit"),
                "  }",
            ]
        )

    lines.append("}")
    return "\n".join(lines)
