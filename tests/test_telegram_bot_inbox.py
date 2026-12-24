"""转发一条消息给 Bot，它认出能补哪几集。

这里守的两件事，一件是「不该说话的时候一个字都别发」——白名单之外的聊天、
冷启动时 Telegram 补推的历史、过期的按钮；另一件是「说话的时候别说错」——
访问码不回显，模糊错误不写成失效。
"""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import Mock,AsyncMock

import httpx
import pytest

from app.config import AppConfig, AppPaths, CredentialStore
from app.db import Database
from app.services.telegram_bot import (
    TelegramBotInbox,
    render_pick_card,
    render_preview_card,
    render_scan_failure,
    render_scope_card,
)


class FakeAsyncClient:
    def __init__(self, handler):
        self.handler = handler
        self.requests = []
        self.closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def aclose(self):
        self.closed = True

    async def post(self, url, **kwargs):
        method = url.rsplit("/", 1)[-1]
        self.requests.append((method, kwargs.get("json") or {}))
        return self.handler(method, kwargs.get("json") or {})


def ok(payload=None):
    return httpx.Response(200, json={"ok": True, "result": payload})


def inbox_for(tmp_path, monkeypatch, handler, *, enabled=True, pipeline=None, scope_rows=None):
    AppPaths.ROOT = tmp_path
    AppPaths.DB = tmp_path / "automedia.sqlite"
    AppPaths.CONFIG = tmp_path / "config.json"
    AppPaths.SECRETS = tmp_path / "secrets.json"
    AppPaths.SESSION_KEY = tmp_path / ".session-key"
    Database.close_connection()
    Database.initialize()
    conn = Database.connect()
    CredentialStore.save({
        "telegram.bot.token": "123456:fake-token",
        "telegram.bot.chat.default": "555",
    })
    services = SimpleNamespace(
        config=AppConfig(enableTgIntake=enabled),
        http_proxy=None,
        pipeline=pipeline or SimpleNamespace(),
    )
    bot = TelegramBotInbox(services, conn)
    if pipeline is not None or scope_rows is not None:
        monkeypatch.setattr(bot.subscription_queries, "list", Mock(return_value=scope_rows if scope_rows is not None else [
            {"id": "sub-1", "title": "凡人修仙传", "kind": "tv", "missing_count": 2},
            {"id": "sub-2", "title": "遮天", "kind": "tv", "missing_count": 1},
        ]))
    client = FakeAsyncClient(handler)
    monkeypatch.setattr(bot, "_client", lambda: client)
    # 冷启动的丢弃线由测试自己摆，默认让「现在」的消息进得来。
    bot._started_at = 0.0
    return bot, client


def message(text, chat="555", date=None, group=None):
    body = {"chat": {"id": int(chat)}, "date": date or time.time(), "text": text}
    if group:
        body["media_group_id"] = group
    return {"update_id": 1, "message": body}


SHARE = "https://115.com/s/swabcde?password=1234"


def fake_pipeline(**overrides):
    base = SimpleNamespace(
        manual_pack_gaps=Mock(return_value=[
            {"taskId": "t1", "season": 1, "episode": 186},
        ]),
        manual_movie_gap=Mock(return_value=None),
        preview_message_links=Mock(),
        commit_message_links=Mock(),
        commit_manual_pack=Mock(),
    )
    for key, value in overrides.items():
        setattr(base, key, value)
    base.preview_message_links_async=AsyncMock(side_effect=base.preview_message_links)
    base.commit_message_links_async=AsyncMock(side_effect=base.commit_message_links)
    base.commit_manual_pack_async=AsyncMock(side_effect=base.commit_manual_pack)
    return base


# ---------- 该闭嘴的时候 ----------


def test_a_message_from_another_chat_produces_no_outbound_call(tmp_path, monkeypatch):
    """白名单之外的聊天连拒绝都不回。

    回一句「无权使用」等于向陌生人确认这个 Bot 是活的，那正是不该给的信息。
    """

    bot, client = inbox_for(tmp_path, monkeypatch, lambda *_: ok())
    asyncio.run(bot._dispatch(message(f"补集 {SHARE}", chat="999")))
    assert client.requests == []


def test_the_history_telegram_replays_on_a_cold_start_is_dropped(tmp_path, monkeypatch):
    """重启后 Telegram 会把最多 24 小时没确认的更新一次给过来。

    照单处理的话，升级第一件事就是把昨天的转发当成新的重放一遍——和入库通知
    迁移回填 notified_at 挡的是同一件事。
    """

    bot, client = inbox_for(tmp_path, monkeypatch, lambda *_: ok())
    bot._started_at = time.time()
    asyncio.run(bot._dispatch(message(f"补集 {SHARE}", date=time.time() - 3600)))
    assert client.requests == []


