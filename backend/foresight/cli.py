"""Foresight CLI.

Usage:
  foresight plan <migration.sql> [--dsn ...] [--json] [--no-llm]
  foresight explain <migration.sql> [--dsn ...]
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Optional

import typer

from foresight.explainer import explain_plan
from foresight.planner import plan_migration
from foresight.render import render_plan, render_plan_json
from foresight.world_model.structural import Severity

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="Consequence-aware planner for Postgres migrations.",
)


def _resolve_dsn(dsn: Optional[str]) -> Optional[str]:
    return dsn or os.environ.get("FORESIGHT_DSN") or os.environ.get("DATABASE_URL")


@app.command()
def plan(
    migration: Path = typer.Argument(..., exists=True, readable=True, help="SQL migration file."),
    dsn: Optional[str] = typer.Option(
        None,
        "--dsn",
        help="Postgres connection string. Falls back to FORESIGHT_DSN or DATABASE_URL.",
    ),
    json_out: bool = typer.Option(False, "--json", help="Emit machine-readable JSON instead."),
    no_llm: bool = typer.Option(False, "--no-llm", help="Skip the LLM explanation."),
    fail_on: str = typer.Option(
        "critical",
        "--fail-on",
        help="Exit non-zero if overall severity is at or above this level. "
        "One of: safe, low, medium, high, critical.",
    ),
):
    """Predict the consequences of a migration before running it."""
    p = plan_migration(migration, dsn=_resolve_dsn(dsn))
    if json_out:
        typer.echo(render_plan_json(p))
    else:
        explanation = None if no_llm else explain_plan(p)
        render_plan(p, explanation=explanation)

    threshold = _parse_severity(fail_on)
    if _severity_rank(p.overall_severity) >= _severity_rank(threshold):
        raise typer.Exit(code=2)


@app.command()
def explain(
    migration: Path = typer.Argument(..., exists=True, readable=True),
    dsn: Optional[str] = typer.Option(None, "--dsn"),
):
    """Run the planner and emit only the plain-English explanation."""
    p = plan_migration(migration, dsn=_resolve_dsn(dsn))
    typer.echo(explain_plan(p))


def _parse_severity(s: str) -> Severity:
    try:
        return Severity(s.lower())
    except ValueError:
        typer.echo(f"Invalid severity {s!r}", err=True)
        raise typer.Exit(code=64)


_SEVERITY_RANK = {
    Severity.SAFE: 0,
    Severity.LOW: 1,
    Severity.MEDIUM: 2,
    Severity.HIGH: 3,
    Severity.CRITICAL: 4,
}


def _severity_rank(s: Severity) -> int:
    return _SEVERITY_RANK[s]


def main() -> None:  # pragma: no cover
    app()


if __name__ == "__main__":  # pragma: no cover
    main()
