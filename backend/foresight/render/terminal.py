"""Terminal rendering of a MigrationPlan using Rich."""

from __future__ import annotations

import json

from rich.console import Console, Group
from rich.padding import Padding
from rich.panel import Panel
from rich.syntax import Syntax
from rich.table import Table
from rich.text import Text

from foresight.planner import MigrationPlan
from foresight.world_model.structural import Confidence, Prediction, Severity


_SEVERITY_STYLE = {
    Severity.SAFE: ("green", "✓"),
    Severity.LOW: ("green", "✓"),
    Severity.MEDIUM: ("yellow", "!"),
    Severity.HIGH: ("red", "⚠"),
    Severity.CRITICAL: ("bold red", "✗"),
}

_CONFIDENCE_STYLE = {
    Confidence.HIGH: "green",
    Confidence.MEDIUM: "yellow",
    Confidence.LOW: "dim",
}


def render_plan(plan: MigrationPlan, explanation: str | None = None) -> None:
    console = Console()

    style, glyph = _SEVERITY_STYLE[plan.overall_severity]
    header = Text.assemble(
        ("Foresight ", "bold"),
        (f"plan for ", "dim"),
        (plan.source, "cyan"),
    )
    verdict = Text.assemble(
        (f"{glyph} ", style),
        (f"Overall risk: ", "dim"),
        (plan.overall_severity.value.upper(), style + " bold"),
    )
    if not plan.db_connected:
        verdict.append("    (static analysis — no DB connection)", style="dim italic")
    elif plan.services_in_blast_radius:
        verdict.append(
            f"    Services in blast radius: {', '.join(plan.services_in_blast_radius)}",
            style="dim",
        )

    console.print(Panel(Group(header, verdict), border_style=style))

    if not plan.predictions:
        console.print("[dim]No operations parsed from migration.[/dim]")
        return

    for i, p in enumerate(plan.predictions, start=1):
        console.print()
        _render_prediction(console, p, index=i)

    if explanation:
        console.print()
        console.print(
            Panel(
                Text(explanation, style="default"),
                title="[bold]Plain-English review[/bold]",
                border_style="cyan",
            )
        )


def _render_prediction(console: Console, p: Prediction, *, index: int) -> None:
    style, glyph = _SEVERITY_STYLE[p.severity]
    title = Text.assemble(
        (f"#{index}  ", "dim"),
        (f"{glyph} {p.severity.value.upper()}", style + " bold"),
        ("   "),
        (p.op.kind.value, "bold"),
        ("  on  ", "dim"),
        (p.op.table or "<n/a>", "cyan"),
    )

    body = Table.grid(padding=(0, 2))
    body.add_column(style="dim", justify="right")
    body.add_column()

    body.add_row("Lock mode", f"[bold]{p.lock_display}[/bold]")
    body.add_row(
        "Blocks",
        _yes_no("reads", p.blocks_reads) + "    " + _yes_no("writes", p.blocks_writes),
    )

    p50, p95 = p.estimated_lock_seconds
    body.add_row(
        "Est. lock duration",
        f"p50 [bold]{_fmt_seconds(p50)}[/bold]   p95 [bold]{_fmt_seconds(p95)}[/bold]",
    )
    body.add_row("Reversible", "[green]yes[/green]" if p.reversible else "[red]no[/red]")
    body.add_row("Rewrites table", _bool_text(p.profile.rewrites_table))
    if p.estimated_rows:
        body.add_row("Table size", f"~{p.estimated_rows:,} rows · {_fmt_bytes(p.table_size_bytes)}")
    if p.affected_services:
        body.add_row("Services touching table", ", ".join(p.affected_services))
    if p.affected_query_calls_per_min > 0:
        body.add_row(
            "Query traffic on table",
            f"~{p.affected_query_calls_per_min:.1f} calls/min (rough)",
        )
    body.add_row(
        "Confidence",
        f"[{_CONFIDENCE_STYLE[p.confidence]}]{p.confidence.value}[/]",
    )

    children: list = [body]
    if p.notes:
        children.append(Padding(Text(p.notes, style="italic dim"), (1, 0, 0, 0)))

    if p.warnings:
        warn_table = Table.grid(padding=(0, 1))
        warn_table.add_column()
        for w in p.warnings:
            warn_table.add_row(Text("⚠ " + w, style="yellow"))
        children.append(Padding(warn_table, (1, 0, 0, 0)))

    if p.suggestions:
        sug_lines = []
        for s in p.suggestions:
            sug_lines.append(Text("→ " + s.headline, style="bold green"))
            sug_lines.append(Text("  " + s.rationale, style="default"))
            if s.rewritten_sql:
                sug_lines.append(
                    Padding(
                        Syntax(s.rewritten_sql, "sql", theme="ansi_dark", word_wrap=True),
                        (0, 0, 0, 2),
                    )
                )
        children.append(Padding(Group(*sug_lines), (1, 0, 0, 0)))

    console.print(
        Panel(
            Group(*children),
            title=title,
            title_align="left",
            border_style=style,
        )
    )


# --- helpers ---


def _yes_no(label: str, value: bool) -> str:
    if value:
        return f"[red bold]✗ {label}[/red bold]"
    return f"[green]✓ {label} not blocked[/green]"


def _bool_text(value: bool) -> str:
    return "[red]yes[/red]" if value else "[green]no[/green]"


def _fmt_seconds(s: float) -> str:
    if s < 1:
        return f"{s*1000:.0f}ms"
    if s < 60:
        return f"{s:.1f}s"
    if s < 3600:
        return f"{s/60:.1f}m"
    return f"{s/3600:.1f}h"


def _fmt_bytes(b: int) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if b < 1024:
            return f"{b:.1f} {unit}"
        b /= 1024
    return f"{b:.1f} PB"


# --- JSON output ---


def render_plan_json(plan: MigrationPlan) -> str:
    out = {
        "source": plan.source,
        "overall_severity": plan.overall_severity.value,
        "db_connected": plan.db_connected,
        "services_in_blast_radius": plan.services_in_blast_radius,
        "operations": [
            {
                "kind": p.op.kind.value,
                "table": p.op.table,
                "raw_sql": p.op.raw_sql,
                "severity": p.severity.value,
                "confidence": p.confidence.value,
                "lock_mode": p.lock_display,
                "blocks_reads": p.blocks_reads,
                "blocks_writes": p.blocks_writes,
                "estimated_lock_seconds_p50": p.estimated_lock_seconds[0],
                "estimated_lock_seconds_p95": p.estimated_lock_seconds[1],
                "rewrites_table": p.profile.rewrites_table,
                "reversible": p.reversible,
                "table_size_bytes": p.table_size_bytes,
                "estimated_rows": p.estimated_rows,
                "affected_services": p.affected_services,
                "warnings": p.warnings,
                "suggestions": [
                    {
                        "headline": s.headline,
                        "rationale": s.rationale,
                        "rewritten_sql": s.rewritten_sql,
                    }
                    for s in p.suggestions
                ],
                "notes": p.notes,
            }
            for p in plan.predictions
        ],
    }
    return json.dumps(out, indent=2)
