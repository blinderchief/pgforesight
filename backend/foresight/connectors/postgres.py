"""Postgres introspection.

Pulls the live state we need to make per-table predictions:
  - Table size, estimated row count
  - Indexes on the table (and their sizes)
  - Top queries hitting the table (from pg_stat_statements if enabled)
  - Application names (proxy for "service" in the absence of OTel)
  - Active long-running transactions (warn before any ACCESS EXCLUSIVE op)

All queries are read-only. The connector takes a connection string and
opens a fresh autocommit connection — never holds locks.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable

import psycopg
from psycopg.rows import dict_row


@dataclass
class IndexInfo:
    name: str
    size_bytes: int
    is_unique: bool
    is_primary: bool
    definition: str


@dataclass
class QueryStat:
    query: str
    calls: int
    mean_exec_ms: float
    rows: int
    application_names: list[str] = field(default_factory=list)


@dataclass
class TableStats:
    name: str
    schema: str
    exists: bool
    estimated_rows: int
    total_size_bytes: int
    table_size_bytes: int
    indexes: list[IndexInfo] = field(default_factory=list)
    top_queries: list[QueryStat] = field(default_factory=list)
    long_running_txns: list[dict] = field(default_factory=list)
    pg_stat_statements_available: bool = False


class PgConnector:
    """Read-only Postgres introspector.

    Designed to fail soft: if pg_stat_statements isn't installed, we still
    return table-shape information. The predictor downgrades its confidence
    accordingly rather than refusing to run.
    """

    def __init__(self, dsn: str):
        self.dsn = dsn

    # --- core ---

    def fetch_table_stats(self, table: str, schema: str = "public") -> TableStats:
        with psycopg.connect(self.dsn, autocommit=True, row_factory=dict_row) as conn:
            exists = self._table_exists(conn, schema, table)
            if not exists:
                return TableStats(
                    name=table,
                    schema=schema,
                    exists=False,
                    estimated_rows=0,
                    total_size_bytes=0,
                    table_size_bytes=0,
                )

            sizes = self._sizes(conn, schema, table)
            est_rows = self._estimated_rows(conn, schema, table)
            indexes = self._indexes(conn, schema, table)
            pgss = self._pg_stat_statements_available(conn)
            top_q = self._top_queries(conn, schema, table) if pgss else []
            long_txns = self._long_running_txns(conn)

            return TableStats(
                name=table,
                schema=schema,
                exists=True,
                estimated_rows=est_rows,
                total_size_bytes=sizes["total"],
                table_size_bytes=sizes["table"],
                indexes=indexes,
                top_queries=top_q,
                long_running_txns=long_txns,
                pg_stat_statements_available=pgss,
            )

    # --- helpers ---

    def _table_exists(self, conn, schema: str, table: str) -> bool:
        cur = conn.execute(
            """
            SELECT 1
              FROM pg_class c
              JOIN pg_namespace n ON n.oid = c.relnamespace
             WHERE n.nspname = %s AND c.relname = %s AND c.relkind IN ('r','p')
            """,
            (schema, table),
        )
        return cur.fetchone() is not None

    def _sizes(self, conn, schema: str, table: str) -> dict:
        qualified = f'"{schema}"."{table}"'
        cur = conn.execute(
            """
            SELECT pg_total_relation_size(%s::regclass) AS total,
                   pg_relation_size(%s::regclass)       AS tbl
            """,
            (qualified, qualified),
        )
        row = cur.fetchone()
        return {"total": row["total"] or 0, "table": row["tbl"] or 0}

    def _estimated_rows(self, conn, schema: str, table: str) -> int:
        # reltuples is maintained by ANALYZE — fast, approximate, fine for
        # our purposes. Exact count would require a full table scan.
        cur = conn.execute(
            """
            SELECT GREATEST(c.reltuples, 0)::bigint AS est
              FROM pg_class c
              JOIN pg_namespace n ON n.oid = c.relnamespace
             WHERE n.nspname = %s AND c.relname = %s
            """,
            (schema, table),
        )
        row = cur.fetchone()
        return int(row["est"]) if row else 0

    def _indexes(self, conn, schema: str, table: str) -> list[IndexInfo]:
        cur = conn.execute(
            """
            SELECT i.indexname AS name,
                   pg_relation_size(format('%I.%I', i.schemaname, i.indexname)::regclass) AS size_bytes,
                   ix.indisunique  AS is_unique,
                   ix.indisprimary AS is_primary,
                   i.indexdef      AS definition
              FROM pg_indexes i
              JOIN pg_class c       ON c.relname = i.indexname
              JOIN pg_index ix      ON ix.indexrelid = c.oid
             WHERE i.schemaname = %s AND i.tablename = %s
             ORDER BY size_bytes DESC
            """,
            (schema, table),
        )
        return [
            IndexInfo(
                name=r["name"],
                size_bytes=r["size_bytes"] or 0,
                is_unique=r["is_unique"],
                is_primary=r["is_primary"],
                definition=r["definition"],
            )
            for r in cur.fetchall()
        ]

    def _pg_stat_statements_available(self, conn) -> bool:
        cur = conn.execute(
            "SELECT 1 FROM pg_extension WHERE extname = 'pg_stat_statements'"
        )
        return cur.fetchone() is not None

    def _top_queries(self, conn, schema: str, table: str, limit: int = 10) -> list[QueryStat]:
        # pg_stat_statements doesn't tell us *which* tables a query touches —
        # we approximate by substring match on the qualified or bare name.
        # Good enough for the MVP; a real implementation would parse each
        # query with sqlglot and build a precise table->query index.
        like = f"%{table}%"
        try:
            cur = conn.execute(
                """
                SELECT query,
                       calls,
                       mean_exec_time AS mean_exec_ms,
                       rows
                  FROM pg_stat_statements
                 WHERE query ILIKE %s
                 ORDER BY calls DESC
                 LIMIT %s
                """,
                (like, limit),
            )
            return [
                QueryStat(
                    query=r["query"],
                    calls=r["calls"],
                    mean_exec_ms=float(r["mean_exec_ms"] or 0),
                    rows=r["rows"],
                )
                for r in cur.fetchall()
            ]
        except psycopg.errors.UndefinedTable:
            # extension installed but view unavailable in this DB
            return []

    def _long_running_txns(self, conn, threshold_seconds: int = 60) -> list[dict]:
        cur = conn.execute(
            """
            SELECT pid,
                   usename,
                   application_name,
                   state,
                   EXTRACT(EPOCH FROM (now() - xact_start))::int AS xact_age_seconds,
                   query
              FROM pg_stat_activity
             WHERE xact_start IS NOT NULL
               AND xact_start < now() - (%s || ' seconds')::interval
               AND pid <> pg_backend_pid()
             ORDER BY xact_age_seconds DESC
            """,
            (threshold_seconds,),
        )
        return [dict(r) for r in cur.fetchall()]

    def application_names_for_tables(self, tables: Iterable[str]) -> dict[str, list[str]]:
        """Map each table to the application_names currently/recently active.

        This is a coarse stand-in for service mapping. In a real deployment
        we'd join OTel trace data; here we use what Postgres already knows.
        """
        out: dict[str, list[str]] = {t: [] for t in tables}
        with psycopg.connect(self.dsn, autocommit=True, row_factory=dict_row) as conn:
            cur = conn.execute(
                """
                SELECT DISTINCT application_name, query
                  FROM pg_stat_activity
                 WHERE application_name <> ''
                   AND query <> ''
                """
            )
            for row in cur.fetchall():
                app = row["application_name"]
                q = row["query"]
                for t in out:
                    if t and t in q and app not in out[t]:
                        out[t].append(app)
        return out