def test_a_message_without_links_is_not_answered(tmp_path, monkeypatch):
    """闲聊不该变成回声。"""

    bot, client = inbox_for(tmp_path, monkeypatch, lambda *_: ok())
    asyncio.run(bot._dispatch(message("今晚吃什么")))
    assert client.requests == []


def test_the_poller_never_starts_while_the_switch_is_off(tmp_path, monkeypatch):
    bot, _ = inbox_for(tmp_path, monkeypatch, lambda *_: ok(), enabled=False)

    async def scenario():
        bot.start()
        return bot.task, bot.scan_task

    assert asyncio.run(scenario()) == (None, None)


def test_a_button_from_an_expired_session_asks_for_a_new_forward(tmp_path, monkeypatch):
    """会话是内存里的，重启就没了——那就说清楚，别装作还记得。"""

    bot, client = inbox_for(tmp_path, monkeypatch, lambda *_: ok({"message_id": 7}))
    asyncio.run(bot._on_callback({
        "id": "cb1", "data": "s:deadbeef:0",
        "message": {"chat": {"id": 555}, "message_id": 7},
    }))
    sent = [payload for method, payload in client.requests if method == "sendMessage"]
    assert "重新转发" in sent[0]["text"]


def test_a_webhook_conflict_is_reported_not_silently_undone(tmp_path, monkeypatch):
    """409 意味着这个 Bot 设了 webhook。替人删掉不是我们该做的决定。"""

    bot, client = inbox_for(
        tmp_path, monkeypatch, lambda *_: httpx.Response(409, json={"ok": False}),
    )
    with pytest.raises(Exception) as caught:
        asyncio.run(bot._call("getUpdates", {}))
    assert "webhook" in str(caught.value)
    assert [method for method, _ in client.requests] == ["getUpdates"]


def test_polling_reuses_a_proxy_connection_and_replaces_it_after_transport_failure(
    tmp_path, monkeypatch,
):
    calls = {"n": 0}

    def respond(*_args):
        calls["n"] += 1
        if calls["n"] == 3:
            raise httpx.ConnectError("proxy disconnected")
        return ok([])

    bot, _ = inbox_for(tmp_path, monkeypatch, respond)
    clients = []

    def make_client():
        client = FakeAsyncClient(respond)
        clients.append(client)
        return client

    monkeypatch.setattr(bot, "_client", make_client)

    async def scenario():
        await bot._call("getUpdates", {})
        await bot._call("getUpdates", {})
        assert len(clients) == 1
        with pytest.raises(httpx.ConnectError):
            await bot._call("getUpdates", {})
        assert clients[0].closed
        await bot._call("getUpdates", {})
        assert len(clients) == 2
        await bot._close_poll_client()
        assert clients[1].closed

    asyncio.run(scenario())


# ---------- 一次转发只产一张卡 ----------


def test_a_forwarded_album_produces_one_card_not_three(tmp_path, monkeypatch):
    """转发图文组时 Telegram 把一组拆成多条 update，正文只挂在其中一条上。"""

    bot, client = inbox_for(
        tmp_path, monkeypatch, lambda *_: ok({"message_id": 7}),
        pipeline=fake_pipeline(),
    )

    async def scenario():
        for text in (f"凡人修仙传 {SHARE}", "", ""):
            await bot._dispatch(message(text, group="g1"))
        assert client.requests == []
        bot._groups["g1"]["due"] = 0.0
        await bot._flush_groups()

    asyncio.run(scenario())
    assert [method for method, _ in client.requests] == ["sendMessage"]


def test_the_four_steps_edit_one_card_instead_of_sending_four(tmp_path, monkeypatch):
    """四步全在一条消息里翻页，聊天记录只留一条。"""

    preview = {
        "linkCount": 1, "subscriptionCount": 1,
        "rows": [{
            "url": "https://115.com/s/swabcde", "transferType": "share",
            "transferLabel": "115 分享", "hasAccessCode": True,
            "structuredTitle": "凡人修仙传", "season": 1, "titleAgrees": True,
            "state": "matched", "knownResource": None,
            "matches": [{
                "subscriptionId": "sub-1", "title": "凡人修仙传", "kind": "tv",
                "season": 1, "titleAgrees": True,
                "fills": [{"taskId": "t1", "season": 1, "episode": 186}],
            }],
        }],
    }
    pipeline = fake_pipeline(
        preview_message_links=Mock(return_value=preview),
        commit_message_links=Mock(return_value={
            "scanJobs": [{
                "subscriptionId": "sub-1", "title": "凡人修仙传", "jobId": "job:1",
            }],
            "attachedTaskCount": 0, "attachedTasks": [],
        }),
    )
    bot, client = inbox_for(
        tmp_path, monkeypatch, lambda *_: ok({"message_id": 7}), pipeline=pipeline,
    )

    async def scenario():
        await bot._dispatch(message(f"凡人修仙传 {SHARE}"))
        token = next(iter(bot.sessions))
        for data in (f"s:{token}:0", f"s:{token}:go", f"c:{token}:ok"):
            await bot._on_callback({
                "id": "cb", "data": data,
                "message": {"chat": {"id": 555}, "message_id": 7},
            })
        return token

    asyncio.run(scenario())
    methods = [method for method, _ in client.requests]
    assert methods.count("sendMessage") == 1
    assert methods.count("editMessageText") == 3
    assert pipeline.commit_message_links.call_args[0][0] == f"凡人修仙传 {SHARE}"
    # 分享 + 剧集只交链接和订阅号，具体哪一集等目录扫描说了算。
    assert pipeline.commit_message_links.call_args[0][1] == [
        {"url": "https://115.com/s/swabcde", "subscriptionId": "sub-1"},
    ]
    assert bot.watches[0].job_id == "job:1"
    # 下一次转发默认还补这一部。
    assert bot.last_scope == ["sub-1"]


