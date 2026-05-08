from foresight.parser import OpKind
from foresight.world_model import LockMode, blocks, conflicts_with, profile_for


def test_access_share_only_conflicts_with_access_exclusive():
    for mode in LockMode:
        if mode == LockMode.ACCESS_EXCLUSIVE:
            assert conflicts_with(LockMode.ACCESS_SHARE, mode)
        else:
            assert not conflicts_with(LockMode.ACCESS_SHARE, mode)


def test_access_exclusive_conflicts_with_everything():
    for mode in LockMode:
        assert conflicts_with(LockMode.ACCESS_EXCLUSIVE, mode)
        assert conflicts_with(mode, LockMode.ACCESS_EXCLUSIVE)


def test_share_update_exclusive_self_conflict():
    # SUE conflicts with itself — that's why two CREATE INDEX CONCURRENTLY
    # cannot run at the same time on the same table.
    assert conflicts_with(
        LockMode.SHARE_UPDATE_EXCLUSIVE, LockMode.SHARE_UPDATE_EXCLUSIVE
    )


def test_row_exclusive_does_not_conflict_with_row_exclusive():
    # Two writers can coexist; they conflict at the row, not the table.
    assert not conflicts_with(LockMode.ROW_EXCLUSIVE, LockMode.ROW_EXCLUSIVE)


def test_blocks_share_blocks_writes_only():
    # CREATE INDEX (non-concurrent) takes SHARE: blocks writes, not reads.
    blocks_reads, blocks_writes = blocks(LockMode.SHARE)
    assert blocks_writes
    assert not blocks_reads


def test_blocks_access_exclusive_blocks_both():
    blocks_reads, blocks_writes = blocks(LockMode.ACCESS_EXCLUSIVE)
    assert blocks_reads and blocks_writes


def test_blocks_share_update_exclusive_blocks_neither_normal_traffic():
    # SUE doesn't conflict with ACCESS SHARE (reads) or ROW EXCLUSIVE (writes).
    # It only conflicts with other DDL ops.
    blocks_reads, blocks_writes = blocks(LockMode.SHARE_UPDATE_EXCLUSIVE)
    assert not blocks_reads
    assert not blocks_writes


def test_profile_create_index_concurrent_safe_for_traffic():
    p = profile_for(OpKind.CREATE_INDEX_CONCURRENTLY)
    assert p.lock == LockMode.SHARE_UPDATE_EXCLUSIVE
    blocks_reads, blocks_writes = blocks(p.lock)
    assert not blocks_reads and not blocks_writes


def test_profile_set_not_null_dangerous():
    p = profile_for(OpKind.SET_NOT_NULL)
    assert p.lock == LockMode.ACCESS_EXCLUSIVE
    assert p.holds_for_scan is True


def test_profile_drop_table_irreversible():
    p = profile_for(OpKind.DROP_TABLE)
    assert p.reversible is False


def test_profile_unknown_worst_case():
    p = profile_for(OpKind.UNKNOWN)
    assert p.lock == LockMode.ACCESS_EXCLUSIVE
    assert p.reversible is False
