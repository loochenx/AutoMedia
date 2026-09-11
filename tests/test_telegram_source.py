import asyncio
import sqlite3
from types import SimpleNamespace

import pytest

from app.db import Database
from app.domain import (
    download_link_filename, download_link_hash, download_link_size,
    safe_urlsplit, transfer_type_for_url, url_scheme,
)
from app.pipeline_store import iso
from app.resource_catalog import ResourceCatalog
from app.services.telegram_source import TelegramSourceService


def test_channel_input_normalization_supports_common_formats():
    cases = {
        "@example_channel": ("username", "example_channel"),
        "https://t.me/example_channel/123": ("username", "example_channel"),
        "t.me/s/example_channel/123": ("username", "example_channel"),
        "tg://resolve?domain=example_channel": ("username", "example_channel"),
        "https://t.me/c/123456/88": ("id", 123456),
        "-100123456": ("id", 123456),
        "https://t.me/+privateInviteHash": ("invite", "privateInviteHash"),
    }
    for raw, expected in cases.items():
        parsed = TelegramSourceService._channel_ref(raw)
        assert (parsed["kind"], parsed["value"]) == expected


def test_only_115_links_are_extracted_and_deduplicated():
    message = SimpleNamespace(entities=[], buttons=[])
    text = (
        "资源 https://115.com/s/abc123 提取码: A1B2 "
        "重复 https://115.com/s/abc123 其他 https://example.com/file"
    )
    assert TelegramSourceService._extract_urls(message, text) == [
        "https://115.com/s/abc123"
    ]
    assert TelegramSourceService._extract_access_code(text) == "A1B2"


def test_button_and_entity_links_are_supported():
    message = SimpleNamespace(
        entities=[SimpleNamespace(url="https://115.com/s/entity")],
        buttons=[[SimpleNamespace(url="https://115.com/s/button")]],
    )
    assert TelegramSourceService._extract_urls(message, "") == [
        "https://115.com/s/entity", "https://115.com/s/button"
    ]


def test_structured_references_keep_button_password_and_do_not_cross_assign_codes():
    message = SimpleNamespace(
        entities=[SimpleNamespace(url="https://115cdn.com/s/entity?password=2468")],
        buttons=[[SimpleNamespace(url="https://115cdn.com/s/button?pwd=1357")]],
    )
    extracted = TelegramSourceService._extract_links(
        message,
        "点击跳转 https://115.com/s/entity 提取码: 9999 "
        "另一个 https://115.com/s/other",
    )
    by_url = {item.url.split("?")[0]: item for item in extracted.references}
    assert by_url["https://115cdn.com/s/entity"].access_code == "2468"
    assert by_url["https://115cdn.com/s/button"].access_code == "1357"
    assert by_url["https://115.com/s/other"].access_code is None


def test_multi_provider_body_code_never_leaks_into_115():
    message = SimpleNamespace(entities=[], buttons=[])
    extracted = TelegramSourceService._extract_links(
        message,
        "115：https://115cdn.com/s/example "
        "百度：https://pan.baidu.com/s/example?pwd=Yu66 "
        "迅雷：https://pan.xunlei.com/s/example?pwd=prxt",
    )
    assert [(item.url, item.access_code) for item in extracted.references] == [
        ("https://115cdn.com/s/example", None),
    ]


def test_multi_provider_body_keeps_115_url_code():
    message = SimpleNamespace(entities=[], buttons=[])
    extracted = TelegramSourceService._extract_links(
        message,
        "百度：https://pan.baidu.com/s/example?pwd=Yu66 "
        "115：https://115cdn.com/s/example?password=p443",
    )
    assert extracted.references[0].access_code == "p443"


