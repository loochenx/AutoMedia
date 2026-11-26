import asyncio
import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.config import AppPaths, CredentialStore
from app.db import Database
from app.profiling import TIMINGS
from app.pipeline_store import iso, utcnow
from app.resource_catalog import ResourceCatalog
from app.services.telegram_source import (
    INCREMENTAL_SYNC_INTERVAL,
    EncryptedTelegramSession,
    TelegramSourceService,
)


def telegram_service(monkeypatch, tmp_path):
    paths = {
        "ROOT": tmp_path,
        "DB": tmp_path / "automedia.sqlite",
        "CONFIG": tmp_path / "config.json",
        "SECRETS": tmp_path / "secrets.json",
        "SESSION_KEY": tmp_path / "session.key",
        "TELEGRAM_SESSION_KEY": tmp_path / "telegram-session.key",
        "TELEGRAM_SESSION": tmp_path / "telegram-session.enc",
        "LOGS": tmp_path / "logs",
        "CACHE": tmp_path / "cache",
        "STRM": tmp_path / "strm",
        "BACKUP": tmp_path / "backups",
    }
    for key, value in paths.items():
        monkeypatch.setattr(AppPaths, key, value)
    Database.close_connection()
    Database.initialize()
    conn = Database.connect()
    CredentialStore.save(
        {
            "telegram.user.api_id": "12345678",
            "telegram.user.api_hash": "test-api-hash",
        }
    )
    service = TelegramSourceService(conn, ResourceCatalog(conn))
    service.sessions = EncryptedTelegramSession(
        paths["TELEGRAM_SESSION_KEY"], paths["TELEGRAM_SESSION"]
    )
    return conn, service


class FakeSession:
    def save(self):
        return "serialized-session"


class FakeTelegramClient:
    def __init__(self, messages=None, authorized=True, connected=True):
        self.messages = list(messages or [])
        self.authorized = authorized
        self.session = FakeSession()
        self.disconnected = False
        self.logged_out = False
        # Telethon keeps these two facts apart, and so must the fake: a
        # client can stay "authorized" long after its socket is gone.
        self.connected = connected
        self.connect_calls = 0
        self.connect_fails = False
        self.entity = SimpleNamespace(
            id=123456, title="测试频道", username="media_channel"
        )

    async def is_user_authorized(self):
        return self.authorized

    async def get_me(self):
        return SimpleNamespace(
            id=42, first_name="Media", last_name="Vault", username="automedia"
        )

    async def get_entity(self, _ref):
        return self.entity

    async def get_dialogs(self):
        return [
            SimpleNamespace(name="测试频道", entity=self.entity),
            SimpleNamespace(name="同名频道", entity=self.entity),
            SimpleNamespace(name="同名频道", entity=SimpleNamespace(
                id=654321, title="同名频道", username=None
            )),
        ]

    async def get_messages(self, _entity, ids):
        assert ids == 9
        return SimpleNamespace(message="回复内的访问码：A1B2")

    async def iter_messages(self, _entity, limit, **options):
        assert limit > 0
        messages = list(self.messages)
        min_id = int(options.get("min_id") or 0)
        max_id = int(options.get("max_id") or 0)
        if min_id:
            messages = [message for message in messages if int(message.id) > min_id]
        if max_id:
            messages = [message for message in messages if int(message.id) < max_id]
        if options.get("reverse"):
            messages = list(reversed(messages))
        for message in messages[:limit]:
            yield message

    def is_connected(self):
        return self.connected

    async def connect(self):
        self.connect_calls += 1
        if self.connect_fails:
            raise ConnectionError("proxy refused the connection")
        self.connected = True

    async def disconnect(self):
        self.disconnected = True
        self.connected = False

    async def log_out(self):
        self.logged_out = True

    async def sign_in(self, password):
        if password != "correct-password":
            raise RuntimeError("invalid password")


def test_encrypted_session_credentials_and_account_state(monkeypatch, tmp_path):
    conn, service = telegram_service(monkeypatch, tmp_path)
    assert service.configured() is True
    assert service.account_state()["status"] == "logged_out"

    service.sessions.save("secret-session")
    assert service.sessions.load() == "secret-session"
    assert service.sessions.key_path.stat().st_mode & 0o777 == 0o600
    assert service.sessions.session_path.stat().st_mode & 0o777 == 0o600
    service.sessions.session_path.write_bytes(b"not-encrypted")
    assert service.sessions.load() == ""
    service.sessions.clear()

    CredentialStore.delete("telegram.user.api_hash")
    assert service.configured() is False
    with pytest.raises(ValueError):
        service._credentials()
    conn.close()


def test_channel_preview_upsert_and_queue(monkeypatch, tmp_path):
    conn, service = telegram_service(monkeypatch, tmp_path)
    client = FakeTelegramClient()
    service.client = client

    preview = asyncio.run(
        service.preview_channels(
            "@media_channel, 测试频道\n同名频道;https://t.me/unknown"
        )
    )
    assert preview[0]["canSave"] is True
    assert preview[1]["channelId"] == "123456"
    assert preview[2]["status"] == "ambiguous"
    assert preview[3]["canSave"] is True
    assert service.upsert_channels(preview, category="影视", trust_score=120) == 3
    channels = service.channels()
    assert len(channels) == 1
    assert channels[0]["trust_score"] == 100
    assert "@media_channel" in channels[0]["display"]

    queued = service.enqueue_sync(channels[0]["id"], mode="backfill")
    assert queued["created"] is True
    assert service.enqueue_sync(channels[0]["channel_id"]) == {
        "id": queued["id"],
        "created": False,
    }
    assert service.enqueue_due_incremental() == 0
    with pytest.raises(KeyError):
        service.enqueue_sync("missing")
    conn.close()


