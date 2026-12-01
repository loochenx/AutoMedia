"""Statistics use narrow rows while retaining detailed health semantics."""

from collections import Counter
import asyncio
import threading
from datetime import datetime, timedelta, timezone

import pytest

from app.resource_catalog import ResourceCatalog
from app.pipeline_store import PipelineStore
from app.services.resource_health import health_is_current, resource_link_state
from app.resource_catalog.stats import ResourceCatalogStats
from test_resource_catalog import database


@pytest.mark.parametrize(
    "states,expected",
    [
        ([], "unchecked"),
        (["bad", "bad"], "bad"),
        (["bad", "locked"], "locked"),
        (["uncertain", "bad"], "uncertain"),
        (["unsupported"], "unsupported"),
        (["not_applicable"], "unsupported"),
        (["locked", "ok"], "ok"),
    ],
)
def test_health_priority_matches_existing_resource_contract(states, expected):
    values = dict(permanent=False, suspected=False, active_count=2, active_states=states)
    assert resource_link_state("share", **values) == expected
    assert resource_link_state("share", **{**values, "active_count": 0}) == "no_active_source"
    assert resource_link_state("share", **{**values, "suspected": True}) == "suspected_invalid"
    assert (
        resource_link_state("share", **{**values, "suspected": True, "permanent": True})
        == "permanent_invalid"
    )
    assert resource_link_state("magnet", **{**values, "permanent": True}) == "not_applicable"


def test_expiry_preserves_offsets_naive_and_invalid_values():
    now = datetime(2026, 10, 29, 12, tzinfo=timezone.utc)
    for value in [
        None,
        "",
        "2026-10-29T21:00:00+08:00",
        "2026-10-29T13:00:00",
        "20261029T130000+00:00",
    ]:
        assert health_is_current(value, now)
    for value in ["invalid", "2026-10-29T12:00:00Z", "2026-10-29T19:00:00+08:00"]:
        assert not health_is_current(value, now)


def test_streaming_summary_equals_detail_states_without_reading_details(tmp_path, monkeypatch):
    conn = database(tmp_path)
    catalog = ResourceCatalog(conn)
    ids = []
    for index in range(14):
        rid, oid = catalog.ingest(
            "telegram" if index % 2 else "pansou",
            "测试资源" + str(index),
            "https://115.com/s/stat-" + str(index),
            source_key="source-" + str(index),
        )
        ids.append((rid, oid))
    now = datetime.now(timezone.utc)
    for index, (rid, oid) in enumerate(ids):
        with conn:
            if index % 7 == 0:
                conn.execute(
                    "UPDATE resource_item SET permanent_state='verified',last_recheck_result='restored' WHERE id=?",
                    (rid,),
                )
            if index % 7 == 1:
                conn.execute(
                    "UPDATE resource_item SET suspected_state='receive_failed' WHERE id=?", (rid,)
                )
            if index % 7 == 2:
                conn.execute("UPDATE resource_origin SET enabled=0 WHERE id=?", (oid,))
            if index % 7 == 3:
                conn.execute(
                    "UPDATE resource_origin SET stale_at=? WHERE id=?",
                    ((now - timedelta(days=1)).isoformat(), oid),
                )
            if index % 7 >= 4:
                # The normal health writer keeps all required fields valid.
                url = conn.execute(
                    "SELECT share_url FROM resource_item WHERE id=?", (rid,)
                ).fetchone()[0]
                PipelineStore(conn).cache_link_health(
                    [
                        {
                            "url": url,
                            "ok": index % 2 == 0,
                            "state": "ok" if index % 2 == 0 else "bad",
                            "summary": "fixture",
                        }
                    ]
                )
    # Retain legacy protocol inference when the stored type is empty.
    rid, _ = catalog.ingest(
        "telegram", "磁力资源", "magnet:?xt=urn:btih:" + "a" * 40, source_key="magnet"
    )
    with conn:
        conn.execute("UPDATE resource_item SET transfer_type='' WHERE id=?", (rid,))
    items = [catalog._resource_public(dict(r)) for r in conn.execute("SELECT * FROM resource_item")]
    expected_states = dict(Counter(item["linkState"] for item in items))
    expected_types = dict(Counter(item["transferType"] for item in items))
    monkeypatch.setattr(
        catalog,
        "_origin_rows_for",
        lambda *_: pytest.fail("statistics materialized origin details"),
    )
    monkeypatch.setattr(
        catalog,
        "_resource_public",
        lambda *_args, **_kwargs: pytest.fail("statistics materialized resource details"),
    )
    statements = []
    before = conn.total_changes
    conn.set_trace_callback(statements.append)
    try:
        result = catalog.stats()
    finally:
        conn.set_trace_callback(None)
    assert result["states"] == expected_states and result["transferTypeCounts"] == expected_types
    assert result["resourceCount"] == len(items) and result["restoredCount"] == 2
    assert conn.total_changes == before
    assert len(statements) == 5
    assert not any("telegram_resource_occurrence" in sql or "origin.*" in sql for sql in statements)


