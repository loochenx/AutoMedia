import sqlite3

from app.db import Database
from app.domain import resource_share_hash, resource_url_hash
from app.pipeline_store import PipelineStore, iso
from app.resource_catalog import ResourceCatalog


def database(tmp_path):
    connection = sqlite3.connect(tmp_path / "catalog.sqlite", check_same_thread=False)
    connection.row_factory = sqlite3.Row
    Database.run_migrations(connection)
    return connection


def test_same_share_with_different_access_codes_has_one_resource(tmp_path):
    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    first = "https://115.com/s/abc123?password=1111"
    second = "https://115.com/s/abc123?password=2222"
    resource_a, origin_a = catalog.ingest(
        "pansou", "测试剧 S01E01 1080p", first,
        source_key="pansou:a", source_name="频道 A", access_code="1111",
    )
    resource_b, origin_b = catalog.ingest(
        "telegram", "测试剧 S01E01 4K", second,
        source_key="telegram:1:2", source_name="频道 B", access_code="2222",
        trust_score=80,
    )
    assert resource_a == resource_b
    assert origin_a != origin_b
    assert resource_share_hash(first) == resource_share_hash(second)
    assert connection.execute("SELECT COUNT(*) FROM resource_item").fetchone()[0] == 1
    assert connection.execute("SELECT COUNT(*) FROM resource_origin").fetchone()[0] == 2


def test_catalog_recomputes_task_matching_and_fuses_sources(tmp_path):
    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    share = "https://115.com/s/season-pack"
    catalog.ingest(
        "pansou", "正确剧名 S01E01-E12 1080p HEVC", share,
        source_key="pansou:pack", source_name="PanSou 源",
    )
    catalog.ingest(
        "telegram", "正确剧名 第一季 全12集 1080p", share,
        source_key="tg:pack", source_name="可信频道", trust_score=90,
    )
    catalog.ingest(
        "telegram", "另一部剧 S01E03", "https://115.com/s/wrong",
        source_key="tg:wrong", source_name="可信频道",
    )
    results = catalog.search(["正确剧名"], 1, 3, "tv")
    assert len(results) == 1
    assert results[0]["source_count"] == 2
    assert results[0]["high_confidence"] is True
    assert "2 个来源交叉验证" in results[0]["match_reasons"]


def test_auto_exclusion_never_becomes_high_confidence(tmp_path):
    catalog = ResourceCatalog(database(tmp_path))
    catalog.ingest(
        "telegram", "测试电影 2026 预告 4K", "https://115.com/s/trailer",
        source_key="tg:trailer", source_name="频道",
    )
    results = catalog.search(["测试电影"], 0, 0, "movie")
    assert len(results) == 1
    assert results[0]["auto_excluded"] is True
    assert results[0]["high_confidence"] is False


def test_fetch_jobs_are_deduplicated_and_success_is_cached(tmp_path):
    catalog = ResourceCatalog(database(tmp_path))
    first = catalog.schedule_fetch(
        "pansou", "测试剧", "tv", 1, priority=50, reason="subscription"
    )
    second = catalog.schedule_fetch(
        "pansou", "测试剧", "tv", 1, priority=10, reason="task_missing"
    )
    assert first["jobId"] == second["jobId"]
    job = catalog.acquire_fetch()
    catalog.finish_fetch(job, "success", 0)
    cached = catalog.schedule_fetch(
        "pansou", "测试剧", "tv", 1, priority=10, reason="task_missing"
    )
    assert cached["cached"] is True
    assert cached["jobId"] is None


def test_only_explicit_share_failure_can_be_permanent(tmp_path):
    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    resource_id, origin_id = catalog.ingest(
        "telegram", "测试剧 S01E01", "https://115.com/s/abc",
        source_key="tg:a", access_code="bad",
    )
    catalog.mark_origin_access_error(origin_id, "访问码错误")
    item = connection.execute(
        "SELECT permanent_state FROM resource_item WHERE id = ?", (resource_id,)
    ).fetchone()
    assert item["permanent_state"] is None
    catalog.mark_share_invalid(
        resource_share_hash("https://115.com/s/abc"),
        "share_cancelled", "分享已取消",
    )
    assert connection.execute(
        "SELECT permanent_state FROM resource_item WHERE id = ?", (resource_id,)
    ).fetchone()["permanent_state"] == "share_cancelled"