class PoisonMessage:
    """一条会让解析炸掉的消息。

    telethon 拿不到实体时抛的就是 ``ValueError``，而访问 ``entities`` 正是
    ``_extract_links`` 的第一站。用 property 抛，比给函数打桩更接近真实。
    """

    def __init__(self, message_id, date, error):
        self.id = message_id
        self.date = date
        self.edit_date = None
        self.message = "毒消息 https://115.com/s/tg-poison"
        self.reply_to_msg_id = None
        self.buttons = []
        self._error = error

    @property
    def entities(self):
        raise self._error


def _channel_with(service, messages):
    client = FakeTelegramClient(messages)
    service.client = client
    item = service._channel_preview(client.entity, "available")
    service.upsert_channels([item], trust_score=88)
    channel = service.channels()[0]
    service.enqueue_sync(channel["id"])
    return channel


def test_one_unparsable_message_does_not_stop_the_whole_channel(monkeypatch, tmp_path):
    """一条消息解析不了，跳过它，别把整个频道钉在原地。"""

    conn, service = telegram_service(monkeypatch, tmp_path)
    now = datetime.now(timezone.utc)
    poison = PoisonMessage(11, now, ValueError("Could not find the input entity"))
    good = SimpleNamespace(
        id=12, date=now, edit_date=None,
        message="测试剧 S01 资源 https://115.com/s/tg-good",
        entities=[], buttons=[], reply_to_msg_id=None,
    )
    channel = _channel_with(service, [poison, good])

    assert asyncio.run(service.process_one_sync()) is True

    # 好消息照收，水位越过了毒消息，频道回到可用。
    assert service.stats()["resourceCount"] == 1
    row = conn.execute(
        "SELECT last_message_id, access_state, consecutive_failures, last_failure_code"
        "  FROM telegram_channel WHERE id = ?", (channel["id"],)
    ).fetchone()
    assert row["last_message_id"] == 12
    assert row["access_state"] == "available"
    assert row["consecutive_failures"] == 0
    assert row["last_failure_code"] is None

    # 跳过要留痕。
    event = conn.execute(
        "SELECT status, detail, message_count FROM telegram_sync_event"
    ).fetchone()
    assert event["status"] == "partial"
    assert "跳过 1 条" in event["detail"]
    assert "11" in event["detail"]
    assert event["message_count"] == 2

    # 作业正常收尾，不再排重试。
    assert conn.execute(
        "SELECT state FROM telegram_sync_job"
    ).fetchone()["state"] == "completed"
    conn.close()


def test_a_broken_connection_still_stops_the_batch(monkeypatch, tmp_path):
    """连不上是整条链路的问题，跳过多少条消息都换不回一个连接——照旧整轮重试。"""

    conn, service = telegram_service(monkeypatch, tmp_path)
    now = datetime.now(timezone.utc)
    poison = PoisonMessage(11, now, ConnectionError("proxy went away"))
    good = SimpleNamespace(
        id=12, date=now, edit_date=None,
        message="测试剧 S01 资源 https://115.com/s/tg-good",
        entities=[], buttons=[], reply_to_msg_id=None,
    )
    channel = _channel_with(service, [poison, good])

    assert asyncio.run(service.process_one_sync()) is True

    row = conn.execute(
        "SELECT last_message_id, access_state, last_failure_code"
        "  FROM telegram_channel WHERE id = ?", (channel["id"],)
    ).fetchone()
    assert row["last_message_id"] == 0        # 水位没动，下轮重来
    assert row["access_state"] == "retrying"
    assert row["last_failure_code"] == "telegram_connection_error"
    assert conn.execute(
        "SELECT state FROM telegram_sync_job"
    ).fetchone()["state"] == "pending"
    assert conn.execute("SELECT COUNT(*) n FROM telegram_sync_event").fetchone()["n"] == 0
    conn.close()


def test_which_errors_belong_to_one_message():
    """判据本身也钉一下：只有说不清的异常才算「这条消息的问题」。"""

    from telethon.errors import FloodWaitError

    service = TelegramSourceService
    assert service._is_message_level_error(ValueError("bad shape")) is True
    assert service._is_message_level_error(KeyError("missing")) is True
    assert service._is_message_level_error(ConnectionError("down")) is False
    assert service._is_message_level_error(TimeoutError("slow")) is False
    assert service._is_message_level_error(OSError("socket")) is False
    # 限流有外面那套专门的处理，不能在这里被当成一条坏消息吞掉。
    assert service._is_message_level_error(FloodWaitError(request=None)) is False


def test_sync_ingests_only_resource_messages_and_clears_index(monkeypatch, tmp_path):
    conn, service = telegram_service(monkeypatch, tmp_path)
    now = datetime.now(timezone.utc)
    resource_message = SimpleNamespace(
        id=10,
        date=now,
        edit_date=None,
        message="测试剧 S01 资源 https://115.com/s/tg-resource",
        entities=[],
        buttons=[],
        reply_to_msg_id=9,
    )
    normal_message = SimpleNamespace(
        id=11,
        date=now,
        edit_date=None,
        message="这是一条不含资源的普通消息",
        entities=[],
        buttons=[],
        reply_to_msg_id=None,
    )
    client = FakeTelegramClient([resource_message, normal_message])
    service.client = client
    item = service._channel_preview(client.entity, "available")
    service.upsert_channels([item], trust_score=88)
    channel = service.channels()[0]
    service.enqueue_sync(channel["id"])

    progress = []
    assert asyncio.run(
        service.process_one_sync(progress.append, lambda: False)
    ) is True
    stats = service.stats()
    assert stats["channelCount"] == 1
    assert stats["messageCount"] == 1
    assert stats["resourceCount"] == 1
    assert stats["syncQueueDepth"] == 0
    excerpt = conn.execute(
        "SELECT text_excerpt FROM telegram_message"
    ).fetchone()["text_excerpt"]
    assert "A1B2" not in excerpt

    service._mark_message_deleted(
        conn.execute("SELECT id FROM telegram_message").fetchone()["id"]
    )
    assert service.stats()["messageCount"] == 0
    service.clear_index(channel["channel_id"])
    assert service.stats()["resourceCount"] == 0
    with pytest.raises(KeyError):
        service.clear_index("missing")
    assert service.clear_index() == {"messages": 0, "origins": 0}
    assert asyncio.run(service.process_one_sync()) is False
    conn.close()


