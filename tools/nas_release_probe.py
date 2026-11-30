"""Inside a network-isolated, worker-disabled container with a private database."""
import asyncio
from contextlib import closing
import hashlib
import http.cookiejar
import json
import os
import sqlite3
import tempfile
from pathlib import Path
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid

from app.config import AppConfig
from app.application.pipeline_delivery_context import DeliveryContextError
from app.db import CloudDriveRepo, Database, SubscriptionRepo
from app.services.pipeline import PipelineEngine


def pause_sample(conn):
    """Seed only the disposable probe database; never wait for live job history."""
    original = conn.execute("SELECT id FROM pipeline_task LIMIT 1").fetchone()
    if original is not None:
        return original[0]
    from app.pipeline_store import PipelineStore
    identifier = str(uuid.uuid4())
    subscription = {
        "id": identifier, "title": "离线兼容暂停验收", "kind": "movie",
        "tmdb_id": uuid.uuid4().int % 1000000000 + 1000000000, "enabled": False,
        "category": "电影", "start_episode": 1,
    }
    SubscriptionRepo(conn).add(subscription)
    task, _ = PipelineStore(conn).create_task(subscription, 0, 0)
    return task["id"]


def assert_capture_paused(engine):
    try:
        engine._capture_delivery_context({}, 0, 0)
    except DeliveryContextError as exc:
        assert exc.code == 'delivery_maintenance_hold'
    else:
        raise AssertionError("维护暂停允许创建交付任务")


def assert_runtime_files(app_root: Path, manifest: Path) -> None:
    """The hold must understand this exact code/schema, not an older release."""
    actual = {str(p.relative_to(app_root)): hashlib.sha256(p.read_bytes()).hexdigest()
              for p in (app_root / "app").rglob("*.py")}
    actual.update({str(p.relative_to(app_root)): hashlib.sha256(p.read_bytes()).hexdigest()
                   for p in (app_root / "WebFrontend/dist").rglob("*") if p.is_file()})
    assert actual == json.loads(manifest.read_text()), "运行文件与上传清单不符"


def assert_library_api(client, baseline: sqlite3.Connection, config: AppConfig) -> dict:
    """Only accept unavailability already explained by the frozen source data.

    Workers cannot refresh an expired or rejected inventory in an offline probe.
    Do not infer the expected failure from the candidate's mutable database, or
    tolerate arbitrary 503 responses. A healthy baseline still requires success.
    The independent fresh-delivery fixture checks a usable inventory separately.
    """
    from app.services.library_inventory import InventoryUnavailable, LibraryInventory

    expected = None
    try:
        reader = LibraryInventory(baseline, lambda: config).reader()
    except InventoryUnavailable as error:
        if error.code != "inventory_not_configured":
            raise
        expected = error.code
    else:
        root = reader.catalog.root(reader.root_id, include_local_changes=False)
        if (root["inventory_state"] != "current" or root["health"] != "healthy"
                or root["binding_version"] != reader.binding_version
                or root["path"] != reader.configured_path):
            expected = "inventory_not_current"

    request = urllib.request.Request("http://127.0.0.1:1158/api/v1/library?limit=1")
    try:
        with client.open(request, timeout=5) as response:
            page = json.load(response)
    except urllib.error.HTTPError as error:
        error.add_note("release_probe_endpoint=/api/v1/library")
        if error.code != 503 or expected is None:
            raise
        try:
            actual = json.loads(error.read(4096)).get("code")
        except (ValueError, AttributeError):
            raise error from None
        if actual != expected:
            raise error
        return {"state": "unavailable", "code": expected, "baselineVerified": True}
    assert isinstance(page.get("items"), list), "媒体库响应缺少列表"
    assert type(page.get("total")) is int and page["total"] >= len(page["items"]), "媒体库数量无效"
    assert page.get("inventory", {}).get("state") == "current", "媒体库响应缺少有效库存"
    return {"state": "current", "baselineVerified": True}