def test_ed2k_and_magnet_are_extracted_without_access_codes():
    message = SimpleNamespace(entities=[], buttons=[])
    extracted = TelegramSourceService._extract_links(
        message,
        "115：ed2k://|file|凡人修仙传.S01E186.mp4|2736387860|7FBE4F89BFE6FB3034B31AEA5EAF6F85|/ "
        "磁力 magnet:?xt=urn:btih:ABC123",
    )
    assert [(item.transfer_type, item.access_code) for item in extracted.references] == [
        ("ed2k", None), ("magnet", None)
    ]


def test_url_access_code_is_extracted_from_all_supported_query_names():
    message = SimpleNamespace(entities=[], buttons=[])
    for key in ("password", "pwd", "passcode", "code", "access_code", "p"):
        extracted = TelegramSourceService._extract_links(
            message, f"https://115cdn.com/s/{key}?{key}=A1B2"
        )
        assert extracted.references[0].access_code == "A1B2"


def test_access_code_backfill_reads_existing_origin_only(tmp_path):
    connection = sqlite3.connect(tmp_path / "telegram.sqlite", check_same_thread=False)
    connection.row_factory = sqlite3.Row
    Database.run_migrations(connection)
    now = iso()
    with connection:
        connection.execute(
            """INSERT INTO telegram_channel
               (id, channel_id, title, username, kind, trust_score, enabled,
                access_state, created_at, updated_at)
               VALUES ('channel-row', '2255128290', '测试频道', 'test', 'public',
                       80, 1, 'available', ?, ?)""", (now, now)
        )
        connection.execute(
            """INSERT INTO telegram_message
               (id, channel_id, message_id, message_date, text_excerpt,
                resource_count, deleted, created_at, updated_at)
               VALUES ('message-row', 'channel-row', 2685688, ?, '', 1, 0, ?, ?)""",
            (now, now, now),
        )
    catalog = ResourceCatalog(connection)
    resource_id, origin_id = catalog.ingest(
        "telegram", "花开锦绣 S01E05", "https://115cdn.com/s/button-code",
        source_key="telegram:2255128290:button-code", source_name="测试频道",
        metadata={"telegramMessageId": "message-row", "telegramChannelId": "2255128290"},
    )
    service = TelegramSourceService(connection, catalog)
    candidates = service.access_code_backfill_candidates()
    assert candidates["missingOrigins"] == 1
    assert candidates["recoverableMessages"] == 1
    assert candidates["items"][0]["originId"] == origin_id
    assert service.access_code_backfill_status()["state"] == "idle"

    class FakeClient:
        async def get_messages(self, _entity, ids):
            return [SimpleNamespace(
                id=2685688, message="点击跳转", entities=[],
                buttons=[[SimpleNamespace(url="https://115cdn.com/s/button-code?password=8888")]],
            )]

    service._authorized_client = lambda: asyncio.sleep(0, result=FakeClient())
    service._channel_entity = lambda _client, _channel: asyncio.sleep(0, result=object())
    checkpoints = []
    result = asyncio.run(service.process_access_code_backfill(
        candidates["items"], 0,
        lambda cursor, stats: checkpoints.append((cursor, dict(stats))),
    ))
    assert result["state"] == "completed"
    assert result["recovered"] == 1
    assert checkpoints[-1][0] == 1
    assert connection.execute(
        "SELECT access_code FROM resource_origin WHERE id = ?", (origin_id,)
    ).fetchone()[0] == "8888"
    assert connection.execute("SELECT COUNT(*) FROM resource_item").fetchone()[0] == 1