def test_no_card_ever_carries_the_access_code(tmp_path, monkeypatch):
    """访问码只回一个「有没有」。卡片是会留在聊天记录里的。"""

    preview = {
        "linkCount": 1, "subscriptionCount": 1,
        "rows": [{
            # 预览接口回的就是摘掉码的那一版；这里守的是渲染不会把码补回去。
            "url": "https://115.com/s/swabcde", "transferType": "share",
            "transferLabel": "115 分享", "hasAccessCode": True,
            "structuredTitle": "凡人修仙传", "season": 1, "titleAgrees": True,
            "state": "matched", "knownResource": None,
            "matches": [{
                "subscriptionId": "sub-1", "title": "凡人修仙传", "kind": "tv",
                "season": 1, "titleAgrees": True,
                "fills": [{"taskId": "t1", "season": 1, "episode": 186}],
            }],
        }],
    }
    pipeline = fake_pipeline(preview_message_links=Mock(return_value=preview))
    bot, client = inbox_for(
        tmp_path, monkeypatch, lambda *_: ok({"message_id": 7}), pipeline=pipeline,
    )

    async def scenario():
        await bot._dispatch(message(f"凡人修仙传 {SHARE} 访问码: 1234"))
        token = next(iter(bot.sessions))
        for data in (f"s:{token}:0", f"s:{token}:go"):
            await bot._on_callback({
                "id": "cb", "data": data,
                "message": {"chat": {"id": 555}, "message_id": 7},
            })

    asyncio.run(scenario())
    for _, payload in client.requests:
        assert "1234" not in payload.get("text", "")


# ---------- 扫描读完之后 ----------


def _scan_preview(url=SHARE):
    return {
        "url": url,
        "rows": [
            {"taskId": "t1", "season": 1, "episode": 186, "status": "matched",
             "fileId": "f1", "fileName": "E186.mkv", "options": [{"fileId": "f1"}]},
            {"taskId": "t2", "season": 1, "episode": 187, "status": "matched",
             "fileId": "f2", "fileName": "E187.mkv", "options": [{"fileId": "f2"}]},
            {"taskId": "t3", "season": 1, "episode": 190, "status": "merged",
             "fileId": None, "options": []},
        ],
        "wantedCount": 3, "matchedCount": 2, "seasonUnknownCount": 0,
        "truncated": None, "truncatedNote": None,
    }


def test_the_pick_card_goes_out_once_however_long_nobody_answers(tmp_path, monkeypatch):
    """扫描读完的那张卡只发一次。

    真出过一次：同一张「这个包能补 1 集」在聊天里连着来了两遍。卡片发出去之
    后 watch 要留在队列里——按钮按下时得靠它找回这次扫描——但跟进循环每 5 秒
    还会把它当成「还没读完」再跑一遍，于是每 5 秒重发一张，直到有人去点。
    """

    sent = []

    def handler(method, payload):
        if method == "sendMessage":
            sent.append(payload["text"])
        return ok({"message_id": 9 + len(sent)})

    bot, _ = inbox_for(tmp_path, monkeypatch, handler)
    bot.jobs = SimpleNamespace(pack_scan=Mock(return_value={
        "state": "succeeded", "progress": {}, "detail": None, "error": None,
        "preview": _scan_preview(),
    }))

    async def scenario():
        from app.services.telegram_bot import ScanWatch
        watch = ScanWatch(
            token="tok1", job_id="job:1", subscription_id="sub-1",
            title="凡人修仙传", chat_id="555",
        )
        bot.watches.append(watch)
        for _ in range(5):
            await bot._poll_scan(watch)

    asyncio.run(scenario())
    assert len(sent) == 1, sent
    # 卡片发完 watch 仍然在队列里，否则按钮就找不回这次扫描了。
    assert len(bot.watches) == 1
    assert bot.jobs.pack_scan.call_count == 1