def test_empty_catalog_keeps_empty_counts_and_null_times(tmp_path):
    catalog = ResourceCatalog(database(tmp_path))
    result = catalog.stats()
    assert result["resourceCount"] == result["fetchQueueDepth"] == 0
    assert result["states"] == result["transferTypeCounts"] == result["origins"] == {}
    assert (
        result["latestResourceAt"]
        is result["latestResourceProvider"]
        is result["latestTelegramSyncAt"]
        is None
    )


def test_http_statistics_own_a_thread_connection_and_drain_on_cancel(tmp_path, monkeypatch):
    catalog = ResourceCatalog(database(tmp_path))
    started, release, closed = threading.Event(), threading.Event(), threading.Event()
    main_thread = threading.get_ident()
    original = ResourceCatalogStats.snapshot

    def delayed(statistics):
        assert statistics.conn is not catalog.conn
        assert threading.get_ident() != main_thread
        assert statistics.conn.in_transaction
        started.set()
        release.wait(timeout=5)
        try:
            return original(statistics)
        finally:
            closed.set()

    monkeypatch.setattr(ResourceCatalogStats, "snapshot", delayed)

    async def run():
        task = asyncio.create_task(catalog.stats_async())
        while not started.is_set():
            await asyncio.sleep(0.001)
        task.cancel()
        await asyncio.sleep(0.01)
        assert not task.done() and not closed.is_set()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert closed.is_set()
        assert not catalog.conn.in_transaction

    asyncio.run(run())


def test_statistics_classify_equivalent_health_groups_once(tmp_path, monkeypatch):
    import app.resource_catalog.stats as statistics

    catalog = ResourceCatalog(database(tmp_path))
    for index in range(100):
        catalog.ingest('pansou',f'电影{index}',f'https://115.com/s/group{index}',source_key=f'group-{index}')
    original, calls = statistics.resource_link_state, []

    def classify(*args, **kwargs):
        calls.append((args, kwargs))
        return original(*args, **kwargs)

    monkeypatch.setattr(statistics,'resource_link_state',classify)
    result = catalog.stats()
    assert result['resourceCount'] == result['uncheckedCount'] == 100
    assert len(calls) == 1