def test_recent_index_scans_all_messages_in_window_and_resumes_pages(monkeypatch, tmp_path):
    conn, service = telegram_service(monkeypatch, tmp_path)
    monkeypatch.setattr("app.services.telegram_source.RECENT_INDEX_PAGE_DELAY_SECONDS", 0)
    now = datetime.now(timezone.utc)
    messages = [
        SimpleNamespace(
            id=202 - index,
            date=now - timedelta(minutes=index),
            edit_date=None,
            message=f"近 30 天资源 {202 - index} https://115cdn.cn/s/recent-{202 - index}",
            entities=[], buttons=[], reply_to_msg_id=None,
        )
        for index in range(150)
    ]
    messages.append(SimpleNamespace(
        id=52, date=now - timedelta(days=31), edit_date=None,
        message="窗口外资源 https://115.com/s/too-old",
        entities=[], buttons=[], reply_to_msg_id=None,
    ))
    service.client = FakeTelegramClient(messages)
    service.upsert_channels([service._channel_preview(service.client.entity, "available")])
    channel = service.channels()[0]
    parent_id = "recent-parent"
    service.prepare_recent_index(parent_id, (now - timedelta(days=30)).isoformat())

    first = asyncio.run(service.process_recent_index_chunk(parent_id))
    assert first["state"] in {"running", "queued"}
    assert first["processedCount"] == 100
    assert first["bodyLinkCount"] == 100
    assert first["entityLinkCount"] == 0
    assert first["buttonLinkCount"] == 0
    second = asyncio.run(service.process_recent_index_chunk(parent_id))
    assert second["state"] == "completed"
    assert second["processedCount"] == 150
    assert second["resourceCount"] == 150
    assert second["uniqueResourceCount"] == 150
    assert second["unresolved115Count"] == 0
    assert conn.execute("SELECT COUNT(*) FROM telegram_message").fetchone()[0] == 150
    assert conn.execute(
        "SELECT COUNT(*) FROM resource_origin WHERE provider = 'telegram'"
    ).fetchone()[0] == 150
    assert conn.execute("SELECT COUNT(*) FROM resource_item").fetchone()[0] == 150
    assert conn.execute(
        "SELECT COUNT(*) FROM resource_item WHERE share_url LIKE '%too-old%'"
    ).fetchone()[0] == 0
    assert channel["id"] == second["channels"][0]["id"]
    conn.close()


def test_recovery_returns_a_channel_abandoned_mid_batch(monkeypatch, tmp_path):
    conn, service = telegram_service(monkeypatch, tmp_path)
    monkeypatch.setattr("app.services.telegram_source.RECENT_INDEX_PAGE_DELAY_SECONDS", 0)
    now = datetime.now(timezone.utc)
    messages = [
        SimpleNamespace(
            id=202 - index,
            date=now - timedelta(minutes=index),
            edit_date=None,
            message=f"近 30 天资源 {202 - index} https://115cdn.cn/s/abandoned-{202 - index}",
            entities=[], buttons=[], reply_to_msg_id=None,
        )
        for index in range(150)
    ]
    service.client = FakeTelegramClient(messages)
    service.upsert_channels([service._channel_preview(service.client.entity, "available")])
    parent_id = "recent-abandoned"
    service.prepare_recent_index(parent_id, (now - timedelta(days=30)).isoformat())
    assert asyncio.run(service.process_recent_index_chunk(parent_id))["processedCount"] == 100

    # The process dies holding the row.  The picker claims only a pending row,
    # so nothing advances this channel, while the status still reads it as
    # active and the parent job keeps rescheduling against it forever.
    with conn:
        conn.execute(
            """UPDATE telegram_recent_index_channel SET state = 'running',
               next_run_at = ? WHERE parent_job_id = ?""",
            ((now - timedelta(minutes=20)).isoformat(), parent_id),
        )
    stuck = asyncio.run(service.process_recent_index_chunk(parent_id))
    assert stuck["state"] == "running"
    assert stuck["processedCount"] == 100

    assert service.recover_recent_index_channels() == 1
    resumed = asyncio.run(service.process_recent_index_chunk(parent_id))
    assert resumed["state"] == "completed"
    # The saved cursor makes the resume exact: no message is read twice.
    assert resumed["processedCount"] == 150
    assert conn.execute("SELECT COUNT(*) FROM telegram_message").fetchone()[0] == 150
    conn.close()


def test_recent_index_keeps_existing_origin_when_an_edited_message_has_no_share(monkeypatch, tmp_path):
    conn, service = telegram_service(monkeypatch, tmp_path)
    now = datetime.now(timezone.utc)
    original = SimpleNamespace(
        id=20, date=now, edit_date=None,
        message="资源 https://115.com/s/keep-origin", entities=[], buttons=[], reply_to_msg_id=None,
    )
    client = FakeTelegramClient([original])
    service.client = client
    service.upsert_channels([service._channel_preview(client.entity, "available")])
    service.prepare_recent_index("keep-first", (now - timedelta(days=30)).isoformat())
    asyncio.run(service.process_recent_index_chunk("keep-first"))
    origin_id = conn.execute("SELECT id FROM resource_origin WHERE provider = 'telegram'").fetchone()[0]

    edited = SimpleNamespace(
        id=20, date=now, edit_date=now,
        message="资源说明已更新", entities=[], buttons=[], reply_to_msg_id=None,
    )
    service.client = FakeTelegramClient([edited])
    service.prepare_recent_index("keep-second", (now - timedelta(days=30)).isoformat())
    second = asyncio.run(service.process_recent_index_chunk("keep-second"))
    assert second["resourceCount"] == 0
    assert conn.execute(
        "SELECT enabled FROM resource_origin WHERE id = ?", (origin_id,)
    ).fetchone()[0] == 1
    conn.close()


