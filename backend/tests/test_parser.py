from foresight.parser import OpKind, parse_migration


def test_create_index_basic():
    ops = parse_migration("CREATE INDEX foo_idx ON foo(bar);")
    assert len(ops) == 1
    assert ops[0].kind == OpKind.CREATE_INDEX
    assert ops[0].table == "foo"
    assert ops[0].details["concurrent"] is False


def test_create_index_concurrently():
    ops = parse_migration("CREATE INDEX CONCURRENTLY foo_idx ON foo(bar);")
    assert len(ops) == 1
    assert ops[0].kind == OpKind.CREATE_INDEX_CONCURRENTLY
    assert ops[0].details["concurrent"] is True


def test_unique_index_concurrent():
    ops = parse_migration("CREATE UNIQUE INDEX CONCURRENTLY foo_uniq ON foo(bar);")
    assert ops[0].kind == OpKind.CREATE_INDEX_CONCURRENTLY


def test_drop_table_destructive():
    ops = parse_migration("DROP TABLE foo;")
    assert ops[0].kind == OpKind.DROP_TABLE
    assert ops[0].is_destructive


def test_alter_table_drop_column():
    ops = parse_migration("ALTER TABLE foo DROP COLUMN bar;")
    assert ops[0].kind == OpKind.DROP_COLUMN
    assert ops[0].table == "foo"
    assert ops[0].details["column"] == "bar"


def test_add_column_nullable():
    ops = parse_migration("ALTER TABLE foo ADD COLUMN bar text;")
    assert ops[0].kind == OpKind.ADD_COLUMN_NULLABLE
    assert ops[0].details["column"] == "bar"


def test_add_column_not_null():
    ops = parse_migration("ALTER TABLE foo ADD COLUMN bar text NOT NULL;")
    assert ops[0].kind == OpKind.ADD_COLUMN_NOT_NULL


def test_add_column_not_null_with_default():
    ops = parse_migration("ALTER TABLE foo ADD COLUMN bar text NOT NULL DEFAULT 'x';")
    assert ops[0].kind == OpKind.ADD_COLUMN_NOT_NULL_DEFAULT
    assert ops[0].details["has_default"] is True


def test_set_not_null():
    ops = parse_migration("ALTER TABLE foo ALTER COLUMN bar SET NOT NULL;")
    assert ops[0].kind == OpKind.SET_NOT_NULL


def test_drop_not_null():
    ops = parse_migration("ALTER TABLE foo ALTER COLUMN bar DROP NOT NULL;")
    assert ops[0].kind == OpKind.DROP_NOT_NULL


def test_alter_column_type():
    ops = parse_migration("ALTER TABLE foo ALTER COLUMN bar TYPE bigint;")
    assert ops[0].kind == OpKind.ALTER_COLUMN_TYPE


def test_validate_constraint():
    ops = parse_migration("ALTER TABLE foo VALIDATE CONSTRAINT foo_check;")
    assert ops[0].kind == OpKind.VALIDATE_CONSTRAINT


def test_multiple_statements():
    sql = """
    ALTER TABLE foo ADD COLUMN x text;
    CREATE INDEX foo_x_idx ON foo(x);
    """
    ops = parse_migration(sql)
    assert [o.kind for o in ops] == [OpKind.ADD_COLUMN_NULLABLE, OpKind.CREATE_INDEX]


def test_update_data():
    ops = parse_migration("UPDATE foo SET bar = 1 WHERE baz IS NULL;")
    assert ops[0].kind == OpKind.UPDATE_DATA
    assert ops[0].table == "foo"


def test_delete_data_destructive():
    ops = parse_migration("DELETE FROM foo WHERE created_at < '2020-01-01';")
    assert ops[0].kind == OpKind.DELETE_DATA
    assert ops[0].is_destructive


def test_unknown_returns_kind():
    # Some random Postgres-only thing we don't classify yet.
    ops = parse_migration("CLUSTER foo USING foo_idx;")
    # Should not crash; either UNKNOWN or some classified op
    assert len(ops) >= 1