def test_a_card_nobody_answers_is_deleted_when_it_expires(tmp_path, monkeypatch):
    """过期的卡片直接从聊天里删掉，不留一颗按下去只会说「已过期」的按钮。

    会话有 30 分钟的 TTL，扫描跟进原来一条都不丢——连着扫描结果活到进程重启。
    中途这几张卡是操作台不是记录：那次补集做成了什么，入库通知会另说一条。
    """

    from app.services.telegram_bot import ScanWatch, Session, SESSION_TTL_SECONDS

    deleted = []

    def handler(method, payload):
        if method == "deleteMessage":
            deleted.append(payload["message_id"])
        return ok({"message_id": 9})

    bot, _ = inbox_for(tmp_path, monkeypatch, handler)
    old = time.monotonic() - SESSION_TTL_SECONDS - 1
    bot.watches.extend([
        ScanWatch(
            token="stale-watch", job_id="job:1", subscription_id="sub-1",
            title="凡人修仙传", chat_id="555", card_message_id=31, created=old,
        ),
        ScanWatch(
            token="fresh-watch", job_id="job:2", subscription_id="sub-1",
            title="凡人修仙传", chat_id="555", card_message_id=32,
        ),
    ])
    bot.sessions["stale-sess"] = Session(
        token="stale-sess", chat_id="555", text=SHARE, created=old, message_id=33,
    )
    bot.sessions["fresh-sess"] = Session(
        token="fresh-sess", chat_id="555", text=SHARE,
        created=time.monotonic(), message_id=34,
    )

    asyncio.run(bot._sweep())

    assert sorted(deleted) == [31, 33]
    assert [watch.token for watch in bot.watches] == ["fresh-watch"]
    assert list(bot.sessions) == ["fresh-sess"]


def test_one_card_that_cannot_be_deleted_does_not_take_the_rest_with_it(
    tmp_path, monkeypatch,
):
    """删不掉一条，后面几条照删，而且不许往上抛。

    Telegram 只让删 48 小时内自己发的，人手先删过的还会回「message to delete
    not found」——删不掉是常事，不是异常。而 `_scan_loop` 里调 `_sweep` 的那
    一句在 try 外面：抛上去整条扫描跟进循环就没了，要重启才回来。正式环境上
    真复现过一次，这条测试守住。
    """

    from app.services.telegram_bot import ScanWatch, SESSION_TTL_SECONDS

    tried = []

    def handler(method, payload):
        if method == "deleteMessage":
            tried.append(payload["message_id"])
            if payload["message_id"] == 41:
                return httpx.Response(
                    200,
                    json={"ok": False, "description": "Bad Request: message to "
                          "delete not found"},
                )
        return ok({"message_id": 9})

    bot, _ = inbox_for(tmp_path, monkeypatch, handler)
    old = time.monotonic() - SESSION_TTL_SECONDS - 1
    bot.watches.extend([
        ScanWatch(
            token="doomed", job_id="job:1", subscription_id="sub-1",
            title="凡人修仙传", chat_id="555", card_message_id=41, created=old,
        ),
        ScanWatch(
            token="behind-it", job_id="job:2", subscription_id="sub-1",
            title="凡人修仙传", chat_id="555", card_message_id=42, created=old,
        ),
    ])

    asyncio.run(bot._sweep())

    assert sorted(tried) == [41, 42]
    assert bot.watches == []


def test_taking_everything_the_scan_matched_queues_exactly_those(tmp_path, monkeypatch):
    """「全部收下」只收 matched。

    merged / season_unknown / missing 从来不自动选——那三种正是需要人判断的，
    卡片只报个数，交给你自己处理。
    """

    pipeline = fake_pipeline(
        commit_manual_pack=Mock(return_value={"episodeCount": 2, "transferId": "tr1"}),
    )
    bot, client = inbox_for(
        tmp_path, monkeypatch, lambda *_: ok({"message_id": 9}), pipeline=pipeline,
    )
    bot.jobs = SimpleNamespace(pack_scan=Mock(return_value={
        "state": "succeeded", "progress": {}, "detail": None, "error": None,
        "preview": _scan_preview(),
    }))

    async def scenario():
        from app.services.telegram_bot import ScanWatch
        watch = ScanWatch(
            token="tok1", job_id="job:1", subscription_id="sub-1",
            title="凡人修仙传", chat_id="555",
        )
        bot.watches.append(watch)
        await bot._poll_scan(watch)
        await bot._on_callback({
            "id": "cb", "data": "p:tok1:ok",
            "message": {"chat": {"id": 555}, "message_id": 9},
        })

    asyncio.run(scenario())
    assert pipeline.commit_manual_pack.call_args[0][1] == SHARE
    assert pipeline.commit_manual_pack.call_args[0][2] == [
        {"taskId": "t1", "fileId": "f1", "fileName": "E186.mkv"},
        {"taskId": "t2", "fileId": "f2", "fileName": "E187.mkv"},
    ]
    assert bot.watches == []


