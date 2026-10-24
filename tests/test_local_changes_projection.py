"""Bounded inventory mutation projection uses one indexed, uncached snapshot."""

import sqlite3
from unittest.mock import Mock

import pytest

from app.migrations import v75_shadow_asset_catalog, v87_local_mutations
from app.services.local_mutations import local_changes


@pytest.fixture
def connection():
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    conn.execute('CREATE TABLE schema_migration(version TEXT PRIMARY KEY,applied_at TEXT)')
    v75_shadow_asset_catalog.apply(conn)
    v87_local_mutations.apply(conn)
    yield conn
    conn.close()


def add_intent(conn, index, *, root='one', state='conflict', updated='2026-10-21T00:00:00+00:00', error=None):
    conn.execute('''INSERT INTO local_mutation_intent
        (id,root_id,root_path,binding_version,marker_sha256,device,inode,path,operation,
         owner_session,prepared_change_seq,state,error_code,created_at,updated_at)
        VALUES(?,?,?,1,'marker',1,1,?,?,'session',?,?,?,?,?)''',
        (f'{index:06}', root, '/media', f'目录/{index}.strm', 'write' if index % 2 else 'delete',
         index, state, error, updated, updated))


def test_conflicts_are_capped_sorted_and_keep_nulls_and_root_scope(connection):
    for index in range(45):
        add_intent(connection, index, updated=f'2026-10-{20 + index % 2}T00:00:00+00:00',
                   error=None if index % 3 else 'file_changed')
    for index in range(45, 52):
        add_intent(connection, index, state='prepared')
    add_intent(connection, 99, root='other')
    actual = local_changes(connection, 'one')
    expected = [dict(row) for row in connection.execute("SELECT id,path,operation,error_code,updated_at FROM local_mutation_intent WHERE root_id='one' AND state='conflict'")]
    expected.sort(key=lambda row: (row['updated_at'], row['id']), reverse=True)
    assert actual == {'pendingCount': 7, 'recentConflicts': [
        {'id': row['id'], 'relativePath': row['path'], 'operation': row['operation'],
         'errorCode': row['error_code'], 'updatedAt': row['updated_at']} for row in expected[:20]
    ]}
    assert any(row['errorCode'] is None for row in actual['recentConflicts'])


def test_empty_projection_is_exact_and_does_not_cache(connection):
    assert local_changes(connection, 'one') == {'pendingCount': 0, 'recentConflicts': []}
    add_intent(connection, 1, state='prepared')
    assert local_changes(connection, 'one')['pendingCount'] == 1
    connection.execute("UPDATE local_mutation_intent SET state='conflict',error_code=NULL WHERE id='000001'")
    result = local_changes(connection, 'one')
    assert result['pendingCount'] == 0 and result['recentConflicts'][0]['errorCode'] is None


def test_projection_executes_one_select_without_schema_or_history_scan(connection):
    for index in range(10000):
        add_intent(connection, index, state='applied')
    for index in range(10000, 10040):
        add_intent(connection, index)
    trace = []
    connection.set_trace_callback(trace.append)
    result = local_changes(connection, 'one')
    connection.set_trace_callback(None)
    assert len(result['recentConflicts']) == 20
    assert len(trace) == 1 and 'sqlite_master' not in trace[0]
    plans = [row['detail'] for row in connection.execute('EXPLAIN QUERY PLAN ' + trace[0])]
    assert sum('SEARCH local_mutation_intent' in detail for detail in plans) == 2
    assert all('SCAN local_mutation_intent' not in detail for detail in plans)
    assert any('COVERING INDEX local_mutation_root_state' in detail for detail in plans)


def test_pre_journal_diagnostics_remain_empty_but_schema_errors_are_not_hidden():
    conn = sqlite3.connect(':memory:')
    try:
        assert local_changes(conn, 'one') == {'pendingCount': 0, 'recentConflicts': []}
    finally:
        conn.close()
    for message in ('database is locked', 'no such column: error_code', 'no such table: another_table'):
        broken = Mock()
        broken.execute.side_effect = sqlite3.OperationalError(message)
        with pytest.raises(sqlite3.OperationalError, match=message):
            local_changes(broken, 'one')
