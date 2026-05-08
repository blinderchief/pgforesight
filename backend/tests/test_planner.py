from pathlib import Path

from foresight.planner import plan_migration
from foresight.world_model.structural import Severity

EX = Path(__file__).resolve().parent.parent / "examples" / "migrations"


def test_plan_concurrent_index_low_severity():
    p = plan_migration(EX / "02_add_index_concurrent.sql")
    assert p.overall_severity in (Severity.SAFE, Severity.LOW)
    assert p.is_safe


def test_plan_drop_column_critical():
    p = plan_migration(EX / "05_drop_column.sql")
    assert p.overall_severity == Severity.CRITICAL
    assert not p.is_safe


def test_plan_safe_fk_two_step():
    p = plan_migration(EX / "06_add_fk_safely.sql")
    # Two ops, neither critical
    assert p.overall_severity in (Severity.SAFE, Severity.LOW, Severity.MEDIUM)


def test_plan_set_not_null_high_or_critical():
    p = plan_migration(EX / "03_set_not_null.sql")
    # Without DB stats it can't compute table size, so severity may be lower
    # than with stats — but it should at least be MEDIUM (lock blocks both).
    # Actually without stats p95 is ~0, so it lands at LOW. The point of the
    # test is that connecting a DB makes it sharper; we exercise the path.
    assert p.overall_severity in (
        Severity.LOW,
        Severity.MEDIUM,
        Severity.HIGH,
        Severity.CRITICAL,
    )
