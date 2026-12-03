"""Local, signed filesystem fixture for business-stage integration tests."""
import asyncio
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock

from app.application.asset_inventory import register_root, scan_root
from app.config import AppConfig, AppPaths
from app.db import CloudDriveRepo, Database, SubscriptionRepo
from app.domain import resource_url_hash
from app.pipeline_store import iso, utcnow
from app.services.notify import NotifyRouter
from app.services.pipeline import PipelineEngine


def configure_delivery(engine, directory: Path) -> None:
    media = Path(engine.config.localMediaRoot)
    media.mkdir(parents=True, exist_ok=True)
    key = directory / 'strm-sign.key'
    key.write_bytes(b'current-pipeline-test-signing-key-32')
    AppPaths.STRM_KEY = key
    root = register_root(engine.conn, media, initialize_marker=True, mount_confirmed=True)
    scan_root(engine.conn, root['id'], signing_key=key.read_bytes())
    engine.drive_repo.add({'id': 'drive', 'name': '115 fixture', 'kind': 'pan115', 'configs': {'cookie': 'test-cookie'}})
    engine.config.inventory = {'source': 'filesystem', 'rootId': root['id'], 'bindingVersion': root['binding_version']}
    engine.config.assetDelivery = {'enabled': True, 'scope': 'all', 'rootId': root['id'], 'driveId': 'drive'}
    capture = engine.store.delivery_context_factory

    def scheduled_fixture(subscription, season, episode):
        # Business-stage fixtures represent already-due episodes. Tests of
        # missing/future schedules supply their own row and are never replaced.
        if subscription.get('kind') == 'tv':
            with engine.conn:
                engine.conn.execute("""INSERT OR IGNORE INTO tmdb_episode_cache
                    (tmdb_id,season,episode,air_date,aired,fetched_at)
                    VALUES (?,?,?,'2000-01-01',1,'2000-01-01T00:00:00+00:00')""",
                    (subscription['tmdb_id'], season, episode))
        return capture(subscription, season, episode)

    engine.store.delivery_context_factory = scheduled_fixture


def engine_for(tmp_path, *, configured=True):
    AppPaths.ROOT = tmp_path
    AppPaths.DB = tmp_path / "automedia.sqlite"
    AppPaths.CONFIG = tmp_path / "config.json"
    AppPaths.SECRETS = tmp_path / "secrets.json"
    AppPaths.SESSION_KEY = tmp_path / ".session-key"
    AppPaths.TELEGRAM_SESSION = tmp_path / "telegram.session.enc"
    AppPaths.LOGS = tmp_path / "logs"
    Database.close_connection()
    Database.initialize()
    conn = Database.connect()
    config = AppConfig(
        tempDir="/incoming",
        targetDir="/Media",
        localMediaRoot=str(tmp_path / "media"),
        redirectBaseURL="https://media.example.com",
        pansouAPIAddress="http://pansou.invalid",
    )
    engine = PipelineEngine(
        conn,
        SubscriptionRepo(conn),
        CloudDriveRepo(conn),
        config,
        None,
        Mock(spec=NotifyRouter, send=AsyncMock()),
    )
    if configured:
        configure_delivery(engine, tmp_path)
    return conn, engine


def movie_subscription(identifier="movie-sub"):
    return {
        "id": identifier,
        "title": "测试电影",
        "original_title": "Test Movie",
        "tmdb_id": 901,
        "season": None,
        "kind": "movie",
        "enabled": True,
        "start_episode": 1,
        "category": "电影",
        "aliases": "",
    }