def test_abandoned_sync_leaves_the_channel_due_for_another_round(tmp_path):
    """放弃一轮同步是为了让故障露出来，不是要人工去把频道捡回来。"""

    connection = sqlite3.connect(tmp_path / "telegram.sqlite", check_same_thread=False)
    connection.row_factory = sqlite3.Row
    Database.run_migrations(connection)
    now = iso()
    with connection:
        connection.execute(
            """INSERT INTO telegram_channel
               (id, channel_id, title, kind, trust_score, enabled,
                access_state, created_at, updated_at)
               VALUES ('channel-gone', '998877', '断线频道', 'public', 80, 1,
                       'retrying', ?, ?)""", (now, now)
        )
        connection.execute(
            """INSERT INTO telegram_sync_job
               (id, channel_id, mode, state, priority, limit_count,
                attempt_count, created_at, updated_at)
               VALUES ('child-gone', 'channel-gone', 'incremental', 'pending',
                       50, 500, 9, ?, ?)""", (now, now)
        )
    service = TelegramSourceService(connection, ResourceCatalog(connection))
    assert service.abandon_sync_job("child-gone", "telegram_connection_error") is True
    child = connection.execute(
        "SELECT state, next_run_at FROM telegram_sync_job WHERE id = 'child-gone'"
    ).fetchone()
    assert child["state"] == "failed"
    assert child["next_run_at"] is None
    channel = connection.execute(
        """SELECT access_state, last_failure_code, next_retry_at
           FROM telegram_channel WHERE id = 'channel-gone'"""
    ).fetchone()
    # 频道留在 retrying：出口恢复后调度器自己会再排一轮，不用谁去点一下。
    assert channel["access_state"] == "retrying"
    assert channel["last_failure_code"] == "telegram_connection_error"
    assert channel["next_retry_at"] > now
    # 同一个子作业不会被放弃两次。
    assert service.abandon_sync_job("child-gone") is False
    connection.close()


def test_access_code_reconcile_isolates_provider_codes_and_clears_ambiguous(tmp_path):
    connection = sqlite3.connect(tmp_path / "reconcile.sqlite", check_same_thread=False)
    connection.row_factory = sqlite3.Row
    Database.run_migrations(connection)
    now = iso()
    with connection:
        connection.execute(
            """INSERT INTO telegram_channel
               (id, channel_id, title, username, kind, trust_score, enabled,
                access_state, created_at, updated_at)
               VALUES ('channel-row', '2255128290', '测试频道', 'test', 'public',
                       80, 1, 'available', ?, ?)""", (now, now)
        )
        connection.execute(
            """INSERT INTO telegram_message
               (id, channel_id, message_id, message_date, text_excerpt,
                resource_count, deleted, created_at, updated_at)
               VALUES ('message-row', 'channel-row', 2685688, ?, '', 2, 0, ?, ?)""",
            (now, now, now),
        )
    catalog = ResourceCatalog(connection)
    _, first = catalog.ingest(
        "telegram", "凡人修仙传 S01E05", "https://115cdn.com/s/first",
        source_key="telegram:first", metadata={"telegramMessageId": "message-row"},
        access_code="Yu66",
    )
    _, second = catalog.ingest(
        "telegram", "将夜 S01E01", "https://115cdn.com/s/second",
        source_key="telegram:second", metadata={"telegramMessageId": "message-row"},
        access_code="old1",
    )
    service = TelegramSourceService(connection, catalog)
    candidates = service.access_code_reconcile_candidates()
    assert candidates["originCount"] == 2
    assert candidates["messageCount"] == 1

    class FakeClient:
        async def get_messages(self, _entity, ids):
            return [SimpleNamespace(
                id=ids,
                message=(
                    "百度：https://pan.baidu.com/s/a?pwd=Yu66 "
                    "115：https://115cdn.com/s/first?password=p443 "
                    "115：https://115cdn.com/s/second"
                ), entities=[], buttons=[],
            )]

    service._authorized_client = lambda: asyncio.sleep(0, result=FakeClient())
    service._channel_entity = lambda _client, _channel: asyncio.sleep(0, result=object())
    result = asyncio.run(service.process_access_code_reconcile(
        candidates["items"], 0, lambda *_: None,
    ))
    assert result["state"] == "completed"
    assert result["corrected"] == 1
    assert result["cleared"] == 1
    rows = connection.execute(
        "SELECT id, access_code, access_code_state FROM resource_origin ORDER BY source_key"
    ).fetchall()
    assert (rows[0]["access_code"], rows[0]["access_code_state"]) == ("p443", "configured")
    assert (rows[1]["access_code"], rows[1]["access_code_state"]) == (None, "needs_review")
    detail = catalog.resource_detail(connection.execute(
        "SELECT resource_id FROM resource_origin WHERE id = ?", (first,)
    ).fetchone()[0])
    assert detail["origins"][0]["accessCodeState"] == "configured"
    assert service.access_code_reconcile_status()["state"] == "idle"

    assert catalog.mark_origin_access_code_review(first, "source_unavailable")
    assert connection.execute(
        "SELECT access_code, access_code_state FROM resource_origin WHERE id = ?", (first,)
    ).fetchone()["access_code"] == "p443"

    assert not catalog.set_origin_access_code_state("missing-origin", None, "missing")
    with pytest.raises(ValueError):
        catalog.set_origin_access_code_state(first, None, "invalid")
    assert catalog.set_origin_access_code_state(first, None, "missing")
    assert connection.execute(
        "SELECT access_code, access_code_state FROM resource_origin WHERE id = ?", (first,)
    ).fetchone()["access_code_state"] == "missing"