def test_recent_index_distinguishes_pagination_from_temporary_retry(monkeypatch, tmp_path):
    conn, service = telegram_service(monkeypatch, tmp_path)
    service.client = FakeTelegramClient()
    service.upsert_channels([service._channel_preview(service.client.entity, "available")])
    service.prepare_recent_index("retry-parent", datetime.now(timezone.utc).isoformat())
    with conn:
        conn.execute(
            """UPDATE telegram_recent_index_channel SET next_run_at = ?,
               last_error_code = 'flood_wait' WHERE parent_job_id = ?""",
            (datetime.now(timezone.utc).isoformat(), "retry-parent"),
        )
    status = service.recent_index_status("retry-parent")
    assert status["state"] == "waiting_retry"
    assert status["nextRunAt"]
    conn.close()


def test_a_failed_recent_index_chunk_says_why_in_the_log(monkeypatch, tmp_path, caplog):
    """最近索引这条路上的失败从前一个字都不写日志。

    出错只往表里记一个 ``last_error_code``，频道于是安安静静停在「重试中」，
    运行日志里翻不到任何线索——``process_one_sync`` 那边的同款失败早就带堆栈了，
    两条路得一样。
    """

    conn, service = telegram_service(monkeypatch, tmp_path)
    service.client = FakeTelegramClient()
    service.upsert_channels([service._channel_preview(service.client.entity, "available")])
    service.prepare_recent_index("crash-parent", datetime.now(timezone.utc).isoformat())
    monkeypatch.setattr(
        service, "_channel_entity", AsyncMock(side_effect=RuntimeError("boom")),
    )

    with caplog.at_level(logging.ERROR, logger="telegram.source"):
        asyncio.run(service.process_recent_index_chunk("crash-parent"))

    line = next(r for r in caplog.records if "最近索引分块失败" in r.getMessage())
    assert "RuntimeError" in line.getMessage()
    assert line.exc_info is not None
    # 认不出来的异常仍按暂时失败退避重试，这一条不变。
    assert conn.execute(
        "SELECT access_state, last_error_code FROM telegram_channel"
    ).fetchone()["last_error_code"] == "sync_retrying"
    conn.close()


def test_recent_index_caches_channel_entity_and_cancels_at_batch_boundary(monkeypatch, tmp_path):
    conn, service = telegram_service(monkeypatch, tmp_path)
    monkeypatch.setattr("app.services.telegram_source.RECENT_INDEX_PAGE_DELAY_SECONDS", 0)
    now = datetime.now(timezone.utc)
    messages = [
        SimpleNamespace(
            id=500 - index, date=now - timedelta(minutes=index), edit_date=None,
            message="普通消息", entities=[], buttons=[], reply_to_msg_id=None,
        )
        for index in range(120)
    ]
    client = FakeTelegramClient(messages)
    client.get_entity = AsyncMock(return_value=client.entity)
    service.client = client
    service.upsert_channels([service._channel_preview(client.entity, "available")])
    service.prepare_recent_index("cancel-parent", (now - timedelta(days=30)).isoformat())
    first = asyncio.run(service.process_recent_index_chunk("cancel-parent"))
    assert first["state"] == "queued"
    second = asyncio.run(service.process_recent_index_chunk("cancel-parent", cancel_check=lambda: True))
    assert second["state"] == "cancelled"
    assert client.get_entity.await_count == 1
    conn.close()


def test_recent_index_aggregates_repeated_channel_source(monkeypatch, tmp_path):
    conn, service = telegram_service(monkeypatch, tmp_path)
    now = datetime.now(timezone.utc)
    messages = [
        SimpleNamespace(
            id=20 - index, date=now - timedelta(minutes=index), edit_date=None,
            message="重复资源 https://115.com/s/repeated-recent", entities=[], buttons=[],
            reply_to_msg_id=None,
        )
        for index in range(2)
    ]
    service.client = FakeTelegramClient(messages)
    service.upsert_channels([service._channel_preview(service.client.entity, "available")])
    service.prepare_recent_index("duplicate-parent", (now - timedelta(days=30)).isoformat())
    result = asyncio.run(service.process_recent_index_chunk("duplicate-parent"))
    assert result["state"] == "completed"
    assert result["resourceCount"] == 2
    assert result["uniqueResourceCount"] == 1
    assert result["duplicateCount"] == 1
    assert conn.execute("SELECT COUNT(*) FROM resource_item").fetchone()[0] == 1
    assert conn.execute(
        "SELECT COUNT(*) FROM resource_origin WHERE provider = 'telegram'"
    ).fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM telegram_resource_occurrence").fetchone()[0] == 2
    origin_id = conn.execute("SELECT id FROM resource_origin").fetchone()[0]
    message_id = conn.execute(
        "SELECT telegram_message_id FROM telegram_resource_occurrence ORDER BY message_id LIMIT 1"
    ).fetchone()[0]
    service._mark_message_deleted(message_id)
    assert conn.execute(
        "SELECT enabled FROM resource_origin WHERE id = ?", (origin_id,)
    ).fetchone()[0] == 1
    conn.close()


def test_recent_index_completion_advances_incremental_watermark(monkeypatch, tmp_path):
    conn, service = telegram_service(monkeypatch, tmp_path)
    now = datetime.now(timezone.utc)
    messages = [
        SimpleNamespace(
            id=message_id, date=now - timedelta(minutes=offset), edit_date=None,
            message="普通消息", entities=[], buttons=[], reply_to_msg_id=None,
        )
        for offset, message_id in enumerate((105, 104, 103))
    ]
    service.client = FakeTelegramClient(messages)
    service.upsert_channels([service._channel_preview(service.client.entity, "available")])
    channel_id = service.channels()[0]["id"]
    with conn:
        conn.execute(
            """UPDATE telegram_channel SET last_message_id = 50,
               access_state = 'retrying', last_error_code = 'sync_retrying'
               WHERE id = ?""",
            (channel_id,),
        )
    service.prepare_recent_index("watermark-parent", (now - timedelta(days=30)).isoformat())

    result = asyncio.run(service.process_recent_index_chunk("watermark-parent"))

    assert result["state"] == "completed"
    channel = conn.execute(
        """SELECT last_message_id, last_synced_at, last_success_at, access_state,
                  consecutive_failures, next_retry_at, last_failure_code
             FROM telegram_channel WHERE id = ?""",
        (channel_id,),
    ).fetchone()
    assert channel["last_message_id"] == 105
    assert channel["last_synced_at"]
    assert channel["last_success_at"]
    assert channel["access_state"] == "available"
    assert channel["consecutive_failures"] == 0
    assert channel["next_retry_at"] is None
    assert channel["last_failure_code"] is None
    run = conn.execute(
        """SELECT newest_message_id FROM telegram_recent_index_channel
           WHERE parent_job_id = 'watermark-parent'"""
    ).fetchone()
    assert run["newest_message_id"] == 105
    conn.close()