def guessed_season_setup(tmp_path):
    """一部有「翻不动的发布组季号」的剧，外加一条季号靠兜底猜出来的候选。"""

    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("gate")
    subscription.update({
        "kind": "tv", "tmdb_id": 107371, "title": "一念永恒",
        "original_title": None, "season": 1, "category": "剧集",
    })
    engine.subscription_repo.add(subscription)
    # 「更新至59集」——标题里一个季号都没写，第 1 季是解析凭空造的。生产上这
    # 一份包里装的是第 3 季，8.5 GB 转回来一集也对不上。
    engine.resources.ingest(
        "pansou", "一念永恒 更新至59集",
        "https://115cdn.com/s/gate-guessed?password=1234",
        source_key="pipeline:gate", access_code="1234",
    )
    engine.resources.classify_for_subscription(
        dict(engine.subscription_repo.fetch_all(True)[0])
    )
    return conn, engine, subscription


def guessed_candidate(conn):
    """一条季号靠系统填出来的候选，share_hash 取库里那份真的。"""

    row = conn.execute("SELECT share_hash FROM resource_item").fetchone()
    url = "https://115cdn.com/s/gate-guessed?password=1234"
    return {
        "url": url, "transfer_url": url,
        "share_hash": str(row["share_hash"]), "season_guessed": 1,
    }


def share_health(url: str, state: str) -> dict:
    return {
        resource_url_hash(url): {
            "state": state,
            "summary": "链接失效" if state == "bad" else "链接可用",
            "expires_at": iso(utcnow() + timedelta(hours=1)),
        }
    }


def ready_for_submit(monkeypatch, engine, slug):
    """检索到候选、链接检测判「可用」，就等着调 ``offload`` 了。"""

    subscription = movie_subscription(slug)
    engine.subscription_repo.add(subscription)
    engine.resources.ingest(
        "pansou", "测试电影 Test Movie 2026 1080p",
        f"https://115.com/s/{slug}?password=1234",
        source_key=f"pipeline:{slug}", source_name="PanSou", access_code="1234",
    )
    task, _ = engine.store.create_task(subscription, 0, 0)
    asyncio.run(engine._search(task))
    candidate = engine.store.selected_candidate(task["id"])
    monkeypatch.setattr(engine, "_pansou_check", AsyncMock(
        return_value=share_health(candidate["transfer_url"], "ok"),
    ))
    return task, candidate


def configured_store(conn):
    """Store-level fixtures create ordinary demands with real frozen delivery terms."""
    from app.application.pipeline_delivery_context import capture_delivery_context
    from app.pipeline_store import PipelineStore
    directory = Path(conn.execute('PRAGMA database_list').fetchone()[2]).parent
    media = directory / 'store-media'
    media.mkdir(exist_ok=True)
    key = directory / 'store-signing.key'
    if not key.exists():
        key.write_bytes(b'store-fixture-signing-key-32-bytes')
    root = conn.execute('SELECT * FROM asset_root WHERE path=?', (str(media),)).fetchone()
    if root is None:
        root = register_root(conn, media, initialize_marker=True, mount_confirmed=True)
        scan_root(conn, root['id'], signing_key=key.read_bytes())
    drives = CloudDriveRepo(conn)
    configured = next((d for d in drives.fetch_all() if d['kind'] == 'pan115'), None)
    if configured is None:
        drives.add({'id':'store-fixture','name':'115 fixture','kind':'pan115','configs':{'cookie':'fixture'}})
        configured = drives.fetch_all()[0]
    config = AppConfig(tempDir='/incoming',targetDir='/Media',localMediaRoot=str(media),
        redirectBaseURL='https://media.example.com',assetDelivery={'enabled':True,'scope':'all',
        'driveId':configured['id'],'rootId':root['id']})
    def capture(subscription, season, episode):
        return capture_delivery_context(conn,config,drives.fetch_all(),subscription,season,episode,signing_key_path=key)
    return PipelineStore(conn,delivery_context_factory=capture)


def search_episode_pack(engine, subscription, tasks, url, title):
    """Ingest a finite original statement and use the same candidate proof as the worker."""
    resource, _ = engine.resources.ingest("telegram", title, url, source_key=url)
    engine.resources.bind_work_identity(resource, subscription)
    for task in tasks:
        asyncio.run(engine._search(task))
        assert engine.store.get_task(task["id"])["state"] == "pending_transfer"
