"""Migration planner — top-level orchestrator.

Pulls together: parsing → introspection → graph build → per-op prediction →
roll-up to a single plan with overall severity and aggregated suggestions.

The planner is deliberately stateless and returns a structured `MigrationPlan`
that any renderer (terminal, JSON, web UI) can consume.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from foresight.connectors import PgConnector
from foresight.parser import MigrationOp, parse_migration
from foresight.state import build_data_graph
from foresight.world_model import Prediction, predict
from foresight.world_model.structural import Severity


@dataclass
class MigrationPlan:
    source: str
    ops: list[MigrationOp]
    predictions: list[Prediction]
    overall_severity: Severity
    db_connected: bool
    services_in_blast_radius: list[str] = field(default_factory=list)

    @property
    def is_safe(self) -> bool:
        return self.overall_severity in (Severity.SAFE, Severity.LOW)


def plan_migration(
    sql_source: str | Path,
    dsn: str | None = None,
) -> MigrationPlan:
    """Produce a `MigrationPlan` for a SQL file or string.

    If `dsn` is None, runs in "static mode" — predictions use only the
    rule-based knowledge in the lock matrix, with low confidence and no
    blast-radius / size estimates. This makes the tool useful in CI even
    against ephemeral DBs.
    """
    source_label = str(sql_source) if isinstance(sql_source, Path) else "<inline>"
    ops = parse_migration(sql_source)

    if dsn:
        connector = PgConnector(dsn)
        db_connected = True
        candidate_tables = sorted({op.table for op in ops if op.table})
        try:
            data_graph = build_data_graph(connector, candidate_tables)
        except Exception:
            data_graph = None
        predictions = []
        for op in ops:
            stats = None
            if op.table:
                try:
                    stats = connector.fetch_table_stats(op.table)
                except Exception:
                    stats = None
            predictions.append(predict(op, stats, data_graph))
    else:
        db_connected = False
        predictions = [predict(op, None, None) for op in ops]

    overall = _rollup_severity(predictions)
    services = sorted({s for p in predictions for s in p.affected_services})

    return MigrationPlan(
        source=source_label,
        ops=ops,
        predictions=predictions,
        overall_severity=overall,
        db_connected=db_connected,
        services_in_blast_radius=services,
    )


_SEVERITY_RANK = {
    Severity.SAFE: 0,
    Severity.LOW: 1,
    Severity.MEDIUM: 2,
    Severity.HIGH: 3,
    Severity.CRITICAL: 4,
}


def _rollup_severity(predictions: list[Prediction]) -> Severity:
    if not predictions:
        return Severity.SAFE
    return max(predictions, key=lambda p: _SEVERITY_RANK[p.severity]).severity
