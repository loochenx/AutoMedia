import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.config import AppPaths, CredentialStore
from app.db import Database
from app.resource_catalog import ResourceCatalog
from app.services.telegram_source import EncryptedTelegramSession, TelegramSourceService


def telegram_service(monkeypatch, tmp_path):
    paths = {
        "ROOT": tmp_path,
        "DB": tmp_path / "mediavault.sqlite",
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
    def __init__(self, messages=None, authorized=True):
        self.messages = list(messages or [])
        self.authorized = authorized
        self.session = FakeSession()
        self.disconnected = False
        self.logged_out = False
        self.entity = SimpleNamespace(
            id=123456, title="测试频道", username="media_channel"
        )

    async def is_user_authorized(self):
        return self.authorized

    async def get_me(self):
        return SimpleNamespace(
            id=42, first_name="Media", last_name="Vault", username="mediavault"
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

    async def disconnect(self):
        self.disconnected = True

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


def test_auth_restore_two_factor_logout_and_sync_failure(monkeypatch, tmp_path):
    conn, service = telegram_service(monkeypatch, tmp_path)
    client = FakeTelegramClient()
    service.sessions.save("existing-session")
    monkeypatch.setattr(service, "_make_client", AsyncMock(return_value=client))
    assert asyncio.run(service.restore()) is True
    assert service.account_state()["displayName"] == "Media Vault"
    assert service.sessions.load() == "serialized-session"
    assert asyncio.run(service._authorized_client()) is client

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
    failed = conn.execute("SELECT state FROM telegram_sync_job").fetchone()["state"]
    assert failed == "failed"

    asyncio.run(service.logout())
    assert service.account_state()["status"] == "logged_out"
    assert client.logged_out is True
    assert service.sessions.load() == ""
    with pytest.raises(ValueError, match="未登录"):
        asyncio.run(service._authorized_client())
    asyncio.run(service.close())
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