def test_an_uncertain_115_answer_is_never_written_as_dead(tmp_path, monkeypatch):
    """模糊错误不得判定为分享永久失效——文案也要守住。"""

    said = render_scan_failure("凡人修仙传", {"code": "share_uncertain", "message": ""})
    assert "失效" not in said.replace("先不当它失效", "")
    assert "再试" in said
    for code in ("access_code_invalid", "share_invalid", "no_waiting_episodes"):
        assert "扫描没能完成" not in render_scan_failure("遮天", {"code": code})
    assert "扫描没能完成" in render_scan_failure("遮天", {"code": "unknown_thing"})


# ---------- 排版 ----------


def test_the_scope_list_counts_what_the_web_counts(tmp_path, monkeypatch):
    """键盘上的名单和网页的挑选列表必须是同一份。

    真出过一次：网页只列两部，Bot 列三部。多出来的那部是周更番刚排的下一集
    ——任务已经在等资源，TMDB 却还没给它播出日期。两个数各自都自洽，但同一件
    事在两个入口给两份名单，比哪一份更准都更糟。
    """

    inbox, _ = inbox_for(tmp_path, monkeypatch, lambda *a, **k: {}, pipeline=fake_pipeline(), scope_rows=[
            {"id": "aired", "title": "完美世界", "kind": "tv",
             "missing_count": 1, "movie_present": 0},
            # TMDB 还没标记播出：任务在等，网页不算它缺，这里也不算。
            {"id": "unaired", "title": "将夜", "kind": "tv",
             "missing_count": 0, "movie_present": 0},
            {"id": "film", "title": "流浪地球2", "kind": "movie",
             "missing_count": 1, "movie_present": 0},
            {"id": "have-it", "title": "八仙！", "kind": "movie",
             "missing_count": 0, "movie_present": 1},
        ])
    assert [option["title"] for option in inbox._scope_options()] == [
        "完美世界", "流浪地球2",
    ]


def test_unknown_inventory_and_future_movies_are_not_offered_as_missing(tmp_path, monkeypatch):
    inbox, _ = inbox_for(tmp_path, monkeypatch, lambda *a, **k: {}, scope_rows=[
        {"id": "unknown-film", "title": "库存不可用", "kind": "movie", "missing_count": None, "movie_present": 0},
        {"id": "future-film", "title": "尚未上映", "kind": "movie", "missing_count": 0, "movie_present": 0},
        {"id": "unknown-tv", "title": "库存不可用剧集", "kind": "tv", "missing_count": None},
        {"id": "missing", "title": "已上映且缺失", "kind": "movie", "missing_count": 1, "movie_present": 0},
    ])
    assert inbox._scope_options() == [{"id": "missing", "title": "已上映且缺失", "waiting": 1}]


def test_scope_queries_use_the_bot_connection_and_leave_pipeline_reads_alone(tmp_path, monkeypatch):
    from app.repositories import SubscriptionRepo

    inbox, _ = inbox_for(tmp_path, monkeypatch, lambda *a, **k: {})
    SubscriptionRepo(inbox.conn).add({"id": "movie", "title": "测试电影", "tmdb_id": 901, "kind": "movie"})
    pipeline_conn = Database.connect()
    inbox.services.pipeline = SimpleNamespace(subscription_repo=SubscriptionRepo(pipeline_conn))
    bot_reads, pipeline_reads = [], []
    inbox.conn.set_trace_callback(bot_reads.append)
    pipeline_conn.set_trace_callback(pipeline_reads.append)
    before = inbox.conn.total_changes
    try:
        assert inbox._scope_options() == []
        assert inbox.conn.total_changes == before
        assert any("FROM subscription" in sql for sql in bot_reads)
        assert pipeline_reads == []
    finally:
        inbox.conn.set_trace_callback(None)
        pipeline_conn.close()


def test_the_scope_card_lists_nothing_when_nothing_waits():
    body, markup = render_scope_card(2, [], set(), "tok")
    assert "暂无可补集的订阅" in body
    assert markup["inline_keyboard"] == []


def test_the_scope_card_marks_what_is_already_chosen():
    options = [{"id": "a", "title": "凡人修仙传"}, {"id": "b", "title": "遮天"}]
    body, markup = render_scope_card(1, options, {"a"}, "tok")
    labels = [button["text"] for row in markup["inline_keyboard"] for button in row]
    assert "✓ 凡人修仙传" in labels
    assert "遮天" in labels
    assert "开始比对（1 部）" in labels


