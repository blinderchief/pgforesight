"""Postgres lock matrix and per-operation lock profile knowledge base.

Source: PostgreSQL 16 docs, "Explicit Locking" chapter, plus the lock-mode
acquisition table for ALTER TABLE in src/backend/commands/tablecmds.c. We
encode that knowledge as data so the predictor can answer:

  - Which lock will this op take?
  - Will that lock block reads / writes / both?
  - Does the op scan the whole table? Rewrite it?
  - Is the lock held for the full duration of a table scan?

This is a structural model — it doesn't need ML. The constants here are
high-leverage: getting them right means the predictor is correct on the
common cases that bite teams in production.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum

from foresight.parser import OpKind


class LockMode(IntEnum):
    """Postgres lock modes, ordered by strength (higher = stronger)."""

    ACCESS_SHARE = 1
    ROW_SHARE = 2
    ROW_EXCLUSIVE = 3
    SHARE_UPDATE_EXCLUSIVE = 4
    SHARE = 5
    SHARE_ROW_EXCLUSIVE = 6
    EXCLUSIVE = 7
    ACCESS_EXCLUSIVE = 8

    @property
    def display(self) -> str:
        return self.name.replace("_", " ")


# Conflict matrix: for each lock mode, which modes does it conflict with?
# Source: postgresql.org/docs/current/explicit-locking.html#TABLE-LOCK-COMPATIBILITY
_CONFLICTS: dict[LockMode, frozenset[LockMode]] = {
    LockMode.ACCESS_SHARE: frozenset({LockMode.ACCESS_EXCLUSIVE}),
    LockMode.ROW_SHARE: frozenset({LockMode.EXCLUSIVE, LockMode.ACCESS_EXCLUSIVE}),
    LockMode.ROW_EXCLUSIVE: frozenset(
        {
            LockMode.SHARE,
            LockMode.SHARE_ROW_EXCLUSIVE,
            LockMode.EXCLUSIVE,
            LockMode.ACCESS_EXCLUSIVE,
        }
    ),
    LockMode.SHARE_UPDATE_EXCLUSIVE: frozenset(
        {
            LockMode.SHARE_UPDATE_EXCLUSIVE,
            LockMode.SHARE,
            LockMode.SHARE_ROW_EXCLUSIVE,
            LockMode.EXCLUSIVE,
            LockMode.ACCESS_EXCLUSIVE,
        }
    ),
    LockMode.SHARE: frozenset(
        {
            LockMode.ROW_EXCLUSIVE,
            LockMode.SHARE_UPDATE_EXCLUSIVE,
            LockMode.SHARE_ROW_EXCLUSIVE,
            LockMode.EXCLUSIVE,
            LockMode.ACCESS_EXCLUSIVE,
        }
    ),
    LockMode.SHARE_ROW_EXCLUSIVE: frozenset(
        {
            LockMode.ROW_EXCLUSIVE,
            LockMode.SHARE_UPDATE_EXCLUSIVE,
            LockMode.SHARE,
            LockMode.SHARE_ROW_EXCLUSIVE,
            LockMode.EXCLUSIVE,
            LockMode.ACCESS_EXCLUSIVE,
        }
    ),
    LockMode.EXCLUSIVE: frozenset(
        {
            LockMode.ROW_SHARE,
            LockMode.ROW_EXCLUSIVE,
            LockMode.SHARE_UPDATE_EXCLUSIVE,
            LockMode.SHARE,
            LockMode.SHARE_ROW_EXCLUSIVE,
            LockMode.EXCLUSIVE,
            LockMode.ACCESS_EXCLUSIVE,
        }
    ),
    LockMode.ACCESS_EXCLUSIVE: frozenset(
        {
            LockMode.ACCESS_SHARE,
            LockMode.ROW_SHARE,
            LockMode.ROW_EXCLUSIVE,
            LockMode.SHARE_UPDATE_EXCLUSIVE,
            LockMode.SHARE,
            LockMode.SHARE_ROW_EXCLUSIVE,
            LockMode.EXCLUSIVE,
            LockMode.ACCESS_EXCLUSIVE,
        }
    ),
}

# Lock modes acquired by reads vs writes — used for "blocks_reads / blocks_writes"
_READ_LOCK = LockMode.ACCESS_SHARE
_WRITE_LOCK = LockMode.ROW_EXCLUSIVE


def conflicts_with(a: LockMode, b: LockMode) -> bool:
    return b in _CONFLICTS[a]


def blocks(lock: LockMode) -> tuple[bool, bool]:
    """Return (blocks_reads, blocks_writes) for a held lock.

    Reads acquire ACCESS SHARE; writes (INSERT/UPDATE/DELETE) acquire
    ROW EXCLUSIVE. We check whether `lock` conflicts with each.
    """
    return (
        conflicts_with(lock, _READ_LOCK),
        conflicts_with(lock, _WRITE_LOCK),
    )


@dataclass(frozen=True)
class OpProfile:
    """Static profile of a migration operation's locking behavior.

    `holds_for_scan` means the lock is held for the duration of a full
    table scan — this is what makes some operations dangerous on large
    tables even when their lock mode looks innocent.
    """

    lock: LockMode
    holds_for_scan: bool
    rewrites_table: bool
    reversible: bool
    notes: str = ""


# The core knowledge base. Hand-curated from the Postgres source.
# Numbers and behaviors verified against PG 12-16; behaviors stable across
# this range for the operations covered here.
#
# Key gotchas this captures:
#   - ADD COLUMN with non-volatile DEFAULT: PG 11+ doesn't rewrite the table.
#     But adding NOT NULL with no default rewrites (or fails).
#   - SET NOT NULL: takes ACCESS EXCLUSIVE *and* scans the table to verify.
#     This is the classic "innocent-looking line takes the site down" op.
#   - CREATE INDEX (non-concurrent): SHARE lock, blocks writes for the full
#     build duration. CONCURRENTLY uses SHARE UPDATE EXCLUSIVE and doesn't
#     block writes — but takes ~2x as long and can fail leaving INVALID idx.
_PROFILES: dict[OpKind, OpProfile] = {
    # --- INDEXES ---
    OpKind.CREATE_INDEX: OpProfile(
        lock=LockMode.SHARE,
        holds_for_scan=True,
        rewrites_table=False,
        reversible=True,
        notes="Blocks writes for the full index build duration. Use CONCURRENTLY in production.",
    ),
    OpKind.CREATE_INDEX_CONCURRENTLY: OpProfile(
        lock=LockMode.SHARE_UPDATE_EXCLUSIVE,
        holds_for_scan=True,
        rewrites_table=False,
        reversible=True,
        notes="Does not block reads or writes. ~2x slower than non-concurrent. Cannot run in a transaction. May leave INVALID index on failure — re-check.",
    ),
    OpKind.DROP_INDEX: OpProfile(
        lock=LockMode.ACCESS_EXCLUSIVE,
        holds_for_scan=False,
        rewrites_table=False,
        reversible=False,
        notes="Brief but blocks all reads and writes. Use DROP INDEX CONCURRENTLY in production.",
    ),
    OpKind.DROP_INDEX_CONCURRENTLY: OpProfile(
        lock=LockMode.SHARE_UPDATE_EXCLUSIVE,
        holds_for_scan=False,
        rewrites_table=False,
        reversible=False,
        notes="Does not block reads or writes. Cannot run in a transaction.",
    ),
    # --- COLUMNS ---
    OpKind.ADD_COLUMN_NULLABLE: OpProfile(
        lock=LockMode.ACCESS_EXCLUSIVE,
        holds_for_scan=False,
        rewrites_table=False,
        reversible=True,
        notes="Brief metadata-only operation. Safe at any table size.",
    ),
    OpKind.ADD_COLUMN_NOT_NULL_DEFAULT: OpProfile(
        # Since PG 11, non-volatile defaults are stored as metadata and don't
        # rewrite the table. Volatile defaults (e.g. random()) still rewrite.
        lock=LockMode.ACCESS_EXCLUSIVE,
        holds_for_scan=False,
        rewrites_table=False,
        reversible=True,
        notes="PG 11+: non-volatile DEFAULT is metadata-only. Volatile DEFAULT rewrites the whole table — verify the default is non-volatile.",
    ),
    OpKind.ADD_COLUMN_NOT_NULL: OpProfile(
        lock=LockMode.ACCESS_EXCLUSIVE,
        holds_for_scan=True,
        rewrites_table=True,
        reversible=True,
        notes="Adding NOT NULL without a DEFAULT requires every row to have a value. On an empty or new table this is fine; on a populated table this will fail unless every row already has a value via another mechanism. Strongly prefer: add nullable, backfill, then SET NOT NULL with NOT VALID + VALIDATE pattern.",
    ),
    OpKind.DROP_COLUMN: OpProfile(
        lock=LockMode.ACCESS_EXCLUSIVE,
        holds_for_scan=False,
        rewrites_table=False,
        reversible=False,
        notes="Brief lock but DESTRUCTIVE and irreversible. Application code must already have stopped reading this column. Storage is reclaimed only on next VACUUM FULL or table rewrite.",
    ),
    OpKind.ALTER_COLUMN_TYPE: OpProfile(
        lock=LockMode.ACCESS_EXCLUSIVE,
        holds_for_scan=True,
        rewrites_table=True,
        reversible=False,
        notes="Most type changes rewrite the table and rebuild every index. Lock is held for the full rewrite. Some narrow widening changes (e.g. varchar(N)→varchar(M) where M>N) skip the rewrite.",
    ),
    OpKind.SET_NOT_NULL: OpProfile(
        lock=LockMode.ACCESS_EXCLUSIVE,
        holds_for_scan=True,
        rewrites_table=False,
        reversible=True,
        notes="ACCESS EXCLUSIVE held while scanning every row to verify no NULLs. On a large table this blocks all reads and writes for minutes. Safer pattern: ADD CHECK (col IS NOT NULL) NOT VALID, then VALIDATE CONSTRAINT (no full lock), then SET NOT NULL (PG 12+ uses the validated check to skip the scan).",
    ),
    OpKind.DROP_NOT_NULL: OpProfile(
        lock=LockMode.ACCESS_EXCLUSIVE,
        holds_for_scan=False,
        rewrites_table=False,
        reversible=True,
        notes="Brief metadata-only operation.",
    ),
    # --- CONSTRAINTS ---
    OpKind.ADD_FOREIGN_KEY: OpProfile(
        lock=LockMode.SHARE_ROW_EXCLUSIVE,
        holds_for_scan=True,
        rewrites_table=False,
        reversible=True,
        notes="Locks both the source and target tables against writes while validating every row. Use ADD CONSTRAINT ... NOT VALID + VALIDATE CONSTRAINT for online operation.",
    ),
    OpKind.ADD_FOREIGN_KEY_NOT_VALID: OpProfile(
        lock=LockMode.SHARE_ROW_EXCLUSIVE,
        holds_for_scan=False,
        rewrites_table=False,
        reversible=True,
        notes="Does not validate existing rows. Brief lock. New writes are checked. Follow with VALIDATE CONSTRAINT in a separate migration.",
    ),
    OpKind.ADD_CHECK: OpProfile(
        lock=LockMode.ACCESS_EXCLUSIVE,
        holds_for_scan=True,
        rewrites_table=False,
        reversible=True,
        notes="Lock held while scanning every row. Use NOT VALID + VALIDATE CONSTRAINT.",
    ),
    OpKind.ADD_CHECK_NOT_VALID: OpProfile(
        lock=LockMode.ACCESS_EXCLUSIVE,
        holds_for_scan=False,
        rewrites_table=False,
        reversible=True,
        notes="Brief lock. Existing rows not validated. New writes are checked.",
    ),
    OpKind.VALIDATE_CONSTRAINT: OpProfile(
        lock=LockMode.SHARE_UPDATE_EXCLUSIVE,
        holds_for_scan=True,
        rewrites_table=False,
        reversible=True,
        notes="Does not block reads or writes. Held for the duration of a full table scan.",
    ),
    # --- TABLES ---
    OpKind.DROP_TABLE: OpProfile(
        lock=LockMode.ACCESS_EXCLUSIVE,
        holds_for_scan=False,
        rewrites_table=False,
        reversible=False,
        notes="DESTRUCTIVE and irreversible. Verify no application reads/writes this table before running.",
    ),
    OpKind.CREATE_TABLE: OpProfile(
        lock=LockMode.ACCESS_EXCLUSIVE,
        holds_for_scan=False,
        rewrites_table=False,
        reversible=True,
        notes="No existing table to lock; the lock is on the new relation.",
    ),
    OpKind.RENAME_TABLE: OpProfile(
        lock=LockMode.ACCESS_EXCLUSIVE,
        holds_for_scan=False,
        rewrites_table=False,
        reversible=True,
        notes="Brief lock but BREAKS application code that references the old name. Coordinate with deploys.",
    ),
    OpKind.RENAME_COLUMN: OpProfile(
        lock=LockMode.ACCESS_EXCLUSIVE,
        holds_for_scan=False,
        rewrites_table=False,
        reversible=True,
        notes="Brief lock but BREAKS application code referencing the old name. Use the expand-contract pattern: add new column, dual-write, migrate reads, drop old.",
    ),
    # --- DATA ---
    OpKind.UPDATE_DATA: OpProfile(
        lock=LockMode.ROW_EXCLUSIVE,
        holds_for_scan=True,
        rewrites_table=False,
        reversible=False,
        notes="Row-level locks. A bulk UPDATE without batching can hold many row locks and bloat the table. Batch with LIMIT + WHERE on indexed column.",
    ),
    OpKind.DELETE_DATA: OpProfile(
        lock=LockMode.ROW_EXCLUSIVE,
        holds_for_scan=True,
        rewrites_table=False,
        reversible=False,
        notes="Row-level locks. DESTRUCTIVE. Bulk DELETE without batching can bloat the table and accumulate dead tuples.",
    ),
    OpKind.UNKNOWN: OpProfile(
        lock=LockMode.ACCESS_EXCLUSIVE,
        holds_for_scan=False,
        rewrites_table=False,
        reversible=False,
        notes="Operation could not be classified. Treating as worst-case (ACCESS EXCLUSIVE, irreversible). Review manually.",
    ),
}


def profile_for(kind: OpKind) -> OpProfile:
    return _PROFILES.get(kind, _PROFILES[OpKind.UNKNOWN])