def test_auth_restore_two_factor_logout_and_unknown_sync_retry(monkeypatch, tmp_path):
    conn, service = telegram_service(monkeypatch, tmp_path)
    client = FakeTelegramClient()
    service.sessions.save("existing-session")
    monkeypatch.setattr(service, "_make_client", AsyncMock(return_value=client))
    assert asyncio.run(service.restore()) is True
    assert service.account_state()["displayName"] == "Media Vault"
    assert service.sessions.load() == "serialized-session"
    assert asyncio.run(service._authorized_client()) is client
    # A live client is used as-is; no reconnect churn on the happy path.
    assert client.connect_calls == 0

    assert asyncio.run(service.submit_2fa("correct-password"))["status"] == "completed"
    with pytest.raises(ValueError, match="两步验证密码错误"):
        asyncio.run(service.submit_2fa("wrong-password"))

    item = service._channel_preview(client.entity, "available")
    service.upsert_channels([item])
    channel = service.channels()[0]
    service.enqueue_sync(channel["id"])
    monkeypatch.setattr(
        service, "_sync_channel", AsyncMock(side_effect=RuntimeError("network"))
    )
    assert asyncio.run(service.process_one_sync()) is True
    child = conn.execute(
        "SELECT state, failure_code FROM telegram_sync_job"
    ).fetchone()
    assert child["state"] == "pending"
    assert child["failure_code"] == "telegram_runtimeerror"
    assert service.account_state()["channelHealth"] == "retrying"

    asyncio.run(service.logout())
    assert service.account_state()["status"] == "logged_out"
    assert client.logged_out is True
    assert service.sessions.load() == ""
    with pytest.raises(ValueError, match="未登录"):
        asyncio.run(service._authorized_client())
    asyncio.run(service.close())
    conn.close()


def test_a_dead_proxy_is_written_down_where_the_status_panel_reads_it(
    monkeypatch, tmp_path
):
    """连不上代理不是「会话坏了」，但仪表盘那一行读的就是 ``restore_error``。

    ``_make_client`` 抛出来的时候 ``restore`` 早已把这个字段清成 None 了，一路
    往上抛谁也没再写回去——面板于是显示 Telegram 一切正常。
    """

    _conn, service = telegram_service(monkeypatch, tmp_path)
    service.sessions.save("existing-session")
    monkeypatch.setattr(
        service, "_make_client",
        AsyncMock(side_effect=RuntimeError("无法连接 Telegram，请检查系统设置中的代理地址")),
    )

    with pytest.raises(RuntimeError, match="无法连接 Telegram"):
        asyncio.run(service.restore())
    assert service.restore_error == "无法连接 Telegram，请检查系统设置中的代理地址"

    # 代理回来了：下一次 restore 开头就把它清掉，不用等重启。
    monkeypatch.setattr(service, "_make_client", AsyncMock(return_value=FakeTelegramClient()))
    assert asyncio.run(service.restore()) is True
    assert service.restore_error is None
    asyncio.run(service.close())
    _conn.close()


def test_duplicate_telegram_key_is_discarded_and_requires_new_login(monkeypatch, tmp_path):
    from app.services import telegram_source

    class DuplicatedKeyError(Exception):
        pass

    monkeypatch.setattr(
        telegram_source, "telegram_errors",
        SimpleNamespace(AuthKeyDuplicatedError=DuplicatedKeyError),
    )
    conn, service = telegram_service(monkeypatch, tmp_path)
    service.sessions.save("invalid-session")
    monkeypatch.setattr(
        service, "_make_client", AsyncMock(side_effect=DuplicatedKeyError()),
    )

    assert asyncio.run(service.restore()) is False
    assert service.sessions.load() == ""
    assert service.account_state()["status"] == "logged_out"
    assert service.restore_error == "session_invalid"
    assert service._classify_sync_error(ValueError("Telegram 用户账号未登录")) == (
        "auth", "session_invalid",
    )
    conn.close()


def test_explicit_channel_error_is_terminal(monkeypatch, tmp_path):
    conn, service = telegram_service(monkeypatch, tmp_path)
    service.client = FakeTelegramClient()
    service.upsert_channels([service._channel_preview(service.client.entity, "available")])
    channel = service.channels()[0]
    service.enqueue_sync(channel["id"])
    monkeypatch.setattr(
        service, "_sync_channel", AsyncMock(side_effect=RuntimeError("private"))
    )
    monkeypatch.setattr(
        service, "_classify_sync_error",
        lambda _exc: ("channel", "channel_inaccessible"),
    )

    assert asyncio.run(service.process_one_sync()) is True
    child = conn.execute(
        "SELECT state, failure_code FROM telegram_sync_job"
    ).fetchone()
    state = conn.execute(
        "SELECT access_state, last_failure_code FROM telegram_channel"
    ).fetchone()
    assert (child["state"], child["failure_code"]) == (
        "failed", "channel_inaccessible",
    )
    assert (state["access_state"], state["last_failure_code"]) == (
        "error", "channel_inaccessible",
    )
    conn.close()