def test_latest_resource_matches_legacy_aggregate_across_nulls_and_reposts(tmp_path):
    import random
    conn = database(tmp_path)
    randomizer = random.Random(229192)
    for index in range(80):
        conn.execute('''INSERT INTO resource_item(id,share_hash,share_url,title,normalized_title,first_seen_at,last_seen_at,updated_at)
            VALUES(?,?,?,'合成','合成',?,?,?)''', (f'item-{index}',f'hash-{index}',f'https://115.com/s/test{index}',*['2026-10-30']*3))
        for origin in range(randomizer.randrange(5)):
            conn.execute('''INSERT INTO resource_origin(id,resource_id,provider,source_key,title,published_at,enabled,first_seen_at,last_seen_at)
                VALUES(?,?,?,?,'合成',?,?,'2026-01-01',?)''',
                (f'origin-{index}-{origin}',f'item-{index}','telegram' if origin % 2 else 'pansou',f'key-{index}-{origin}',
                 randomizer.choice([None,'','2026-01-01','2026-09-01','2026-12-01']),origin % 2,f'2026-01-{origin+1:02d}'))
    conn.commit()
    legacy = '''WITH resource_latest AS (
        SELECT item.id,COALESCE(MAX(NULLIF(origin.published_at,'')),item.first_seen_at) AS latest_at
        FROM resource_item item LEFT JOIN resource_origin origin ON origin.resource_id=item.id GROUP BY item.id)
        SELECT latest.id,latest.latest_at,(SELECT provider FROM resource_origin origin WHERE origin.resource_id=latest.id
        ORDER BY NULLIF(origin.published_at,'') DESC,origin.enabled DESC,origin.last_seen_at DESC LIMIT 1) AS provider
        FROM resource_latest latest ORDER BY latest.latest_at DESC,latest.id LIMIT 1'''
    for mutation in (
        None,
        "UPDATE resource_origin SET published_at=NULL",
        "UPDATE resource_origin SET published_at=''",
        "DELETE FROM resource_origin",
        "DELETE FROM resource_item",
    ):
        if mutation:
            conn.execute(mutation); conn.commit()
        expected = conn.execute(legacy).fetchone()
        before = conn.total_changes
        statements = []
        conn.set_trace_callback(statements.append)
        try:
            actual = ResourceCatalogStats(conn).snapshot()
        finally:
            conn.set_trace_callback(None)
        assert actual['latestResourceAt'] == (expected['latest_at'] if expected else None)
        assert actual['latestResourceProvider'] == (expected['provider'] if expected else None)
        assert conn.total_changes == before
        if expected:
            conn.create_function('_ma_transfer_type',1,lambda _: 'share')
            conn.create_function('_ma_health_current',1,lambda _: True)
            plans = [row['detail'] for row in conn.execute('EXPLAIN QUERY PLAN ' + statements[0])]
            assert any('COVERING INDEX resource_statistics_cover' in row for row in plans)
            plans = [row['detail'] for row in conn.execute('EXPLAIN QUERY PLAN ' + statements[3])]
            assert any('resource_origin_latest' in row for row in plans)


def test_canonical_protocols_do_not_reenter_python_for_each_legacy_row(tmp_path, monkeypatch):
    import app.resource_catalog.stats as statistics
    from app.domain import transfer_type_for_url
    conn = database(tmp_path)
    urls = ['https://115.com/s/a','http://115.com/s/b','magnet:?xt=example','MAGNET:bad',
            'ed2k://|file|[字幕组]','ED2K:bad','\u3000magnet:?xt=example','other:unknown','']
    conn.executemany('''INSERT INTO resource_item
        (id,share_hash,share_url,title,normalized_title,first_seen_at,last_seen_at,updated_at,transfer_type)
        VALUES(?,?,?,'测试','测试','2026-01-01','2026-01-01','2026-01-01','')''',
        ((f'item-{i}',f'hash-{i}',url) for i,url in enumerate(urls)))
    conn.commit()
    seen = []
    def infer(value):
        seen.append(value)
        return transfer_type_for_url(value)
    monkeypatch.setattr(statistics,'transfer_type_for_url',infer)
    result = ResourceCatalogStats(conn).snapshot()
    assert result['transferTypeCounts'] == dict(Counter(transfer_type_for_url(url) for url in urls))
    assert set(seen) == set(urls[-3:])


def test_cancellation_interrupts_real_statistics_sql_with_readonly_owner(tmp_path, monkeypatch):
    import sqlite3
    catalog=ResourceCatalog(database(tmp_path))
    entered,closed=threading.Event(),threading.Event()
    original_connect=sqlite3.connect
    class Tracked(sqlite3.Connection):
        def close(self):
            super().close();closed.set()
    def connect(path):
        own=original_connect(path,factory=Tracked);own.row_factory=sqlite3.Row
        return own
    monkeypatch.setattr('app.file_work.catalog_connection',connect)
    def slow(statistics):
        assert statistics.conn.execute('PRAGMA query_only').fetchone()[0]==1
        with pytest.raises(sqlite3.OperationalError,match='readonly'):
            statistics.conn.execute("UPDATE resource_item SET title='changed'")
        entered.set()
        statistics.conn.execute('''WITH RECURSIVE many(n) AS (
            VALUES(1) UNION ALL SELECT n+1 FROM many WHERE n<100000000)
            SELECT SUM(n) FROM many''').fetchone()
        pytest.fail('long query ignored cancellation')
    monkeypatch.setattr(ResourceCatalogStats,'snapshot',slow)
    async def scenario():
        task=asyncio.create_task(catalog.stats_async())
        for _ in range(100):
            if entered.is_set():break
            await asyncio.sleep(.01)
        assert entered.is_set()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):await asyncio.wait_for(task,2)
    asyncio.run(scenario())
    assert closed.is_set() and not catalog.conn.in_transaction
