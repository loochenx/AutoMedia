import sqlite3
from datetime import datetime

from app.db import Database
from app.domain import TaskState, resource_share_hash, resource_url_hash
from app.migrations.v18_structured_resource_catalog import apply as apply_v18
from app.migrations.v20_resource_origin_dedupe import collapse_duplicate_origins
from app.pipeline_store import PipelineStore, iso
from app.resource_catalog import ResourceCatalog
from app.services.pansou import ResourceHit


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


def test_pansou_duplicate_channel_observations_reuse_one_origin(tmp_path):
    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    hits = [
        ResourceHit(
            title="将夜 (2026) S01E06", link="https://115.com/s/same-share",
            source="tg:gimy115", published_at="2026-05-21T03:23:31Z",
        ),
        ResourceHit(
            title="电视剧：将夜 (2026) - S01E06", link="https://115.com/s/same-share",
            source="tg:gimy115", published_at="2026-05-21T03:23:31Z",
            password="1234",
        ),
    ]
    assert catalog.ingest_pansou("query-duplicate", hits) == 2

    assert connection.execute("SELECT COUNT(*) FROM resource_item").fetchone()[0] == 1
    assert connection.execute("SELECT COUNT(*) FROM resource_origin").fetchone()[0] == 1
    origin = connection.execute(
        "SELECT access_code FROM resource_origin"
    ).fetchone()
    assert origin["access_code"] == "1234"


def test_duplicate_origin_migration_preserves_one_actionable_source(tmp_path):
    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    resource_id, first_origin = catalog.ingest(
        "pansou", "电视剧：将夜 (2026) - S01E06", "https://115.com/s/legacy-duplicate",
        source_key="legacy:one", source_name="tg:gimy115",
        published_at="2026-05-21T03:23:31Z",
    )
    _, second_origin = catalog.ingest(
        "pansou", "将夜 (2026) S01E06", "https://115.com/s/legacy-duplicate",
        source_key="legacy:two", source_name="legacy-temp",
        source_url="https://t.me/gimy115/42", access_code="1234",
        published_at="2026-05-21T03:23:31Z", trust_score=80,
    )
    with connection:
        # Simulate rows created by the old legacy import before source keys
        # were normalized around the real PanSou channel identity.
        connection.execute(
            "UPDATE resource_origin SET source_name = 'tg:gimy115' WHERE id = ?",
            (second_origin,),
        )
        connection.execute(
            """INSERT INTO resource_validation_event
               (id, resource_id, origin_id, kind, result_code, created_at)
               VALUES ('dedupe-event', ?, ?, 'pansou_check', 'ok', ?)""",
            (resource_id, first_origin, iso()),
        )

    assert collapse_duplicate_origins(connection) == 1
    detail = catalog.resource_detail(resource_id)

    assert len(detail["origins"]) == 1
    assert detail["origins"][0]["id"] == second_origin
    assert detail["origins"][0]["sourceURL"] == "https://t.me/gimy115/42"
    assert detail["origins"][0]["accessCodeConfigured"] is True
    assert detail["validationEvents"][0]["originId"] == second_origin


def test_structured_catalog_requires_canonical_media_and_covers_season_pack(tmp_path):
    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    catalog.ingest(
        "telegram", "正确剧名 S01E01-E12 2026 1080p",
        "https://115.com/s/structured-pack", source_key="tg:structured",
        source_name="可信频道",
    )
    catalog.ingest(
        "telegram", "同名但不同作品 S01E01-E12",
        "https://115.com/s/other-pack", source_key="tg:other",
    )
    subscription = {
        "id": "sub-structured", "tmdb_id": 9901, "kind": "tv",
        "title": "正确剧名", "original_title": "Correct Show", "season": 1,
        "aliases": "", "enabled": True,
    }
    assert catalog.classify_for_subscription(subscription) == 1

    results = catalog.structured_search(9901, "tv", 1, 8)
    assert len(results) == 1
    assert results[0]["share_hash"] == resource_share_hash("https://115.com/s/structured-pack")
    assert results[0]["coverage_kind"] == "episode"
    assert results[0]["coverage_episode_count"] == 12

    detail = catalog.resource_detail(results[0]["resource_id"])
    assert detail["classificationState"] == "matched"
    assert detail["structuredSeason"] == 1
    assert detail["mediaBindings"][0]["media"]["tmdbId"] == 9901


def test_unresolved_resource_never_enters_structured_task_selection(tmp_path):
    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    catalog.ingest(
        "pansou", "看似相近的剧 S01E01", "https://115.com/s/unresolved",
        source_key="pansou:unresolved",
    )
    subscription = {
        "id": "sub-unresolved", "tmdb_id": 9902, "kind": "tv",
        "title": "目标剧", "season": 1, "aliases": "",
    }
    catalog.ensure_media_for_subscription(subscription)
    assert catalog.structured_search(9902, "tv", 1, 1) == []