def test_authorized_login_recovers_only_non_terminal_channels(monkeypatch, tmp_path):
    conn, service = telegram_service(monkeypatch, tmp_path)
    client = FakeTelegramClient()
    service.upsert_channels([service._channel_preview(client.entity, "available")])
    channel_id = service.channels()[0]["id"]
    with conn:
        conn.execute(
            """UPDATE telegram_channel SET access_state = 'error',
               last_error_code = 'sync_failed', last_failure_code = 'sync_failed'
               WHERE id = ?""",
            (channel_id,),
        )

    asyncio.run(service._persist_authorized(client, recover_channels=True))
    recovered = conn.execute(
        """SELECT access_state, next_retry_at, consecutive_failures,
                  last_failure_code FROM telegram_channel WHERE id = ?""",
        (channel_id,),
    ).fetchone()
    assert recovered["access_state"] == "retrying"
    assert recovered["next_retry_at"]
    assert recovered["consecutive_failures"] == 0
    assert recovered["last_failure_code"] is None

    with conn:
        conn.execute(
            """UPDATE telegram_channel SET access_state = 'error',
               last_error_code = 'channel_inaccessible',
               last_failure_code = 'channel_inaccessible' WHERE id = ?""",
            (channel_id,),
        )
    asyncio.run(service._persist_authorized(client, recover_channels=True))
    assert conn.execute(
        "SELECT access_state FROM telegram_channel WHERE id = ?", (channel_id,)
    ).fetchone()[0] == "error"
    conn.close()


def test_temporary_sync_failure_retries_without_disabling_channel(monkeypatch, tmp_path):
    conn, service = telegram_service(monkeypatch, tmp_path)
    service.client = FakeTelegramClient()
    service.upsert_channels([service._channel_preview(service.client.entity, "available")])
    channel = service.channels()[0]
    queued = service.enqueue_sync(channel["id"])
    monkeypatch.setattr(
        service, "_sync_channel",
        AsyncMock(side_effect=RuntimeError("无法连接 Telegram，请检查系统设置中的代理地址")),
    )

    assert asyncio.run(service.process_one_sync()) is True
    child = conn.execute(
        "SELECT state, next_run_at, attempt_count FROM telegram_sync_job WHERE id = ?",
        (queued["id"],),
    ).fetchone()
    assert child["state"] == "pending"
    assert child["next_run_at"]
    assert child["attempt_count"] == 1
    channel_row = conn.execute(
        "SELECT access_state, last_error_code FROM telegram_channel WHERE id = ?",
        (channel["id"],),
    ).fetchone()
    assert channel_row["access_state"] == "retrying"
    assert channel_row["last_error_code"] == "sync_retrying"
    state = service.account_state()
    assert state["channelHealth"] == "retrying"
    assert state["channelRetryingCount"] == 1
    conn.close()


def test_qr_start_records_connecting_failure_and_pending_state(
    monkeypatch, tmp_path
):
    conn, service = telegram_service(monkeypatch, tmp_path)
    monkeypatch.setattr(
        service,
        "_make_client",
        AsyncMock(side_effect=RuntimeError(
            "无法连接 Telegram，请检查系统设置中的代理地址"
        )),
    )
    with pytest.raises(RuntimeError, match="无法连接 Telegram"):
        asyncio.run(service.start_qr())
    failed = service.account_state()
    assert failed["status"] == "failed"
    assert failed["lastErrorCode"] == "connection_failed"

    class PendingQr:
        url = "tg://login?token=test"
        expires = datetime.now(timezone.utc)

        async def wait(self, timeout):
            await asyncio.sleep(timeout)

    client = FakeTelegramClient(authorized=False)
    client.qr_login = AsyncMock(return_value=PendingQr())
    monkeypatch.setattr(
        service, "_make_client", AsyncMock(return_value=client)
    )
    started = asyncio.run(service.start_qr())
    assert started["status"] == "pending"
    assert service.account_state()["status"] == "pending"
    conn.close()


def test_disconnected_client_is_reconnected_instead_of_handed_out(
    monkeypatch, tmp_path
):
    """A client Telethon gave up on must be revived, not passed along.

    Reproduces the 2026-09-02 outage: the proxy blinked, Telethon exhausted
    its single reconnect attempt and disconnected, and every sync afterwards
    failed in 200ms without a single connection attempt — because the cached
    ``is_user_authorized`` still said True.
    """
    conn, service = telegram_service(monkeypatch, tmp_path)
    client = FakeTelegramClient(connected=False)
    service.client = client
    # Rebuilding the session would hide the bug behind a brand new client,
    # so a reconnect that works must never reach _make_client.
    rebuild = AsyncMock(side_effect=AssertionError("must not rebuild the client"))
    monkeypatch.setattr(service, "_make_client", rebuild)

    assert asyncio.run(service._authorized_client()) is client
    assert client.connect_calls == 1
    assert client.is_connected() is True
    rebuild.assert_not_called()
    conn.close()


def test_client_that_cannot_reconnect_is_rebuilt_from_the_session(
    monkeypatch, tmp_path
):
    conn, service = telegram_service(monkeypatch, tmp_path)
    dead = FakeTelegramClient(connected=False)
    dead.connect_fails = True
    service.client = dead
    service.sessions.save("existing-session")
    fresh = FakeTelegramClient()
    monkeypatch.setattr(service, "_make_client", AsyncMock(return_value=fresh))

    assert asyncio.run(service._authorized_client()) is fresh
    # One attempt on the dead client, then restore() takes over — restore
    # must not spend another 15s timeout retrying the same dead socket.
    assert dead.connect_calls == 1
    conn.close()


def test_a_successful_login_reads_as_logged_in(monkeypatch, tmp_path):
    """The predicate must accept whatever a real login actually writes.

    Nothing in the codebase ever writes "authorized" — _persist_authorized
    writes "completed". A check spelled ``status != "authorized"`` was
    therefore true forever, and the notification bell warned
    「Telegram 未登录，频道索引已停」 at every poll of a healthy account.
    """
    conn, service = telegram_service(monkeypatch, tmp_path)
    asyncio.run(service._persist_authorized(FakeTelegramClient()))

    status = service.account_state()["status"]
    assert status == "completed"
    assert service.is_logged_in(status) is True
    # The legacy value still reads as logged in; everything else does not.
    assert service.is_logged_in("authorized") is True
    for other in ("logged_out", "connecting", "pending", "needs_2fa",
                  "expired", "failed", None):
        assert service.is_logged_in(other) is False
    conn.close()