def test_access_code_reconcile_marks_origins_of_deleted_message_unavailable(tmp_path):
    connection = sqlite3.connect(tmp_path / "reconcile-deleted.sqlite", check_same_thread=False)
    connection.row_factory = sqlite3.Row
    Database.run_migrations(connection)
    now = iso()
    with connection:
        connection.execute(
            """INSERT INTO telegram_channel
               (id, channel_id, title, username, kind, trust_score, enabled,
                access_state, created_at, updated_at)
               VALUES ('channel-row', '2255128290', '测试频道', 'test', 'public',
                       80, 1, 'available', ?, ?)""", (now, now)
        )
        connection.execute(
            """INSERT INTO telegram_message
               (id, channel_id, message_id, message_date, text_excerpt,
                resource_count, deleted, created_at, updated_at)
               VALUES ('message-row', 'channel-row', 2685688, ?, '', 1, 0, ?, ?)""",
            (now, now, now),
        )
    catalog = ResourceCatalog(connection)
    _, origin = catalog.ingest(
        "telegram", "凡人修仙传 S01E05", "https://115cdn.com/s/first",
        source_key="telegram:first", metadata={"telegramMessageId": "message-row"},
        access_code="Yu66",
    )
    service = TelegramSourceService(connection, catalog)
    candidates = service.access_code_reconcile_candidates()

    class FakeClient:
        async def get_messages(self, _entity, ids):
            return []  # 原消息已经被频道删掉了

    service._authorized_client = lambda: asyncio.sleep(0, result=FakeClient())
    service._channel_entity = lambda _client, _channel: asyncio.sleep(0, result=object())
    result = asyncio.run(service.process_access_code_reconcile(
        candidates["items"], 0, lambda *_: None,
    ))
    assert result["state"] == "completed"
    assert result["unavailable"] == 1
    row = connection.execute(
        "SELECT access_code, access_code_state FROM resource_origin WHERE id = ?", (origin,)
    ).fetchone()
    # 访问码原样保留，只是标成「源已不可用」。
    assert (row["access_code"], row["access_code_state"]) == ("Yu66", "source_unavailable")
    connection.close()


