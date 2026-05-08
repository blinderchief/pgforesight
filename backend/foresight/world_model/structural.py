"""Structural (rule-based) world model.

Turns (MigrationOp + TableStats + DataGraph) into a `Prediction` that
quantifies blast radius and risk. Pure functions, no I/O, fully testable.

Design notes:
  - Confidence is a coarse 3-band signal (high / medium / low). Pretending to
    output a calibrated probability without training data would be theatre.
    Once we have a learned model on top, *that* layer outputs probabilities.
  - Lock duration estimates use simple linear-in-rows or linear-in-bytes
    models with conservative constants tuned from public benchmarks
    (Crunchy, GitLab postgres-checkup, pganalyze). They are deliberately
    pessimistic — better to over-warn than to miss a stall.
  - We never refuse to predict. UNKNOWN ops get a worst-case prediction
    with low confidence and a clear "review manually" flag.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum

from foresight.connectors.postgres import TableStats
from foresight.parser import MigrationOp, OpKind
from foresight.state import DataGraph
from foresight.world_model.lock_matrix import LockMode, OpProfile, blocks, profile_for


class Severity(str, Enum):
    SAFE = "safe"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class Confidence(str, Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


@dataclass
class Suggestion:
    headline: str
    rewritten_sql: str | None = None
    rationale: str = ""


@dataclass
class Prediction:
    op: MigrationOp
    profile: OpProfile
    severity: Severity
    confidence: Confidence
    blocks_reads: bool
    blocks_writes: bool
    estimated_lock_seconds: tuple[float, float]  # (p50, p95)
    affected_services: list[str] = field(default_factory=list)
    affected_query_calls_per_min: float = 0.0
    table_size_bytes: int = 0
    estimated_rows: int = 0
    warnings: list[str] = field(default_factory=list)
    suggestions: list[Suggestion] = field(default_factory=list)
    notes: str = ""

    @property
    def lock_display(self) -> str:
        return self.profile.lock.display

    @property
    def reversible(self) -> bool:
        return self.profile.reversible


# Empirical constants for lock-duration estimation. These are rough — they
# capture order of magnitude, not precision. They were chosen to match
# observed migration times on commodity hardware (RDS db.m6g.xlarge or
# equivalent) at the row counts we see in mid-market SaaS.
#
# Rewriting a table: Postgres needs to read every page and write a fresh
# copy. ~50 MB/s sustained on EBS gp3 is typical for the rewrite stage.
_REWRITE_THROUGHPUT_BYTES_PER_SEC = 50 * 1024 * 1024
# Scanning a table to validate (e.g. SET NOT NULL): faster — sequential
# read, no write. ~150 MB/s.
_SCAN_THROUGHPUT_BYTES_PER_SEC = 150 * 1024 * 1024
# Building a B-tree index: includes scan + sort + write. ~30 MB/s effective.
_INDEX_BUILD_THROUGHPUT_BYTES_PER_SEC = 30 * 1024 * 1024
# Floor: every operation has some baseline overhead (planning, catalog).
_MIN_OP_SECONDS = 0.05
# p95 multiplier over p50 (accounts for IO contention, autovacuum interference)
_P95_MULTIPLIER = 3.0


def predict(
    op: MigrationOp,
    table_stats: TableStats | None,
    data_graph: DataGraph | None,
) -> Prediction:
    profile = profile_for(op.kind)
    blocks_reads, blocks_writes = blocks(profile.lock)

    p50, p95 = _estimate_lock_seconds(op, profile, table_stats)

    affected_services: list[str] = []
    affected_calls = 0.0
    if data_graph is not None and op.table:
        affected_services = sorted(data_graph.services_touching(op.table))
        # pg_stat_statements is cumulative since last reset; we don't know
        # the reset time, so we report total calls and let the planner
        # convert if it has a window. For MVP we surface the raw cumulative
        # number divided by an assumed 7-day retention to get calls/min.
        # This is rough — a real impl would query pg_stat_statements_info.
        total_calls = data_graph.total_calls_against(op.table)
        affected_calls = total_calls / (7 * 24 * 60)

    severity = _severity(op, profile, table_stats, p95, blocks_reads, blocks_writes)
    confidence = _confidence(op, profile, table_stats, data_graph)

    warnings = _warnings(op, profile, table_stats)
    suggestions = _suggestions(op, profile, table_stats)

    return Prediction(
        op=op,
        profile=profile,
        severity=severity,
        confidence=confidence,
        blocks_reads=blocks_reads,
        blocks_writes=blocks_writes,
        estimated_lock_seconds=(p50, p95),
        affected_services=affected_services,
        affected_query_calls_per_min=affected_calls,
        table_size_bytes=(table_stats.table_size_bytes if table_stats else 0),
        estimated_rows=(table_stats.estimated_rows if table_stats else 0),
        warnings=warnings,
        suggestions=suggestions,
        notes=profile.notes,
    )


# --- estimation -----------------------------------------------------------


def _estimate_lock_seconds(
    op: MigrationOp,
    profile: OpProfile,
    stats: TableStats | None,
) -> tuple[float, float]:
    """Estimate (p50, p95) seconds the headline lock will be held."""
    if stats is None or not stats.exists:
        # No data → return None-equivalent. Prediction surfaces low confidence.
        return (_MIN_OP_SECONDS, _MIN_OP_SECONDS)

    table_bytes = stats.table_size_bytes

    # Rewriting dominates. Then scanning. Otherwise it's metadata.
    if profile.rewrites_table:
        secs = max(_MIN_OP_SECONDS, table_bytes / _REWRITE_THROUGHPUT_BYTES_PER_SEC)
    elif op.kind in (OpKind.CREATE_INDEX, OpKind.CREATE_INDEX_CONCURRENTLY):
        secs = max(_MIN_OP_SECONDS, table_bytes / _INDEX_BUILD_THROUGHPUT_BYTES_PER_SEC)
        if op.kind == OpKind.CREATE_INDEX_CONCURRENTLY:
            secs *= 2.0  # concurrent build is roughly 2x non-concurrent
    elif profile.holds_for_scan:
        secs = max(_MIN_OP_SECONDS, table_bytes / _SCAN_THROUGHPUT_BYTES_PER_SEC)
    else:
        secs = _MIN_OP_SECONDS

    return (secs, secs * _P95_MULTIPLIER)


def _severity(
    op: MigrationOp,
    profile: OpProfile,
    stats: TableStats | None,
    p95_seconds: float,
    blocks_reads: bool,
    blocks_writes: bool,
) -> Severity:
    """Map (lock impact, duration, destructiveness) → severity band."""
    if op.is_destructive:
        return Severity.CRITICAL

    # Operation-shape signals: some ops are inherently scary regardless of
    # whether we have live stats. We use *minimum* severity floors here so
    # the static-mode CLI is still useful in CI without a DB connection.
    if op.kind == OpKind.UNKNOWN:
        return Severity.HIGH
    if op.kind == OpKind.ADD_COLUMN_NOT_NULL:
        # Will fail outright on a populated table without a default. Even
        # without stats, default-flag this as CRITICAL — it is almost never
        # what the author intended on a non-empty table.
        if stats is None or stats.estimated_rows > 0:
            return Severity.CRITICAL
        return Severity.LOW  # stats confirm empty table
    if op.kind == OpKind.ALTER_COLUMN_TYPE:
        # Rewrites table + rebuilds indexes under ACCESS EXCLUSIVE.
        return Severity.CRITICAL if (stats and stats.estimated_rows > 100_000) else Severity.HIGH
    if op.kind == OpKind.SET_NOT_NULL:
        if stats and stats.estimated_rows > 1_000_000:
            return Severity.CRITICAL
        if stats and stats.estimated_rows > 10_000:
            return Severity.HIGH
        # Without stats, assume it's a real prod table — flag as HIGH so
        # the CHECK + VALIDATE rewrite suggestion gets attention.
        return Severity.MEDIUM if stats and stats.estimated_rows >= 0 else Severity.HIGH
    if op.kind in (OpKind.RENAME_COLUMN, OpKind.RENAME_TABLE):
        return Severity.HIGH  # short lock, big app-compat blast
    if op.kind == OpKind.CREATE_INDEX:
        # Blocks writes for the build duration. Even on small tables this
        # is "you almost always wanted CONCURRENTLY".
        return Severity.MEDIUM if (stats is None or p95_seconds < 5) else Severity.HIGH
    if op.kind == OpKind.ADD_FOREIGN_KEY:
        # Locks both source and target against writes during validation.
        return Severity.HIGH

    # Lock-impact + duration logic.
    if blocks_reads and p95_seconds >= 60:
        return Severity.CRITICAL
    if blocks_reads and p95_seconds >= 5:
        return Severity.HIGH
    if blocks_writes and p95_seconds >= 60:
        return Severity.HIGH
    if blocks_writes and p95_seconds >= 5:
        return Severity.MEDIUM
    # Brief metadata-only DDL (e.g. ADD COLUMN nullable, DROP NOT NULL,
    # VALIDATE CONSTRAINT) holds its lock for milliseconds. Surface as SAFE
    # so the signal isn't drowned out by perfectly-fine schema additions.
    if not profile.holds_for_scan and not profile.rewrites_table and p95_seconds < 1.0:
        return Severity.SAFE
    if blocks_reads or blocks_writes:
        return Severity.LOW
    return Severity.SAFE


def _confidence(
    op: MigrationOp,
    profile: OpProfile,
    stats: TableStats | None,
    graph: DataGraph | None,
) -> Confidence:
    if op.kind == OpKind.UNKNOWN:
        return Confidence.LOW
    if stats is None or not stats.exists:
        return Confidence.LOW
    has_pgss = stats.pg_stat_statements_available
    has_graph = graph is not None and bool(graph.queries)
    if has_pgss and has_graph:
        return Confidence.HIGH
    if has_pgss or has_graph:
        return Confidence.MEDIUM
    return Confidence.MEDIUM if stats.estimated_rows > 0 else Confidence.LOW


def _warnings(op: MigrationOp, profile: OpProfile, stats: TableStats | None) -> list[str]:
    out: list[str] = []
    if stats and stats.long_running_txns:
        oldest = max(t["xact_age_seconds"] for t in stats.long_running_txns)
        out.append(
            f"There is a transaction open for {oldest}s. ACCESS EXCLUSIVE locks "
            f"queue behind it — running this op now will stall all queries on "
            f"{op.table or 'the target table'} until that transaction finishes."
        )
    if stats and not stats.exists and op.kind != OpKind.CREATE_TABLE:
        out.append(
            f"Table {op.table!r} does not exist in the connected database. "
            f"Either the migration runs against a different DB or the previous "
            f"migration that creates this table has not been applied."
        )
    if op.kind == OpKind.CREATE_INDEX_CONCURRENTLY:
        out.append(
            "CREATE INDEX CONCURRENTLY cannot run inside a transaction block. "
            "Most migration frameworks wrap each migration in BEGIN/COMMIT — "
            "you'll need to disable that for this file."
        )
    if op.kind == OpKind.ADD_COLUMN_NOT_NULL and stats and stats.estimated_rows > 0:
        out.append(
            f"This will rewrite {stats.estimated_rows:,} rows under "
            f"ACCESS EXCLUSIVE. The table will be unavailable for the duration."
        )
    return out


def _suggestions(op: MigrationOp, profile: OpProfile, stats: TableStats | None) -> list[Suggestion]:
    out: list[Suggestion] = []

    if op.kind == OpKind.CREATE_INDEX:
        # Try to rewrite to CONCURRENTLY.
        rewritten = _try_rewrite_create_index_concurrently(op.raw_sql)
        out.append(
            Suggestion(
                headline="Use CREATE INDEX CONCURRENTLY",
                rewritten_sql=rewritten,
                rationale="Avoids the SHARE lock that blocks all writes for the index build duration.",
            )
        )

    if op.kind == OpKind.DROP_INDEX:
        rewritten = op.raw_sql.replace("DROP INDEX", "DROP INDEX CONCURRENTLY", 1)
        out.append(
            Suggestion(
                headline="Use DROP INDEX CONCURRENTLY",
                rewritten_sql=rewritten,
                rationale="Avoids the brief but blocking ACCESS EXCLUSIVE lock.",
            )
        )

    if op.kind == OpKind.SET_NOT_NULL:
        col = op.details.get("column", "<column>")
        tbl = op.table or "<table>"
        out.append(
            Suggestion(
                headline="Use the CHECK + VALIDATE pattern",
                rewritten_sql=(
                    f"-- Run as three separate migrations / transactions:\n"
                    f"ALTER TABLE {tbl} ADD CONSTRAINT {tbl}_{col}_not_null\n"
                    f"  CHECK ({col} IS NOT NULL) NOT VALID;\n"
                    f"-- then later:\n"
                    f"ALTER TABLE {tbl} VALIDATE CONSTRAINT {tbl}_{col}_not_null;\n"
                    f"-- then (PG 12+ uses the validated check to skip the scan):\n"
                    f"ALTER TABLE {tbl} ALTER COLUMN {col} SET NOT NULL;"
                ),
                rationale=(
                    "VALIDATE CONSTRAINT takes only SHARE UPDATE EXCLUSIVE — does not "
                    "block reads or writes. The final SET NOT NULL is then a brief "
                    "metadata flip because the check has already proved no NULLs exist."
                ),
            )
        )

    if op.kind == OpKind.ADD_COLUMN_NOT_NULL:
        col = op.details.get("column", "<column>")
        tbl = op.table or "<table>"
        out.append(
            Suggestion(
                headline="Three-step expand-contract",
                rewritten_sql=(
                    f"-- Migration 1: add nullable + default for new rows\n"
                    f"ALTER TABLE {tbl} ADD COLUMN {col} <type> DEFAULT <value>;\n"
                    f"-- Migration 2 (separate deploy): backfill in batches\n"
                    f"-- Migration 3: enforce NOT NULL via CHECK + VALIDATE pattern"
                ),
                rationale="Avoids holding ACCESS EXCLUSIVE for the rewrite of every row.",
            )
        )

    if op.kind == OpKind.ADD_FOREIGN_KEY:
        out.append(
            Suggestion(
                headline="Add NOT VALID, then VALIDATE in a separate transaction",
                rewritten_sql=(
                    "-- Migration 1:\n"
                    "ALTER TABLE ... ADD CONSTRAINT ... FOREIGN KEY (...) "
                    "REFERENCES ... NOT VALID;\n"
                    "-- Migration 2:\n"
                    "ALTER TABLE ... VALIDATE CONSTRAINT ...;"
                ),
                rationale="Splits the brief lock from the long scan; validate doesn't block writes.",
            )
        )

    if op.kind == OpKind.ALTER_COLUMN_TYPE:
        out.append(
            Suggestion(
                headline="Consider expand-contract instead of in-place type change",
                rewritten_sql=None,
                rationale=(
                    "In-place ALTER TYPE rewrites the table and rebuilds every index "
                    "under ACCESS EXCLUSIVE. The safe pattern is: add a new column with "
                    "the target type, dual-write from the application, backfill in "
                    "batches, switch reads, drop the old column."
                ),
            )
        )

    if op.kind == OpKind.RENAME_COLUMN or op.kind == OpKind.RENAME_TABLE:
        out.append(
            Suggestion(
                headline="Avoid renames in the live schema",
                rewritten_sql=None,
                rationale=(
                    "Application code or in-flight queries referencing the old name will "
                    "fail the moment this commits. Use expand-contract: create a view or "
                    "new column with the new name, migrate readers, then drop the old."
                ),
            )
        )

    if profile.holds_for_scan and stats and stats.estimated_rows > 1_000_000:
        out.append(
            Suggestion(
                headline="Schedule for low-traffic window",
                rewritten_sql=None,
                rationale=(
                    f"This op holds its lock for the duration of a full table scan, and "
                    f"{op.table} has ~{stats.estimated_rows:,} rows. Run during your "
                    f"observed traffic minimum to shrink the user-visible impact."
                ),
            )
        )

    return out


def _try_rewrite_create_index_concurrently(sql: str) -> str:
    # Naive but works for the common cases: insert CONCURRENTLY after CREATE INDEX
    # (or CREATE UNIQUE INDEX). Avoids introducing it twice.
    upper = sql.upper()
    if "CONCURRENTLY" in upper:
        return sql
    for needle in ("CREATE UNIQUE INDEX", "CREATE INDEX"):
        idx = upper.find(needle)
        if idx >= 0:
            insert_at = idx + len(needle)
            return sql[:insert_at] + " CONCURRENTLY" + sql[insert_at:]
    return sql