def test_message_loop_hands_the_event_loop_back_while_it_grinds(monkeypatch, tmp_path):
    """一批消息在这个循环里是一整段同步代码，中途必须放开事件循环。

    解析靠正则、落库靠同步 SQLite，取访问码那次 await 常规路径立刻返回——
    telethon 一次送来 100 条，整批就没有一个真正的挂起点。生产采样里
    telegram_sync 每跑一次就把 loop.lag 抬高 1.5 秒，HTTP 接口、流水线 worker
    和 115 协调器的节流计时器在那半秒里一起停着。
    """
    conn, service = telegram_service(monkeypatch, tmp_path)
    base = datetime.now(timezone.utc) - timedelta(days=1)
    client = FakeTelegramClient(messages=[
        SimpleNamespace(id=index, date=base + timedelta(minutes=index),
                        message=f"第 {index} 条，没有链接")
        for index in range(1, 31)
    ])
    monkeypatch.setattr(service, "_authorized_client", AsyncMock(return_value=client))
    monkeypatch.setattr(service, "_channel_entity", AsyncMock(return_value=client.entity))
    service.upsert_channels([service._channel_preview(client.entity, "available")])
    channel = service.channels()[0]

    slept = []
    real_sleep = asyncio.sleep

    async def record(seconds):
        slept.append(seconds)
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", record)
    asyncio.run(service._sync_channel({
        "id": "job-1", "channel_id": channel["id"], "telegram_id": "123456",
        "title": "测试频道", "mode": "backfill", "limit_count": 100,
        "since_at": None, "last_message_id": 0,
    }))
    monkeypatch.undo()

    # 30 条 / 每 10 条让一次 = 3 次，睡的是 0：让出而不是降速。
    assert slept == [0, 0, 0]
    # 那句 sleep(2) 是给 Telegram 的限速退避，100 条才走一次，这里一次都不该有。
    assert 2 not in slept
    conn.close()


def test_a_sync_round_is_measured_piece_by_piece(monkeypatch, tmp_path):
    """一轮同步得分段计时，不然「卡了半秒」只知道发生过，不知道发生在哪。

    ``loop.lag`` 量的是事件循环被同步代码占住了多久，但它只报时长不报位置。
    上一次上线后每次 telegram_sync 仍旧带起 1.6–1.8 秒 lag、p95 落在 500ms
    上下——按每 10 条让一次算，逐条处理已经不可能攒出这么大一块，剩下的
    嫌疑在「等 telethon 送下一批」和「收尾入库」。三段各记各的，才能拿
    各自的 max 去对 loop.lag 的 max。
    """
    conn, service = telegram_service(monkeypatch, tmp_path)
    base = datetime.now(timezone.utc) - timedelta(days=1)
    deleted = type("MessageEmpty", (), {})()
    deleted.id = 6
    deleted.date = base + timedelta(minutes=6)
    messages = [
        SimpleNamespace(id=index, date=base + timedelta(minutes=index),
                        message=f"第 {index} 条，没有链接")
        for index in range(1, 13)
    ]
    messages[5] = deleted
    client = FakeTelegramClient(messages=messages)
    monkeypatch.setattr(service, "_authorized_client", AsyncMock(return_value=client))
    monkeypatch.setattr(service, "_channel_entity", AsyncMock(return_value=client.entity))
    service.upsert_channels([service._channel_preview(client.entity, "available")])
    channel = service.channels()[0]

    monkeypatch.setattr(TIMINGS, "enabled", True)
    before = TIMINGS.counters()
    asyncio.run(service._sync_channel({
        "id": "job-1", "channel_id": channel["id"], "telegram_id": "123456",
        "title": "测试频道", "mode": "backfill", "limit_count": 100,
        "since_at": None, "last_message_id": 0,
    }))
    after = TIMINGS.counters()
    counted = {
        name: after[name][0] - before.get(name, (0, 0.0))[0]
        for name in ("telegram.client", "telegram.resolve", "telegram.fetch",
                     "telegram.fetch.cpu", "telegram.index", "telegram.commit")
    }

    # 取客户端和解频道各一次，收尾入库一次。
    assert counted["telegram.client"] == 1
    assert counted["telegram.resolve"] == 1
    assert counted["telegram.commit"] == 1
    # 12 条消息 = 12 次「等下一条」+ 12 次「处理这一条」。那条已删除的消息
    # 走的是 continue，照样要记——它也写了一次库。
    assert counted["telegram.fetch"] == 12
    assert counted["telegram.index"] == 12
    # 「等」那一段还要带一份 CPU 时间，不然分不出它是在等网络还是在解密。
    assert counted["telegram.fetch.cpu"] == 12

    # 拆出 _commit_sync_result 之后收尾照旧：水位推到最新一条，事件写了一行。
    event = conn.execute(
        "SELECT message_count, status FROM telegram_sync_event"
    ).fetchone()
    assert (event["message_count"], event["status"]) == (11, "success")
    assert conn.execute(
        "SELECT last_message_id FROM telegram_channel WHERE id = ?", (channel["id"],)
    ).fetchone()["last_message_id"] == 12
    conn.close()