def test_a_link_the_catalog_already_holds_is_called_out():
    """扫一遍已收录的分享只会白花 115 的限速预算。"""

    preview = {"rows": [{
        "url": "https://115.com/s/swabcde", "transferType": "share",
        "transferLabel": "115 分享", "hasAccessCode": False, "state": "matched",
        "titleAgrees": True, "matches": [{
            "subscriptionId": "sub-1", "title": "凡人修仙传", "kind": "tv",
            "season": 1, "titleAgrees": True, "fills": [{"taskId": "t1"}],
        }],
        "knownResource": {
            "resourceId": "r1", "title": "凡人修仙传",
            "firstSeenAt": "2026-08-14T02:00:00+00:00", "permanentState": None,
        },
    }]}
    body, markup = render_preview_card(preview, "tok")
    assert "资源库已有（2026-08-14 收录）" in body
    assert "白花 115 的限速预算" in body
    labels = [button["text"] for button in markup["inline_keyboard"][0]]
    # 仍然让确认——作用域是你指定的，我们只是把浪费说出来。
    assert labels == ["仍然比对", "算了"]


def test_a_link_that_matches_nothing_says_so():
    preview = {"rows": [{
        "url": "magnet:?xt=urn:btih:abc", "transferType": "magnet",
        "transferLabel": "磁力", "hasAccessCode": False, "state": "unmatched",
        "titleAgrees": False, "matches": [], "knownResource": None,
    }]}
    body, markup = render_preview_card(preview, "tok")
    assert "都对不上" in body
    assert [button["text"] for button in markup["inline_keyboard"][0]] == ["算了"]


def _bare_link_preview(said=None):
    """转发一条光秃秃的链接：消息里一个字都没写，只有地址。

    这是这个功能最常见的用法。``structuredTitle`` 为空就是「什么都没说」，
    ``titleAgrees`` 跟着为假——假在这里不代表贴错了，只代表无从判断。
    """

    return {"rows": [{
        "url": "https://115.com/s/swzpack", "transferType": "share",
        "transferLabel": "转存", "hasAccessCode": True, "state": "matched",
        "titleAgrees": False, "knownResource": None, "structuredTitle": said,
        "matches": [{
            "subscriptionId": "sub-1", "title": "完美世界", "kind": "tv",
            "season": 1, "titleAgrees": False,
            "fills": [{"taskId": "t1", "season": 1, "episode": 285}],
        }],
    }]}


def test_a_bare_link_is_still_offered_and_says_nothing_about_names():
    """没写作品名不等于写错了作品名。

    分享+剧集要过一次目录扫描，文件名的集号才是真闸门；在这儿按标题拦一道，
    只会把「转发一条链接」这个最常见的用法判死。
    """

    body, markup = render_preview_card(_bare_link_preview(), "tok")
    assert "完美世界：可补 1 集" in body
    assert "名字" not in body
    assert [button["text"] for button in markup["inline_keyboard"][0]] == ["确认", "算了"]


def test_a_link_whose_text_names_another_work_still_says_so():
    """消息里确实写了别的作品时，那句提醒要出现——但仍然让提交。"""

    body, _ = render_preview_card(_bare_link_preview("遮天"), "tok")
    assert "完美世界：可补 1 集（消息里写的是《遮天》）" in body


def test_confirming_submits_a_bare_link():
    from app.services.telegram_bot import _selections

    assert _selections(_bare_link_preview()) == [
        {"url": "https://115.com/s/swzpack", "subscriptionId": "sub-1"},
    ]


def test_the_pick_card_writes_runs_and_counts_what_needs_a_person():
    body, markup = render_pick_card("凡人修仙传", _scan_preview(), "tok")
    assert "凡人修仙传 · 这个包能补 2 集" in body
    assert "S01E186–E187" in body
    assert "另有 1 集要你定：1 集是多集合并文件" in body
    # 卡片只给「收下」这一个动作，不往网页指路。要人判断的那几集报个数就够
    # 了，去哪儿处理是你自己的事。
    assert [button["text"] for button in markup["inline_keyboard"][0]] == ["全部收下 2 集"]


def test_a_pack_with_nothing_to_take_leaves_no_buttons_at_all():
    """一集都对不上时，卡片是纯通报，没有可点的东西。"""

    preview = _scan_preview()
    for row in preview["rows"]:
        row["status"] = "merged"
        row["fileId"] = None
    preview["matchedCount"] = 0
    body, markup = render_pick_card("凡人修仙传", preview, "tok")
    assert "这个包里没有对得上的集" in body
    assert markup["inline_keyboard"] == []