def test_access_code_reconcile_handles_not_logged_in_and_temporary_error(tmp_path):
    connection = sqlite3.connect(tmp_path / "reconcile-errors.sqlite", check_same_thread=False)
    connection.row_factory = sqlite3.Row
    Database.run_migrations(connection)
    now = iso()
    with connection:
        connection.execute(
            """INSERT INTO telegram_channel
               (id, channel_id, title, username, kind, trust_score, enabled,
                access_state, created_at, updated_at)
               VALUES ('channel-row', '2255128290', '测试频道', 'test', 'public',
                       80, 1, 'available', ?, ?)""", (now, now)
        )
        connection.execute(
            """INSERT INTO telegram_message
               (id, channel_id, message_id, message_date, text_excerpt,
                resource_count, deleted, created_at, updated_at)
               VALUES ('message-row', 'channel-row', 2685688, ?, '', 1, 0, ?, ?)""",
            (now, now, now),
        )
    catalog = ResourceCatalog(connection)
    catalog.ingest(
        "telegram", "测试", "https://115cdn.com/s/error",
        source_key="telegram:error", metadata={"telegramMessageId": "message-row"},
    )
    service = TelegramSourceService(connection, catalog)
    candidates = service.access_code_reconcile_candidates()

    async def not_logged_in():
        raise ValueError("Telegram 用户账号未登录")

    service._authorized_client = not_logged_in
    waiting_user = asyncio.run(service.process_access_code_reconcile(
        candidates["items"], 0, lambda *_: None,
    ))
    assert waiting_user["state"] == "waiting_user"

    async def temporary_error():
        raise RuntimeError("connection closed")

    service._authorized_client = temporary_error
    waiting_retry = asyncio.run(service.process_access_code_reconcile(
        candidates["items"], 0, lambda *_: None,
    ))
    assert waiting_retry["state"] == "waiting_retry"


def test_link_extractor_normalizes_real_share_forms_and_reports_unresolved_115():
    url = "https://115cdn.com/s/sws3ao033xj"
    message = SimpleNamespace(
        entities=[SimpleNamespace(url=None, offset=4, length=len(url))],
        buttons=[[SimpleNamespace(url="https://115.com/?cid=not-a-share")]],
    )
    text = f"资源 \u200b{url}"
    extracted = TelegramSourceService._extract_links(message, text)
    assert extracted.share_urls == [url]
    assert extracted.body_count == 1
    # The URL entity repeats the body URL; it is still visible in diagnostics.
    assert extracted.entity_count == 1
    assert extracted.button_count == 0
    assert extracted.unresolved_115_count == 1


def test_link_extractor_supports_code115_and_does_not_keep_unusable_reference():
    message = SimpleNamespace(entities=[], buttons=[])
    extracted = TelegramSourceService._extract_links(
        message, "可用 code115://abc_123，页面 https://115.cn/folder/123"
    )
    assert extracted.share_urls == ["code115://abc_123"]
    assert extracted.unresolved_115_count == 1


def test_telegram_proxy_parses_shared_http_proxy():
    proxy = TelegramSourceService._proxy_from_url(
        "http://user%40name:secret%21@192.168.0.12:6152"
    )
    assert proxy == {
        "proxy_type": "http",
        "addr": "192.168.0.12",
        "port": 6152,
        "rdns": False,
        "username": "user@name",
        "password": "secret!",
    }


def test_telegram_proxy_supports_socks_and_rejects_invalid_urls():
    assert TelegramSourceService._proxy_from_url(None) is None
    assert TelegramSourceService._proxy_from_url(
        "socks5h://127.0.0.1:1080"
    ) == {
        "proxy_type": "socks5",
        "addr": "127.0.0.1",
        "port": 1080,
        "rdns": True,
    }
    with pytest.raises(ValueError):
        TelegramSourceService._proxy_from_url("ftp://127.0.0.1:21")


def test_ed2k_link_survives_spaces_and_apostrophes_in_its_filename():
    """A whitespace-terminated match used to truncate this to "ed2k://|file|A"."""

    message = SimpleNamespace(entities=[], buttons=[])
    link = (
        "ed2k://|file|A Record of a Mortal's Journey to Immortality.2020."
        "S01E184.2160p.WEB-DL.AVC.AAC-WF.mp4|2479018799|"
        "0A4D8CE88316E178104F791344B7BEEF|/"
    )
    extracted = TelegramSourceService._extract_links(
        message,
        f"📺 凡人修仙传 年番4 慕兰之战【更184集】\n{link}\n"
        "网盘 https://115cdn.com/s/swzabc 访问码：a1b2",
    )
    offline = [item for item in extracted.references if item.transfer_type == "ed2k"]
    assert [item.url for item in offline] == [link]