def test_a_channel_synced_within_the_interval_is_not_due_again(monkeypatch, tmp_path):
    """一小时才轮一次，中途不该再排。

    10 分钟一轮太密：近 7 天 2629 次增量同步里只有 100 次（3%）真收到了新资源，
    其余每一次都照付一遍解频道实体、抢 Telegram 锁和收尾入库的开销。
    """
    conn, service = telegram_service(monkeypatch, tmp_path)
    client = FakeTelegramClient()
    service.upsert_channels([service._channel_preview(client.entity, "available")])
    channel = service.channels()[0]

    def synced_ago(**delta):
        with conn:
            conn.execute(
                "UPDATE telegram_channel SET last_synced_at = ? WHERE id = ?",
                (iso(utcnow() - timedelta(**delta)), channel["id"]),
            )
        for row in conn.execute(
            "SELECT id FROM telegram_sync_job WHERE state IN ('pending','running')"
        ).fetchall():
            with conn:
                conn.execute(
                    "UPDATE telegram_sync_job SET state = 'completed' WHERE id = ?",
                    (row["id"],),
                )

    synced_ago(minutes=20)
    assert service.enqueue_due_incremental() == 0
    synced_ago(minutes=50)
    assert service.enqueue_due_incremental() == 0
    synced_ago(hours=2)
    assert service.enqueue_due_incremental() == 1

    # 间隔一拉长，一轮能读的条数就得跟着够，不然积压只增不减。最忙的频道日产约
    # 9546 条消息、峰值小时 3006 条——一小时一轮意味着单轮要独自吞下一整个小时
    # 的产量，所以上限按峰值算，不是按日均算。
    limit = conn.execute(
        """SELECT limit_count FROM telegram_sync_job
           WHERE state = 'pending' ORDER BY created_at DESC LIMIT 1"""
    ).fetchone()["limit_count"]
    rounds_per_day = timedelta(days=1) / INCREMENTAL_SYNC_INTERVAL
    assert limit > 3006
    assert limit * rounds_per_day > 9546
    conn.close()


@pytest.mark.parametrize('resolution', ['username', 'dialogs', 'recycled', 'unavailable'])
def test_cold_string_session_resolves_only_the_saved_channel_id(monkeypatch, tmp_path, resolution):
    from app.services.telegram_source import TelegramChannelEntityUnavailable
    conn, service = telegram_service(monkeypatch, tmp_path)
    client = FakeTelegramClient()
    service.upsert_channels([service._channel_preview(client.entity, 'available')])
    expected = client.entity
    client.get_entity = AsyncMock(side_effect=[
        ValueError('Could not find input entity PeerChannel'),
        expected if resolution == 'username' else (
            SimpleNamespace(id=999, username='media_channel') if resolution == 'recycled' else ValueError('missing')
        ),
    ])
    client.get_dialogs = AsyncMock(return_value=[] if resolution == 'unavailable' else [SimpleNamespace(entity=expected)])

    async def scenario():
        if resolution == 'unavailable':
            with pytest.raises(TelegramChannelEntityUnavailable):
                await service._channel_entity(client, '123456')
            assert not service._channel_entities
        else:
            assert await service._channel_entity(client, '123456') is expected
            assert await service._channel_entity(client, '123456') is expected
            assert client.get_entity.await_count == 2  # the second chunk uses the cache
        if resolution != 'username':
            client.get_dialogs.assert_awaited_once_with(limit=1000)
        else:
            client.get_dialogs.assert_not_awaited()
    asyncio.run(scenario())
    conn.close()


def test_channel_cache_is_not_reused_after_client_replacement(monkeypatch, tmp_path):
    conn, service = telegram_service(monkeypatch, tmp_path)
    first, second = FakeTelegramClient(), FakeTelegramClient()
    first.get_entity = AsyncMock(return_value=first.entity)
    second.get_entity = AsyncMock(return_value=second.entity)

    async def scenario():
        assert await service._channel_entity(first, '123456') is first.entity
        assert await service._channel_entity(second, '123456') is second.entity
        second.get_entity.assert_awaited_once()
    asyncio.run(scenario())
    conn.close()


def test_channel_resolution_preserves_transport_failures_and_other_index_channels(monkeypatch, tmp_path):
    from app.services.telegram_source import TelegramChannelEntityUnavailable, TelegramConnectionUnavailable
    conn, service = telegram_service(monkeypatch, tmp_path)
    client = FakeTelegramClient()
    client.get_entity = AsyncMock(side_effect=[ValueError('missing'), TelegramConnectionUnavailable('proxy down')])
    service.upsert_channels([service._channel_preview(client.entity, 'available')])
    with pytest.raises(TelegramConnectionUnavailable):
        asyncio.run(service._channel_entity(client, '123456'))
    assert service._classify_sync_error(TelegramConnectionUnavailable('proxy down')) == ('temporary', 'telegram_connection_error')
    other = SimpleNamespace(id=654321, title='另一个频道', username='other_channel')
    service.upsert_channels([service._channel_preview(other, 'available')])
    service.client = FakeTelegramClient()
    service.prepare_recent_index('partial-parent', datetime.now(timezone.utc).isoformat())
    monkeypatch.setattr(service, '_channel_entity', AsyncMock(side_effect=[TelegramChannelEntityUnavailable('missing'), client.entity]))
    asyncio.run(service.process_recent_index_chunk('partial-parent'))
    asyncio.run(service.process_recent_index_chunk('partial-parent'))
    states = conn.execute('SELECT state,last_error_code FROM telegram_recent_index_channel WHERE parent_job_id=?', ('partial-parent',)).fetchall()
    assert sorted(row['state'] for row in states) == ['completed', 'failed']
    assert any(row['last_error_code'] == 'channel_entity_unavailable' for row in states)
    conn.close()


@pytest.mark.parametrize('action', ['close', 'logout', 'start_qr'])
def test_qr_waiter_is_drained_before_replacing_client(monkeypatch, tmp_path, action):
    conn, service = telegram_service(monkeypatch, tmp_path)
    drained = []

    async def waiter():
        try:
            await asyncio.Future()
        finally:
            await asyncio.sleep(0)
            drained.append(True)

    async def scenario():
        service.client = FakeTelegramClient()
        service._qr_waiter = asyncio.create_task(waiter())
        await asyncio.sleep(0)
        if action == 'start_qr':
            monkeypatch.setattr(service, '_make_client', AsyncMock(return_value=FakeTelegramClient()))
        await getattr(service, action)()
        assert drained == [True]
        assert service._qr_waiter is None
        await service.close()
    asyncio.run(scenario())
    conn.close()