def test_telegram_saying_no_without_a_reason_still_says_something(tmp_path, monkeypatch):
    """从前抛的是 ``RuntimeError("")``，日志里只剩一句「失败：」。

    生产日志里 95 条「Telegram 收消息轮询失败：」后面什么都没有，就是这么来的：
    Telegram 回了 ``{"ok": false}`` 但没给 ``description``。错误码至少能查。
    """
    bot, _ = inbox_for(
        tmp_path, monkeypatch,
        lambda method, payload: httpx.Response(200, json={"ok": False, "error_code": 420}),
    )
    with pytest.raises(RuntimeError) as caught:
        asyncio.run(bot._call("getUpdates", {}))
    assert "420" in str(caught.value)
    assert "getUpdates" in str(caught.value)


def test_a_gateway_error_page_is_not_a_json_decode_error(tmp_path, monkeypatch):
    """代理插进来的 502 不是 JSON，别让调用方只拿到一句 Expecting value。"""
    bot, _ = inbox_for(
        tmp_path, monkeypatch,
        lambda method, payload: httpx.Response(502, text="<html>Bad Gateway</html>"),
    )
    with pytest.raises(RuntimeError) as caught:
        asyncio.run(bot._call("getUpdates", {}))
    assert "502" in str(caught.value)


def test_the_description_is_kept_when_telegram_gives_one(tmp_path, monkeypatch):
    bot, _ = inbox_for(
        tmp_path, monkeypatch,
        lambda method, payload: httpx.Response(
            200, json={"ok": False, "error_code": 400, "description": "chat not found"},
        ),
    )
    with pytest.raises(RuntimeError) as caught:
        asyncio.run(bot._call("getUpdates", {}))
    assert str(caught.value) == "chat not found"


def test_a_poll_failure_without_a_message_still_names_the_exception(
    tmp_path, monkeypatch, caplog,
):
    """``str(exc)`` 是空的时候，日志里至少要有类型名。"""

    class Silent(Exception):
        pass

    bot, _ = inbox_for(tmp_path, monkeypatch, lambda method, payload: ok([]))
    calls = {"n": 0}

    async def explode(method, payload):
        calls["n"] += 1
        if calls["n"] > 1:
            raise asyncio.CancelledError
        raise Silent()

    async def instant(*_args):
        return None

    monkeypatch.setattr(bot, "_call", explode)
    monkeypatch.setattr(asyncio, "sleep", instant)
    with caplog.at_level("WARNING", logger="telegram.bot"):
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(bot._update_loop())
    line = next(r for r in caplog.records if "收消息轮询失败" in r.getMessage())
    assert line.getMessage().rstrip().endswith("Silent")
    # 一串失败里的头一条带堆栈，好让人查得下去。
    assert line.exc_info is not None


def test_poll_recovery_uses_only_regular_requests_and_preserves_dispatch_and_offset(
    tmp_path, monkeypatch, caplog,
):
    responses = iter((
        ok([]),  # healthy startup: no recovery event
        httpx.Response(429, headers={"Retry-After": "149"}, json={
            "ok": False, "error_code": 429, "parameters": {"retry_after": 180},
            "description": "sensitive provider text",
        }),
        httpx.Response(502, text="bad gateway"),
        ok([]),  # even an empty successful poll proves the receive endpoint responded
        ok([{"update_id": 71}]),
        httpx.ReadTimeout(""),
        ok([{"update_id": 72}, {"update_id": 73}]),
        asyncio.CancelledError(),
    ))

    def respond(method, payload):
        result = next(responses)
        if isinstance(result, BaseException):
            raise result
        return result

    bot, client = inbox_for(tmp_path, monkeypatch, respond)
    sleep = AsyncMock()
    dispatch = AsyncMock(side_effect=[None, RuntimeError("dispatch failed"), None])
    monkeypatch.setattr(asyncio, "sleep", sleep)
    monkeypatch.setattr(bot, "_dispatch", dispatch)
    with caplog.at_level("INFO", logger="telegram.bot"), pytest.raises(asyncio.CancelledError):
        asyncio.run(bot._update_loop())

    assert [call.args[0] for call in sleep.await_args_list] == [180, 10, 5]
    assert [method for method, _ in client.requests] == ["getUpdates"] * 8
    assert [payload["offset"] for _, payload in client.requests] == [None] * 5 + [72, 72, 74]
    assert [call.args[0]["update_id"] for call in dispatch.await_args_list] == [71, 72, 73]
    recovery = [r for r in caplog.records if "收消息轮询恢复" in r.getMessage()]
    assert [r.getMessage() for r in recovery] == [
        "Telegram Bot 收消息轮询恢复（此前连续失败 2 次）",
        "Telegram Bot 收消息轮询恢复（此前连续失败 1 次）",
    ]
    assert "Telegram 更新处理失败" in caplog.text
    assert "sensitive provider text" not in caplog.text
    assert client.closed