def assert_new_delivery(source: sqlite3.Connection, *, signing_key_path: Path,
                        work_dir: Path | None = None) -> dict:
    """Exercise new delivery on a fresh schema and disposable local media only.

    The completed provider transfer and TMDB metadata are explicit fixtures.
    STRM publication, durable commit, NFO mutation, scan and follow-up enqueue
    execute the production implementations. The full production snapshot is
    verified separately; copying it into the bounded tmpfs is unnecessary and
    may exceed the memory limit. No provider or Agent is contacted.
    """
    from app.application.asset_inventory import register_root, scan_root
    from app.application.pipeline_asset_delivery import deliver_pipeline_asset
    from app.application.pipeline_delivery_context import capture_delivery_context, read_delivery_key
    from app.domain import TaskState
    from app.job_center.capabilities import JobExecution
    from app.job_center.presentation_jobs import PresentationJobs
    from app.job_center.store import JobStore
    from app.pipeline_store import PipelineStore
    from app.services.filesystem_catalog.query import CatalogQuery
    from app.services.local_media import LocalMediaWrites
    from app.services.scraper import MetadataScraper

    assert not source.in_transaction, "新增交付验收不得借用事务"
    source_changes = source.total_changes
    with tempfile.TemporaryDirectory(prefix="refactor-delivery-", dir=work_dir or "/tmp") as temporary:
        directory = Path(temporary)
        private = sqlite3.connect(directory / "delivery.sqlite")
        private.row_factory = sqlite3.Row
        private.execute("PRAGMA foreign_keys=ON")
        try:
            Database.run_migrations(private)
            media = directory / "media"
            media.mkdir()
            key = directory / "sign.key"
            key.write_bytes(read_delivery_key(signing_key_path))
            key.chmod(0o600)
            root = register_root(private, media, initialize_marker=True, mount_confirmed=True)
            assert scan_root(private, root["id"], signing_key=key.read_bytes())["status"] == "published"
            suffix = uuid.uuid4().hex
            drive = {"id": "release-probe-" + suffix, "name": "隔离验收本地证明",
                     "kind": "pan115", "configs": {"cookie": "offline-fixture-no-provider"}}
            CloudDriveRepo(private).add(drive)
            tmdb_id = uuid.uuid4().int % 1000000000 + 1000000000
            subscription = {"id": "release-probe-" + suffix, "tmdb_id": tmdb_id,
                            "title": "隔离新增交付验收", "kind": "movie", "enabled": True,
                            "release_date": "2026-01-01", "category": "电影"}
            SubscriptionRepo(private).add(subscription)
            config = AppConfig(localMediaRoot=str(media), targetDir="/ReleaseProbe",
                               tempDir="/ReleaseProbeIncoming", redirectBaseURL="https://release-probe.invalid")
            config.inventory = {"source": "filesystem", "rootId": root["id"],
                                "bindingVersion": root["binding_version"]}
            config.assetDelivery = {"enabled": True, "scope": "all", "rootId": root["id"], "driveId": drive["id"]}

            def capture(sub: dict, season: int, episode: int):
                context = capture_delivery_context(private, config, [drive], sub, season, episode,
                                                   signing_key_path=key)
                assert context is not None
                return context

            store = PipelineStore(private, delivery_context_factory=capture)
            task, created = store.create_task(subscription)
            assert created and json.loads(task["delivery_context_json"])["root_id"] == root["id"]
            for state in (TaskState.SEARCHING, TaskState.PENDING_TRANSFER):
                store.transition(task["id"], state, "release_probe", "隔离的已确认转存样本")
            context = capture(subscription, 0, 0)
            transfer = store.find_or_create_transfer(task["id"], "https://115.com/s/probe" + suffix,
                                                     drive["id"], context.transfer_target_dir)
            folder = f"隔离新增交付验收 (2026) {{tmdb-{tmdb_id}}}"
            cloud_path = config.targetDir + "/电影/" + folder + "/隔离新增交付验收.mkv"
            cloud_file = "offline-file-" + suffix
            store.update_transfer(transfer["id"], state="completed", receive_phase="completed",
                                  discovered_files=[{"id": cloud_file, "path": cloud_path}])
            store.set_fields(task["id"], transfer_job_id=transfer["id"], cloud_drive_id=drive["id"],
                             cloud_file_id=cloud_file, transferred_cloud_file_id=cloud_file,
                             cloud_path=cloud_path, pickcode="offline-pick-" + suffix)
            for state in (TaskState.TRANSFERRING, TaskState.PENDING_ORGANIZE,
                          TaskState.ORGANIZING, TaskState.PENDING_STRM):
                store.transition(task["id"], state, "release_probe", "隔离的已确认整理样本")
            local = deliver_pipeline_asset(private, task["id"], config_getter=lambda: config,
                                           drives_getter=lambda: [drive], signing_key_path=key)
            completed = store.get_task(task["id"])
            receipt = private.execute("SELECT * FROM asset_delivery_receipt WHERE task_id=?", (task["id"],)).fetchone()
            assert receipt is not None and completed["state"] == "completed"
            assert completed["asset_delivery_status"] == "delivered"
            assert completed["delivery_receipt_id"] == receipt["id"]
            assert local.is_relative_to(media) and local.is_file()
            digest = hashlib.sha256(local.read_bytes()).hexdigest()
            assert digest == receipt["expected_sha256"] == completed["strm_expected_sha256"]
            assert private.execute("SELECT state FROM artifact_write_intent WHERE id=?", (receipt["intent_id"],)).fetchone()[0] == "committed"

            class FixtureMetadata:
                async def media_details(self, kind: str, identifier: int) -> dict:
                    assert kind == "movie" and identifier == tmdb_id
                    return {"mediaType": kind, "id": identifier, "title": subscription["title"],
                            "releaseDate": subscription["release_date"], "overview": "离线新增交付验收"}

            writes = LocalMediaWrites(private, config, owner_id=task["id"])
            metadata = asyncio.run(MetadataScraper(FixtureMetadata(), writes=writes).scrape(
                tmdb_id, "movie", local.parent, media))
            assert metadata["nfo"] == "movie.nfo" and (local.parent / "movie.nfo").is_file()
            assert private.execute("""SELECT 1 FROM local_mutation_intent
                WHERE root_id=? AND path=? AND state='applied' AND operation='write'""",
                (root["id"], str((local.parent / "movie.nfo").relative_to(media)))).fetchone()
            scanned = scan_root(private, root["id"], signing_key=key.read_bytes())
            assert scanned["status"] == "published" and scanned["strm_count"] == 1
            assets = CatalogQuery(private).assets(root["id"])
            assert assets["root"]["health"] == "healthy" and assets["total"] == 1
            asset = assets["items"][0]
            assert asset["version_id"] == receipt["asset_version_id"]
            assert asset["observation"]["identity"]["tmdb_id"] == tmdb_id
            assert any(proof["kind"] == "subscription_delivery" and proof["record_id"] == receipt["id"]
                       for proof in asset["provenance"])
            from app.services.library_inventory import FilesystemLibrary
            library = FilesystemLibrary(private, root["id"], root["binding_version"], str(media))
            page = library.media_page(limit=1)
            assert page["total"] == 1 and page["items"][0]["tmdb_id"] == tmdb_id
            assert page["inventory"]["state"] == "current"
            assert private.execute("""SELECT 1 FROM video_size_collection_intent
                WHERE source_receipt_id=? AND asset_version_id=? AND state='pending'""",
                (receipt["id"], asset["version_id"])).fetchone()
            observation = private.execute("SELECT id,state FROM presentation_observation WHERE source_receipt_id=?",
                                          (receipt["id"],)).fetchone()
            assert observation is not None and observation["state"] == "pending"
            jobs = JobStore(private)
            presentation = PresentationJobs(JobExecution(private, jobs, lambda _: None, lambda value: value,
                                                         lambda: config))
            queued = presentation.enqueue(observation["id"], "scheduled")
            assert queued["job"]["kind"] == "presentation_observe" and queued["job"]["state"] == "queued"
            assert private.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert not private.execute("PRAGMA foreign_key_check").fetchall()
            result = {"new_delivery_verified": True, "new_delivery": {
                "database": "fresh_isolated_schema", "media": "disposable_tmp_directory",
                "provider_transfer": "explicit_local_fixture", "signed_strm": True,
                "tracked_nfo": True, "receipt_committed": True, "scan_published": True,
                "receipt_version_preserved": True, "provenance": "subscription_delivery",
                "size_intent": "pending", "presentation_job": "queued", "relay_ack_verified": False,
                "library_query_verified": True,
            }}
        finally:
            private.close()
    assert source.total_changes == source_changes, "新增交付验收修改了来源数据库"
    return result


