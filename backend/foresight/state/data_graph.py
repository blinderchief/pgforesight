"""Data graph: which queries (and therefore which services) touch which tables.

The MVP builds this from pg_stat_statements + pg_stat_activity. Each query
text is parsed with sqlglot to extract the set of referenced tables — that
gives us a precise table -> query edge instead of the substring-match
heuristic in the connector.

The graph is intentionally a thin in-memory structure (no neo4j etc) so the
predictor can use it without external infra. We can swap in a real graph DB
once cross-customer analysis is on the roadmap.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field

import sqlglot
from sqlglot import expressions as exp

from foresight.connectors.postgres import PgConnector, QueryStat


@dataclass
class QueryNode:
    query: str
    calls: int
    mean_exec_ms: float
    tables_read: set[str] = field(default_factory=set)
    tables_written: set[str] = field(default_factory=set)
    apps: set[str] = field(default_factory=set)


@dataclass
class DataGraph:
    queries: list[QueryNode]
    table_to_readers: dict[str, list[QueryNode]] = field(default_factory=dict)
    table_to_writers: dict[str, list[QueryNode]] = field(default_factory=dict)

    def readers_of(self, table: str) -> list[QueryNode]:
        return self.table_to_readers.get(table, [])

    def writers_of(self, table: str) -> list[QueryNode]:
        return self.table_to_writers.get(table, [])

    def services_touching(self, table: str) -> set[str]:
        apps: set[str] = set()
        for q in self.readers_of(table):
            apps |= q.apps
        for q in self.writers_of(table):
            apps |= q.apps
        return apps

    def total_calls_against(self, table: str) -> int:
        return sum(q.calls for q in self.readers_of(table) + self.writers_of(table))


def build_data_graph(
    connector: PgConnector,
    candidate_tables: list[str],
) -> DataGraph:
    """Build a data graph keyed on the tables a migration touches.

    We only fetch top queries that mention any of the candidate tables — the
    full pg_stat_statements view can be huge and we don't need it all.
    """
    queries: list[QueryNode] = []

    # Pull a query sample per candidate table. Dedup by query text.
    seen: dict[str, QueryNode] = {}
    for tbl in candidate_tables:
        try:
            stats = connector.fetch_table_stats(tbl)
        except Exception:
            continue
        for q in stats.top_queries:
            node = seen.get(q.query)
            if node is None:
                node = QueryNode(
                    query=q.query,
                    calls=q.calls,
                    mean_exec_ms=q.mean_exec_ms,
                )
                seen[q.query] = node
                queries.append(node)
            _annotate_query_tables(node)

    # Attribute services via application_name.
    app_map = connector.application_names_for_tables(candidate_tables)

    table_readers: dict[str, list[QueryNode]] = defaultdict(list)
    table_writers: dict[str, list[QueryNode]] = defaultdict(list)
    for node in queries:
        for t in node.tables_read:
            table_readers[t].append(node)
            node.apps |= set(app_map.get(t, []))
        for t in node.tables_written:
            table_writers[t].append(node)
            node.apps |= set(app_map.get(t, []))

    return DataGraph(
        queries=queries,
        table_to_readers=dict(table_readers),
        table_to_writers=dict(table_writers),
    )


def _annotate_query_tables(node: QueryNode) -> None:
    """Parse the query text and split tables into read vs written."""
    try:
        parsed = sqlglot.parse_one(node.query, read="postgres")
    except Exception:
        return
    if parsed is None:
        return

    if isinstance(parsed, (exp.Insert, exp.Update, exp.Delete)):
        # Headline target is written; subqueries / FROM clauses are reads.
        target = parsed.this if not isinstance(parsed, exp.Insert) else parsed.this
        tname = _bare_table_name(target)
        if tname:
            node.tables_written.add(tname)
        # Anything else referenced is a read.
        for t in parsed.find_all(exp.Table):
            n = t.name
            if n and n != tname:
                node.tables_read.add(n)
        return

    # SELECT or anything else: all referenced tables are reads.
    for t in parsed.find_all(exp.Table):
        if t.name:
            node.tables_read.add(t.name)


def _bare_table_name(node: exp.Expression | None) -> str | None:
    if node is None:
        return None
    if isinstance(node, exp.Table):
        return node.name
    if isinstance(node, exp.Schema):
        return _bare_table_name(node.this)
    return getattr(node, "name", None)