@pytest.mark.parametrize(("response", "seconds"), [
    (httpx.Response(429, text="limited", headers={"Retry-After": "150"}), 150),
    (httpx.Response(200, headers={"Retry-After": "160"}, json={
        "ok": False, "error_code": 429, "parameters": {"retry_after": 17},
    }), 160),
    (httpx.Response(429, json={"ok": False, "parameters": {"retry_after": -1}}), 60),
    (httpx.Response(429, json=None), 60),
])
def test_poll_rate_limit_uses_longest_hint_even_without_json(tmp_path, monkeypatch, response, seconds):
    from app.services.telegram_bot import PollRateLimited

    bot, _ = inbox_for(tmp_path, monkeypatch, lambda *_: response)
    with pytest.raises(PollRateLimited) as caught:
        asyncio.run(bot._call("getUpdates", {}))
    assert caught.value.seconds == seconds


@pytest.mark.parametrize("bad", [
    ok(None), ok("not an update list"), ok([{"update_id": True}]),
    httpx.Response(503, json={"ok": True, "result": []}),
])
def test_invalid_poll_reply_or_cancellation_never_claims_recovery(tmp_path, monkeypatch, caplog, bad):
    replies = iter([httpx.Response(409), bad])

    def respond(*_):
        response = next(replies, None)
        if response is None:
            raise asyncio.CancelledError
        return response

    bot, client = inbox_for(tmp_path, monkeypatch, respond)
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)
    with caplog.at_level("INFO", logger="telegram.bot"), pytest.raises(asyncio.CancelledError):
        asyncio.run(bot._update_loop())
    assert [call.args[0] for call in sleep.await_args_list] == [60, 5]
    assert "无效的更新列表" in caplog.text
    assert "收消息轮询恢复" not in caplog.text
    assert len(client.requests) == 3
    assert client.closed


@pytest.mark.parametrize(("response", "seconds", "failure_type"), [
    (httpx.Response(503, text="unavailable", headers={"Retry-After": "180"}), 180, "PollServiceUnavailable"),
    (httpx.Response(503, json={"ok": False}, headers={"Retry-After": "180"}), 180, "PollServiceUnavailable"),
    (httpx.Response(503, json={"ok": False, "error_code": 429, "parameters": {"retry_after": 240}},
                    headers={"Retry-After": "180"}), 240, "PollRateLimited"),
    (httpx.Response(503, text="unavailable"), 5, "RuntimeError"),
    (httpx.Response(503, text="unavailable", headers={"Retry-After": "nonsense"}), 5, "RuntimeError"),
    (httpx.Response(503, text="unavailable", headers={"Retry-After": "2"}), 5, "PollServiceUnavailable"),
    (httpx.Response(503, text="unavailable", headers={"Retry-After": "Thu, 24 Dec 2026 00:03:00 GMT"}),
     180, "PollServiceUnavailable"),
    (httpx.Response(502, text="bad gateway", headers={"Retry-After": "180"}), 5, "RuntimeError"),
])
def test_poll_service_unavailable_honors_retry_after_and_shutdown_stops_wait(
    tmp_path, monkeypatch, caplog, response, seconds, failure_type,
):
    from datetime import datetime, timezone

    from app.services import notify

    class FixedNow(datetime):
        @classmethod
        def now(cls, tz=None):
            assert tz is timezone.utc
            return cls(2026, 12, 24, tzinfo=tz)

    monkeypatch.setattr(notify, "datetime", FixedNow)
    bot, client = inbox_for(tmp_path, monkeypatch, lambda *_: response)
    sleep = AsyncMock(side_effect=asyncio.CancelledError)
    monkeypatch.setattr(asyncio, "sleep", sleep)
    with caplog.at_level("INFO", logger="telegram.bot"), pytest.raises(asyncio.CancelledError):
        asyncio.run(bot._update_loop())
    sleep.assert_awaited_once_with(seconds)
    assert len(client.requests) == 1
    assert client.closed
    assert f"收消息轮询失败：{failure_type}:" in caplog.text
    assert "收消息轮询恢复" not in caplog.text


def test_poll_service_unavailable_does_not_change_outbound_delivery_semantics():
    """A 503 on a mutating send remains uncertain, not safe to re-send."""
    from app.services.notify import NoticeUnconfirmed, _delivery_confirmed

    response = httpx.Response(503, text="unavailable", headers={"Retry-After": "180"})
    with pytest.raises(NoticeUnconfirmed) as caught:
        _delivery_confirmed(response)
    assert caught.value.retry_after == 180