def main():
    if os.environ.get("AUTOMEDIA_DISABLE_WORKER") != "true":
        raise RuntimeError("隔离验收必须停用 worker")
    hold = sys.argv[1] == "hold"
    client = urllib.request.build_opener(urllib.request.ProxyHandler({}),
        urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

    def request(path, body=None, *, method=None, headers=None):
        req = urllib.request.Request("http://127.0.0.1:1158" + path,
            data=json.dumps(body).encode() if body is not None else None,
            method=method, headers={"Content-Type": "application/json", **(headers or {})})
        try:
            with client.open(req, timeout=5) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            # Fixed probe routes contain no login credentials or signed URLs.
            error.add_note("release_probe_endpoint=" + path.split("?", 1)[0])
            try:
                code = json.loads(error.read(4096)).get("code")
                if isinstance(code, str) and code.replace("_", "").isalnum() and len(code) < 80:
                    error.add_note("release_probe_code=" + code)
            except (ValueError, OSError):
                pass
            raise

    status = request("/readyz")
    assert status["ready"]
    assert status["components"]["agentPlayback"]["enabled"]
    assert status["components"]["agentPlayback"]["agentReady"]
    # No real Agent or 115 access is possible in this network-none container.
    probe = urllib.request.Request("http://127.0.0.1:8098/readyz")
    with client.open(probe, timeout=5) as response:
        assert json.load(response)["ready"]
    username = (os.environ.get("AUTOMEDIA_ADMIN_USERNAME") or "automedia").strip()
    credentials = {"username": username, "password": os.environ["AUTOMEDIA_ADMIN_PASSWORD"]}
    login = request("/api/v1/auth/login", credentials)
    for path in ("/api/v1/resources?limit=1", "/api/v1/jobs/summary",
                 "/api/v1/assets/overview"):
        request(path)
    original = Path("/release/data/automedia.sqlite")
    with closing(sqlite3.connect(original.as_uri() + "?mode=ro", uri=True)) as baseline:
        baseline.row_factory = sqlite3.Row
        library = assert_library_api(client, baseline, AppConfig.load())
    assert_runtime_files(Path("/app"), Path("/release/runtime-files.json"))
    delivery = {"new_delivery_verified": False, "new_delivery_skipped": "compatible_hold"}
    conn = Database.connect()
    try:
        from app.services.episode_identity import EpisodeIdentityStore
        protocol=conn.execute('SELECT protocol FROM episode_identity_runtime WHERE singleton=1').fetchone()
        assert protocol is not None and protocol[0]==1, '剧集身份兼容协议缺失'
        # Reading compatibility must not enable creation or start new workers.
        before=conn.total_changes
        EpisodeIdentityStore(conn).execution_enabled()
        assert conn.total_changes==before
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
        if hold:
            assert os.environ.get("AUTOMEDIA_PLAYER_SUBSCRIPTIONS_HOLD", "").lower() in {"1", "true", "yes"}
            try:
                request("/api/v1/login/access-token", {})
            except urllib.error.HTTPError as exc:
                assert exc.code == 503, "恢复镜像未暂停播放器订阅"
            else:
                raise AssertionError("恢复镜像允许播放器访问")
            engine = PipelineEngine(conn, SubscriptionRepo(conn), CloudDriveRepo(conn),
                                    AppConfig.load(), None, None)
            assert engine.delivery_maintenance_hold, "恢复镜像未内置维护暂停"
            sample_id = pause_sample(conn)
            # Deliberately invalid context: hold must precede decoding/provider construction.
            task = engine.store.set_fields(sample_id, completion_policy="asset_delivery_v1",
                state="pending_search", delivery_context_json="{}", delivery_hold_reason=None)
            asyncio.run(engine.process(task))
            frozen = engine.store.get_task(task["id"])
            assert frozen["state"] == "pending_search"
            assert frozen["delivery_hold_reason"] == "delivery_maintenance_hold"
            assert_capture_paused(engine)
            try:
                engine.retry_task(task["id"])
            except ValueError:
                pass
            else:
                raise AssertionError("人工恢复绕过了维护暂停")
        else:
            csrf = {"X-CSRF-Token": login["csrfToken"]}
            request("/api/v1/player-subscriptions", {"enabled": True, "allowRemove": True}, method="PUT", headers=csrf)
            token = request("/api/v1/login/access-token", credentials)
            player = {"Authorization": "Bearer " + token["access_token"]}
            expected = {row[0] for row in conn.execute("""SELECT external.id FROM subscription sub
                JOIN player_subscription_id external ON external.subscription_id=sub.id
                WHERE sub.enabled=1 AND sub.archived_at IS NULL""")}
            assert {item["id"] for item in request("/api/v1/subscribe/user/" + urllib.parse.quote(username, safe=""), headers=player)} == expected
            assert not conn.execute("""SELECT 1 FROM subscription sub WHERE NOT EXISTS
                (SELECT 1 FROM player_subscription_id external WHERE external.subscription_id=sub.id)""").fetchone()
            tmdb_id = uuid.uuid4().int % 1000000000 + 1000000000
            assert not conn.execute("SELECT 1 FROM subscription WHERE tmdb_id=?", (tmdb_id,)).fetchone()
            native = request("/api/v1/subscriptions", {"title": "隔离副本 Rex 发布验收", "tmdbId": tmdb_id,
                "kind": "movie", "releaseDate": "2026-01-01", "resolution": "4K"}, headers=csrf)
            path = f"/api/v1/subscribe/media/tmdb:{tmdb_id}"
            item = request(path, headers=player)
            assert type(item["id"]) is int and item["name"] == native["title"] and item["year"] == "2026"
            request(path, method="DELETE", headers=player)
            assert request(path, headers=player)["id"] is None
            saved = conn.execute("SELECT enabled,archived_at,player_cancelled_at FROM subscription WHERE id=?", (native["id"],)).fetchone()
            assert not saved[0] and saved[1] and saved[2]
            assert conn.execute("SELECT state FROM job_run WHERE id=?", (native["jobId"],)).fetchone()[0] == "cancelled"
            restored = request("/api/v1/subscribe/", {"media_source": "themoviedb", "media_id": str(tmdb_id),
                "name": "Rex 名称", "type": "电影", "year": "2026"}, headers=player)
            assert restored["data"]["id"] == item["id"]
            assert tuple(conn.execute("SELECT title,resolution FROM subscription WHERE id=?", (native["id"],)).fetchone()) == (native["title"], "4K")
            from app.config import AppPaths
            delivery = assert_new_delivery(conn, signing_key_path=AppPaths.STRM_KEY)
    finally:
        conn.close()
    print(json.dumps({"ready": True, "authenticated_api": True, "integrity": "ok",
                      "worker_disabled": True, "compatible_hold": hold, "episode_identity_protocol": 1,
                      "library": library, **delivery}))


if __name__ == "__main__":
    main()