def test_ed2k_link_keeps_its_optional_hash_parameters():
    message = SimpleNamespace(entities=[], buttons=[])
    link = (
        "ed2k://|file|Some Show S01E02.mkv|1024|"
        "7FBE4F89BFE6FB3034B31AEA5EAF6F85|h=XZ3PLQ2K7NB4VUY6WERT5MJHGFDS|/"
    )
    extracted = TelegramSourceService._extract_links(message, f"链接 {link} 完")
    assert [item.url for item in extracted.references] == [link]


def test_malformed_ed2k_without_size_and_hash_is_not_collected():
    """An ed2k missing its mandatory fields cannot be handed to 115."""

    message = SimpleNamespace(entities=[], buttons=[])
    extracted = TelegramSourceService._extract_links(
        message, "ed2k://|file|只有名字.mkv|/",
    )
    assert extracted.references == []


def test_an_ed2k_link_carrying_a_fansub_tag_is_read_not_crashed():
    """字幕组名写在方括号里，是中文资源圈最常见的 ed2k 写法。

    ``urlsplit`` 把 ``//`` 到第一个 ``/`` 之间的东西当 netloc，里面出现方括号
    就按 IPv6 地址校验，不合格直接抛 ``ValueError``。2026-09-06 这条异常一路
    冒到 ``_sync_channel`` 外面，把 LEO 频道的索引钉在同一条消息上二十小时。
    """

    message = SimpleNamespace(entities=[], buttons=[])
    link = (
        "ed2k://|file|[诸神字幕组]某剧集_01[1080P][简繁内封].mkv|1234567"
        "|0123456789ABCDEF0123456789ABCDEF|/"
    )
    extracted = TelegramSourceService._extract_links(message, f"第一集来了\n{link}")

    assert [item.url for item in extracted.references] == [link]
    assert transfer_type_for_url(link) == "ed2k"
    # 认出协议之后，链接自己申报的那三样也得读得出来——它们决定这条链接顶替
    # 的是哪一集。
    assert download_link_filename(link) == "[诸神字幕组]某剧集_01[1080P][简繁内封].mkv"
    assert download_link_hash(link) == "0123456789abcdef0123456789abcdef"
    assert download_link_size(link) == 1234567


def test_a_share_url_with_a_stray_bracket_still_yields_the_share():
    """分享这一路本来就会先洗一遍链接，方括号在洗的时候就掉了。

    留这条是为了守住「洗过之后不该再有异常」——它和上面那条 ed2k 走的是
    ``_extract_links`` 里两个不同的分支。
    """

    message = SimpleNamespace(entities=[], buttons=[])
    extracted = TelegramSourceService._extract_links(
        message, "网盘 https://[115.com/s/swzabc 访问码：a1b2",
    )
    assert [(item.url, item.access_code) for item in extracted.references] == [
        ("https://115.com/s/swzabc", "a1b2"),
    ]


def test_the_url_shapes_urlsplit_refuses_come_back_empty():
    for raw in (
        "https://[115.com/s/swzabc",
        "https://a]b.com/s/swzabc",
        "ed2k://|file|[字幕组]片名.mkv|1|0123456789ABCDEF0123456789ABCDEF|/",
    ):
        parts = safe_urlsplit(raw)
        assert (parts.scheme, parts.netloc, parts.path) == ("", "", "")
    # 协议名在第一个冒号之前，读它从来不需要整条 URL 合法。
    assert url_scheme("ed2k://|file|[字幕组]片名.mkv|1|A|/") == "ed2k"
    assert url_scheme("https://[115.com/s/swzabc") == "https"
    assert url_scheme("没有协议") == ""