def test_resource_library_lists_sources_without_leaking_access_code(tmp_path):
    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    resource_id, _ = catalog.ingest(
        "pansou", "资源库测试剧 S01", "https://115.com/s/library-test",
        source_key="pansou:library", source_name="PanSou 频道",
        access_code="2468", work_title="Resource Library Test",
    )
    catalog.ingest(
        "telegram", "资源库测试剧 第一季", "https://115.com/s/library-test",
        source_key="telegram:library", source_name="TG 频道",
        source_url="https://t.me/example/42", trust_score=90,
    )

    listing = catalog.list_resources(query="资源库测试剧")
    assert listing["total"] == 1
    item = listing["items"][0]
    assert item["id"] == resource_id
    assert item["sourceCount"] == 2
    assert item["accessCodeConfigured"] is True
    assert "2468" not in str(item)

    detail = catalog.resource_detail(resource_id)
    assert {origin["provider"] for origin in detail["origins"]} == {
        "pansou", "telegram",
    }
    assert "2468" not in str(detail)
    revealed = catalog.reveal_origin_access(
        resource_id,
        next(origin["id"] for origin in detail["origins"] if origin["accessCodeConfigured"]),
    )
    assert revealed["accessCode"] == "2468"
    assert "password=2468" in revealed["shareUrl"]


def test_restored_resource_ignores_historical_transfer_failure(tmp_path):
    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    store = PipelineStore(connection)
    url = "https://115.com/s/restored-share"
    resource_id, _ = catalog.ingest(
        "telegram", "恢复测试资源", url, source_key="telegram:restore"
    )
    digest = resource_share_hash(url)
    catalog.mark_share_invalid(digest, "share_expired", "分享已过期")
    now = iso()
    with connection:
        connection.execute(
            """INSERT INTO transfer_job
               (id, url, url_hash, share_hash, drive_id, target_dir, state,
                failure_code, created_at, updated_at)
               VALUES ('historical-invalid', ?, ?, ?, 'drive', '/tmp',
                       'failed', 'share_expired', ?, ?)""",
            (url, resource_url_hash(url), digest, now, now),
        )
    assert digest in store.known_invalid_resources([url])

    catalog.restore_share(resource_id, "115 只读验证确认可用", "job-restore")

    assert digest not in store.known_invalid_resources([url])
    item = catalog.resource_detail(resource_id)
    assert item["permanentState"] is None
    assert item["lastRecheckResult"] == "restored"
    assert item["validationEvents"][0]["resultCode"] == "restored"


def test_existing_resource_title_refreshes_fts_index(tmp_path):
    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    url = "https://115.com/s/title-refresh"
    catalog.ingest(
        "pansou", "短标题", url, source_key="pansou:title-1"
    )
    catalog.ingest(
        "telegram", "更新后的更长资源标题", url, source_key="telegram:title-2"
    )
    result = catalog.list_resources(query="更新后的更长资源标题")
    assert result["total"] == 1
    assert result["items"][0]["title"] == "更新后的更长资源标题"


def test_resource_library_uses_stable_keyset_pagination(tmp_path):
    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    for index in range(5):
        catalog.ingest(
            "pansou",
            f"分页资源 {index}",
            f"https://115.com/s/keyset-{index}",
            source_key=f"pansou:keyset:{index}",
        )
    first = catalog.list_resources(sort="title", limit=2)
    second = catalog.list_resources(
        sort="title", limit=2, cursor=first["nextCursor"]
    )
    assert first["nextCursor"]
    assert len(first["items"]) == 2
    assert len(second["items"]) == 2
    assert {
        item["id"] for item in first["items"]
    }.isdisjoint(item["id"] for item in second["items"])
    decoded = catalog._decode_keyset_cursor(first["nextCursor"], "title")
    assert decoded[0] is not None and decoded[1]
