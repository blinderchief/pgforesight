"""Parse Postgres migration SQL into typed operations.

We use sqlglot for a real AST instead of regex hacks, then normalize each
statement into a `MigrationOp` whose `kind` drives downstream lock-behavior
prediction. Anything we cannot classify becomes `OpKind.UNKNOWN` so the
caller can decide to refuse the prediction (rather than silently lying).
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

import sqlglot
from sqlglot import expressions as exp

# Sqlglot logs a warning every time it falls back to a Command node
# (e.g. for VALIDATE CONSTRAINT). We *handle* that case explicitly and
# don't want the noise on the CLI.
logging.getLogger("sqlglot").setLevel(logging.ERROR)


class OpKind(str, Enum):
    CREATE_INDEX = "create_index"
    CREATE_INDEX_CONCURRENTLY = "create_index_concurrently"
    DROP_INDEX = "drop_index"
    DROP_INDEX_CONCURRENTLY = "drop_index_concurrently"
    ADD_COLUMN_NULLABLE = "add_column_nullable"
    ADD_COLUMN_NOT_NULL = "add_column_not_null"
    ADD_COLUMN_NOT_NULL_DEFAULT = "add_column_not_null_default"
    DROP_COLUMN = "drop_column"
    ALTER_COLUMN_TYPE = "alter_column_type"
    SET_NOT_NULL = "set_not_null"
    DROP_NOT_NULL = "drop_not_null"
    ADD_FOREIGN_KEY = "add_foreign_key"
    ADD_FOREIGN_KEY_NOT_VALID = "add_foreign_key_not_valid"
    VALIDATE_CONSTRAINT = "validate_constraint"
    ADD_CHECK = "add_check"
    ADD_CHECK_NOT_VALID = "add_check_not_valid"
    DROP_TABLE = "drop_table"
    CREATE_TABLE = "create_table"
    RENAME_TABLE = "rename_table"
    RENAME_COLUMN = "rename_column"
    UPDATE_DATA = "update_data"
    DELETE_DATA = "delete_data"
    UNKNOWN = "unknown"


@dataclass
class MigrationOp:
    kind: OpKind
    table: str | None
    raw_sql: str
    # Operation-specific payload — kept loose on purpose so each predictor
    # can pull what it needs without inflating the dataclass surface.
    details: dict = field(default_factory=dict)

    @property
    def is_destructive(self) -> bool:
        return self.kind in {
            OpKind.DROP_TABLE,
            OpKind.DROP_COLUMN,
            OpKind.DELETE_DATA,
        }


# Sqlglot doesn't expose CONCURRENTLY on Index nodes consistently across
# versions; sniff the raw token stream as a backstop.
_CONCURRENTLY_RE = re.compile(r"\bconcurrently\b", re.IGNORECASE)
_NOT_VALID_RE = re.compile(r"\bnot\s+valid\b", re.IGNORECASE)
_VALIDATE_CONSTRAINT_RE = re.compile(r"\bvalidate\s+constraint\b", re.IGNORECASE)


def parse_migration(sql_text: str | Path) -> list[MigrationOp]:
    """Parse a migration file or string into one or more ops.

    Splits on semicolons via sqlglot (comment-aware), then classifies each
    statement. Empty / comment-only statements are skipped.
    """
    if isinstance(sql_text, Path):
        sql_text = sql_text.read_text()

    ops: list[MigrationOp] = []
    # Best-effort whole-file parse first; on failure, split by `;` and
    # classify each chunk independently. We never want to refuse a file
    # outright — unparseable statements become OpKind.UNKNOWN.
    try:
        parsed = sqlglot.parse(sql_text, read="postgres")
    except Exception:
        parsed = []
        for chunk in _split_sql(sql_text):
            try:
                parsed.extend(sqlglot.parse(chunk, read="postgres"))
            except Exception:
                ops.append(MigrationOp(kind=OpKind.UNKNOWN, table=None, raw_sql=chunk))

    for stmt in parsed:
        if stmt is None:
            continue
        raw = stmt.sql(dialect="postgres")
        op = _classify(stmt, raw)
        if op is not None:
            ops.append(op)
    return ops


def _split_sql(text: str) -> list[str]:
    # Naive splitter — fine because we only fall back here when the proper
    # parser already failed.
    return [s.strip() for s in text.split(";") if s.strip()]


def _classify(stmt: exp.Expression, raw: str) -> MigrationOp | None:
    if isinstance(stmt, exp.Create):
        return _classify_create(stmt, raw)
    if isinstance(stmt, exp.Drop):
        return _classify_drop(stmt, raw)
    if stmt.__class__.__name__ in ("Alter", "AlterTable"):
        return _classify_alter(stmt, raw)
    if isinstance(stmt, exp.Update):
        return MigrationOp(
            kind=OpKind.UPDATE_DATA,
            table=_table_name(stmt.this),
            raw_sql=raw,
        )
    if isinstance(stmt, exp.Delete):
        return MigrationOp(
            kind=OpKind.DELETE_DATA,
            table=_table_name(stmt.this),
            raw_sql=raw,
        )
    # Sqlglot wraps ALTER ... VALIDATE CONSTRAINT and similar Postgres-only
    # forms in a generic Command node. Catch those by raw-SQL inspection
    # rather than letting them fall to UNKNOWN.
    return _classify_by_raw(raw)


def _classify_by_raw(raw: str) -> MigrationOp:
    upper = raw.upper()
    if _VALIDATE_CONSTRAINT_RE.search(raw):
        # Try to recover the table name: ALTER TABLE <t> VALIDATE CONSTRAINT ...
        m = re.search(r"ALTER\s+TABLE\s+(?:ONLY\s+)?([\"\w\.]+)", raw, re.IGNORECASE)
        table = m.group(1).strip('"') if m else None
        if "." in (table or ""):
            table = table.split(".", 1)[1]
        return MigrationOp(kind=OpKind.VALIDATE_CONSTRAINT, table=table, raw_sql=raw)
    if upper.startswith("ALTER TABLE") and "RENAME COLUMN" in upper:
        m = re.search(r"ALTER\s+TABLE\s+(?:ONLY\s+)?([\"\w\.]+)", raw, re.IGNORECASE)
        table = m.group(1).strip('"') if m else None
        return MigrationOp(kind=OpKind.RENAME_COLUMN, table=table, raw_sql=raw)
    if upper.startswith("ALTER TABLE") and "RENAME TO" in upper:
        m = re.search(r"ALTER\s+TABLE\s+(?:ONLY\s+)?([\"\w\.]+)", raw, re.IGNORECASE)
        table = m.group(1).strip('"') if m else None
        return MigrationOp(kind=OpKind.RENAME_TABLE, table=table, raw_sql=raw)
    return MigrationOp(kind=OpKind.UNKNOWN, table=None, raw_sql=raw)


def _classify_create(stmt: exp.Create, raw: str) -> MigrationOp | None:
    kind_str = (stmt.args.get("kind") or "").upper()
    if kind_str == "INDEX":
        concurrent = bool(_CONCURRENTLY_RE.search(raw))
        idx = stmt.this  # exp.Index
        # Index target table sits at idx.args["table"] in modern sqlglot.
        target = idx.args.get("table") if hasattr(idx, "args") else None
        table = _table_name(target) if target is not None else None
        return MigrationOp(
            kind=OpKind.CREATE_INDEX_CONCURRENTLY if concurrent else OpKind.CREATE_INDEX,
            table=table,
            raw_sql=raw,
            details={"concurrent": concurrent},
        )
    if kind_str == "TABLE":
        return MigrationOp(
            kind=OpKind.CREATE_TABLE,
            table=_table_name(stmt.this),
            raw_sql=raw,
        )
    return MigrationOp(kind=OpKind.UNKNOWN, table=None, raw_sql=raw)


def _classify_drop(stmt: exp.Drop, raw: str) -> MigrationOp | None:
    kind_str = (stmt.args.get("kind") or "").upper()
    if kind_str == "INDEX":
        concurrent = bool(_CONCURRENTLY_RE.search(raw))
        return MigrationOp(
            kind=OpKind.DROP_INDEX_CONCURRENTLY if concurrent else OpKind.DROP_INDEX,
            table=None,  # the index name is at stmt.this; table inferred later
            raw_sql=raw,
            details={"index": _table_name(stmt.this), "concurrent": concurrent},
        )
    if kind_str == "TABLE":
        return MigrationOp(
            kind=OpKind.DROP_TABLE,
            table=_table_name(stmt.this),
            raw_sql=raw,
        )
    return MigrationOp(kind=OpKind.UNKNOWN, table=None, raw_sql=raw)


def _classify_alter(stmt: exp.Expression, raw: str) -> MigrationOp:
    table = _table_name(stmt.this) if stmt.this is not None else None
    actions = stmt.args.get("actions") or []

    # ALTER TABLE can carry many actions in one statement; we collapse to the
    # *most disruptive* op for prediction purposes, but keep all in details.
    classified: list[MigrationOp] = []
    for act in actions:
        classified.append(_classify_alter_action(act, table, raw))

    if not classified:
        return MigrationOp(kind=OpKind.UNKNOWN, table=table, raw_sql=raw)

    # Pick worst-case (highest severity) op as the headline kind.
    classified.sort(key=lambda o: _severity(o.kind), reverse=True)
    headline = classified[0]
    if len(classified) > 1:
        headline.details["sub_ops"] = [
            {"kind": o.kind, "details": o.details} for o in classified[1:]
        ]
    return headline


def _classify_alter_action(act: exp.Expression, table: str | None, raw: str) -> MigrationOp:
    cls = act.__class__.__name__

    if cls == "ColumnDef":
        # ADD COLUMN
        constraints = act.args.get("constraints") or []
        not_null = any(_is_not_null(c) for c in constraints)
        default_expr = next((c for c in constraints if _is_default(c)), None)
        col_name = _name(act.this) if act.this else None
        if not_null and default_expr is not None:
            kind = OpKind.ADD_COLUMN_NOT_NULL_DEFAULT
        elif not_null:
            kind = OpKind.ADD_COLUMN_NOT_NULL
        else:
            kind = OpKind.ADD_COLUMN_NULLABLE
        return MigrationOp(
            kind=kind,
            table=table,
            raw_sql=raw,
            details={"column": col_name, "has_default": default_expr is not None},
        )

    if cls == "Drop" and (act.args.get("kind") or "").upper() == "COLUMN":
        return MigrationOp(
            kind=OpKind.DROP_COLUMN,
            table=table,
            raw_sql=raw,
            details={"column": _name(act.this)},
        )

    if cls == "AlterColumn":
        # Could be SET NOT NULL, DROP NOT NULL, TYPE change, DEFAULT change...
        col = _name(act.this)
        if act.args.get("dtype") is not None:
            return MigrationOp(
                kind=OpKind.ALTER_COLUMN_TYPE,
                table=table,
                raw_sql=raw,
                details={"column": col, "new_type": act.args["dtype"].sql()},
            )
        # SET NOT NULL vs DROP NOT NULL — sqlglot encodes as `allow_null` flag
        allow_null = act.args.get("allow_null")
        if allow_null is False:
            return MigrationOp(
                kind=OpKind.SET_NOT_NULL,
                table=table,
                raw_sql=raw,
                details={"column": col},
            )
        if allow_null is True:
            return MigrationOp(
                kind=OpKind.DROP_NOT_NULL,
                table=table,
                raw_sql=raw,
                details={"column": col},
            )
        return MigrationOp(kind=OpKind.UNKNOWN, table=table, raw_sql=raw, details={"column": col})

    if cls == "ForeignKey" or cls == "AddConstraint":
        not_valid = bool(_NOT_VALID_RE.search(raw))
        if "FOREIGN KEY" in raw.upper():
            return MigrationOp(
                kind=OpKind.ADD_FOREIGN_KEY_NOT_VALID if not_valid else OpKind.ADD_FOREIGN_KEY,
                table=table,
                raw_sql=raw,
            )
        if "CHECK" in raw.upper():
            return MigrationOp(
                kind=OpKind.ADD_CHECK_NOT_VALID if not_valid else OpKind.ADD_CHECK,
                table=table,
                raw_sql=raw,
            )

    if cls == "AlterRename" or "RENAME" in raw.upper():
        if "RENAME COLUMN" in raw.upper():
            return MigrationOp(kind=OpKind.RENAME_COLUMN, table=table, raw_sql=raw)
        return MigrationOp(kind=OpKind.RENAME_TABLE, table=table, raw_sql=raw)

    if _VALIDATE_CONSTRAINT_RE.search(raw):
        return MigrationOp(kind=OpKind.VALIDATE_CONSTRAINT, table=table, raw_sql=raw)

    return MigrationOp(kind=OpKind.UNKNOWN, table=table, raw_sql=raw)


# --- helpers ---------------------------------------------------------------


def _table_name(node: exp.Expression | None) -> str | None:
    if node is None:
        return None
    if isinstance(node, exp.Table):
        return node.name
    if isinstance(node, exp.Schema):
        return _table_name(node.this)
    if hasattr(node, "name") and node.name:
        return node.name
    return None


def _name(node: exp.Expression | None) -> str | None:
    if node is None:
        return None
    if hasattr(node, "name") and node.name:
        return node.name
    return node.sql() if hasattr(node, "sql") else str(node)


def _is_not_null(constraint: exp.Expression) -> bool:
    inner = constraint.args.get("kind") if hasattr(constraint, "args") else None
    if inner is None:
        return False
    return inner.__class__.__name__ == "NotNullColumnConstraint"


def _is_default(constraint: exp.Expression) -> bool:
    inner = constraint.args.get("kind") if hasattr(constraint, "args") else None
    if inner is None:
        return False
    return inner.__class__.__name__ == "DefaultColumnConstraint"


# Severity ranks the *headline risk* of an op for ALTER statements that
# bundle multiple actions. Higher = scarier. Used only to pick which op
# becomes the headline; full op list is preserved in details.
_SEVERITY = {
    OpKind.DROP_TABLE: 100,
    OpKind.DROP_COLUMN: 90,
    OpKind.ALTER_COLUMN_TYPE: 85,
    OpKind.SET_NOT_NULL: 80,
    OpKind.ADD_COLUMN_NOT_NULL: 75,
    OpKind.ADD_FOREIGN_KEY: 70,
    OpKind.ADD_CHECK: 65,
    OpKind.CREATE_INDEX: 60,
    OpKind.ADD_COLUMN_NOT_NULL_DEFAULT: 55,
    OpKind.RENAME_TABLE: 50,
    OpKind.RENAME_COLUMN: 45,
    OpKind.ADD_FOREIGN_KEY_NOT_VALID: 30,
    OpKind.ADD_CHECK_NOT_VALID: 25,
    OpKind.VALIDATE_CONSTRAINT: 40,
    OpKind.ADD_COLUMN_NULLABLE: 10,
    OpKind.CREATE_INDEX_CONCURRENTLY: 5,
    OpKind.DROP_INDEX_CONCURRENTLY: 5,
    OpKind.DROP_INDEX: 35,
    OpKind.DROP_NOT_NULL: 5,
    OpKind.CREATE_TABLE: 1,
    OpKind.UPDATE_DATA: 50,
    OpKind.DELETE_DATA: 60,
    OpKind.UNKNOWN: 0,
}


def _severity(kind: OpKind) -> int:
    return _SEVERITY.get(kind, 0)
