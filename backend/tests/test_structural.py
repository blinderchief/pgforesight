from foresight.connectors.postgres import TableStats
from foresight.parser import OpKind, parse_migration
from foresight.world_model.structural import Confidence, Severity, predict


def _stats(rows: int = 100_000, table_bytes: int = 50 * 1024 * 1024) -> TableStats:
    return TableStats(
        name="orders",
        schema="public",
        exists=True,
        estimated_rows=rows,
        total_size_bytes=table_bytes,
        table_size_bytes=table_bytes,
        pg_stat_statements_available=True,
    )


def test_concurrent_index_is_safe():
    op = parse_migration(
        "CREATE INDEX CONCURRENTLY orders_status_idx ON orders(status);"
    )[0]
    p = predict(op, _stats(), None)
    assert not p.blocks_reads
    assert not p.blocks_writes
    assert p.severity in (Severity.SAFE, Severity.LOW)


def test_non_concurrent_index_blocks_writes_but_not_reads():
    op = parse_migration("CREATE INDEX orders_status_idx ON orders(status);")[0]
    p = predict(op, _stats(), None)
    assert not p.blocks_reads
    assert p.blocks_writes


def test_non_concurrent_index_suggests_concurrent_alternative():
    op = parse_migration("CREATE INDEX orders_status_idx ON orders(status);")[0]
    p = predict(op, _stats(), None)
    assert any("CONCURRENTLY" in (s.rewritten_sql or "") for s in p.suggestions)


def test_set_not_null_on_large_table_is_critical():
    op = parse_migration("ALTER TABLE orders ALTER COLUMN status SET NOT NULL;")[0]
    # 10 GB table with 100M rows
    p = predict(op, _stats(rows=100_000_000, table_bytes=10 * 1024**3), None)
    assert p.severity == Severity.CRITICAL
    assert p.blocks_reads and p.blocks_writes
    # Should suggest the CHECK + VALIDATE pattern
    assert any("VALIDATE" in (s.rewritten_sql or "") for s in p.suggestions)


def test_drop_column_critical_and_irreversible():
    op = parse_migration("ALTER TABLE orders DROP COLUMN status;")[0]
    p = predict(op, _stats(), None)
    assert p.severity == Severity.CRITICAL
    assert p.reversible is False


def test_add_not_null_column_on_populated_table_is_critical():
    op = parse_migration("ALTER TABLE orders ADD COLUMN region text NOT NULL;")[0]
    p = predict(op, _stats(rows=50_000), None)
    assert p.severity == Severity.CRITICAL


def test_add_nullable_column_safe():
    op = parse_migration("ALTER TABLE orders ADD COLUMN notes text;")[0]
    p = predict(op, _stats(), None)
    assert p.severity == Severity.SAFE


def test_validate_constraint_safe():
    op = parse_migration("ALTER TABLE orders VALIDATE CONSTRAINT foo;")[0]
    p = predict(op, _stats(), None)
    assert not p.blocks_reads
    assert not p.blocks_writes


def test_no_stats_means_low_confidence():
    op = parse_migration("CREATE INDEX foo_idx ON orders(status);")[0]
    p = predict(op, None, None)
    assert p.confidence == Confidence.LOW


def test_warning_when_long_running_txn():
    op = parse_migration("ALTER TABLE orders ALTER COLUMN status SET NOT NULL;")[0]
    stats = _stats()
    stats.long_running_txns = [{"xact_age_seconds": 300, "pid": 1234}]
    p = predict(op, stats, None)
    assert any("transaction open for 300s" in w for w in p.warnings)


def test_table_doesnt_exist_warning():
    op = parse_migration("ALTER TABLE missing ADD COLUMN x text;")[0]
    stats = TableStats(
        name="missing",
        schema="public",
        exists=False,
        estimated_rows=0,
        total_size_bytes=0,
        table_size_bytes=0,
    )
    p = predict(op, stats, None)
    assert any("does not exist" in w for w in p.warnings)