def test_v18_backfills_existing_origin_structure_without_external_calls(tmp_path):
    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    resource_id, _ = catalog.ingest(
        "telegram", "旧资源回填测试 S02E01-E03", "https://115.com/s/legacy-structure",
        source_key="tg:legacy-structure",
    )
    with connection:
        connection.execute(
            """UPDATE resource_origin SET structured_kind = NULL, structured_title = NULL,
                   structured_season = NULL, structured_episodes_json = NULL,
                   structure_confidence = 0 WHERE resource_id = ?""",
            (resource_id,),
        )
        connection.execute(
            """UPDATE resource_item SET structured_kind = NULL, structured_title = NULL,
                   structured_season = NULL, structured_episode_count = 0,
                   classification_state = 'unresolved' WHERE id = ?""",
            (resource_id,),
        )
        connection.execute(
            "DELETE FROM schema_migration WHERE version = 'v18_structured_resource_catalog'"
        )
    apply_v18(connection)
    item = connection.execute(
        """SELECT structured_kind, structured_season, structured_episode_count,
                   classification_state FROM resource_item WHERE id = ?""",
        (resource_id,),
    ).fetchone()
    assert item["structured_kind"] == "tv"
    assert item["structured_season"] == 2
    assert item["structured_episode_count"] == 3
    assert item["classification_state"] == "structured"


def test_season_pack_attaches_waiting_episode_tasks_to_one_transfer(tmp_path):
    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    store = PipelineStore(connection)
    subscription = {
        "id": "sub-pack", "tmdb_id": 9903, "kind": "tv", "title": "季包测试剧",
        "season": 1, "aliases": "", "enabled": True,
    }
    with connection:
        connection.execute(
            """INSERT INTO subscription(id, title, tmdb_id, season, kind, enabled, created_at)
               VALUES (?, ?, ?, ?, ?, 1, ?)""",
            ("sub-pack", "季包测试剧", 9903, 1, "tv", iso()),
        )
    resource_id, _ = catalog.ingest(
        "telegram", "季包测试剧 第1季 全12集", "https://115.com/s/season-pack",
        source_key="tg:season-pack",
    )
    catalog.classify_for_subscription(subscription)
    first, _ = store.create_task(subscription, 1, 1)
    sibling, _ = store.create_task(subscription, 1, 2)
    candidates = catalog.structured_search(9903, "tv", 1, 1)
    source = store.replace_candidates(first["id"], candidates)[0]
    store.transition(first["id"], TaskState.SEARCHING, "search", "测试搜索")
    store.select_candidate(first["id"], source["id"])
    now = iso()
    with connection:
        connection.execute(
            """INSERT INTO transfer_job
               (id, url, url_hash, share_hash, drive_id, target_dir, state, created_at, updated_at)
               VALUES ('pack-transfer', ?, ?, ?, 'drive', '/incoming', 'transferring', ?, ?)""",
            ("https://115.com/s/season-pack", resource_url_hash("https://115.com/s/season-pack"),
             resource_share_hash("https://115.com/s/season-pack"), now, now),
        )
        connection.execute(
            "INSERT INTO transfer_job_task(transfer_job_id, task_id) VALUES ('pack-transfer', ?)",
            (first["id"],),
        )
    attached = store.attach_transfer_for_covered_tasks(
        first["id"], source["id"], "pack-transfer", "drive"
    )
    assert attached == [sibling["id"]]
    updated = store.get_task(sibling["id"])
    assert updated["state"] == TaskState.TRANSFERRING.value
    assert updated["transfer_job_id"] == "pack-transfer"
    assert store.selected_candidate(sibling["id"])["resource_id"] == resource_id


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
    assert first["externalQuery"] is True
    assert second["externalQuery"] is False
    assert cached["externalQuery"] is False


def test_v19_resource_refresh_schedule_starts_at_next_window(tmp_path):
    connection = database(tmp_path)
    row = connection.execute(
        "SELECT cron, enabled, next_run_at FROM automation_schedule WHERE id = 'resource.refresh'"
    ).fetchone()
    assert row["cron"] == "15 */12 * * *"
    assert row["enabled"] == 1
    assert datetime.fromisoformat(row["next_run_at"]) > datetime.now().astimezone()
    assert connection.execute(
        "SELECT COUNT(*) FROM subscription_resource_refresh"
    ).fetchone()[0] == 0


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
    assert "accessCode" not in item
    assert "access_code" not in item
    assert all(value != "2468" for value in item.values())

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
