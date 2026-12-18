"""从一段消息补集：认出链接、只在选定的订阅里比对、确认之后落到哪里。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import json

import pytest

from app.config import AppConfig, AppPaths
from app.db import CloudDriveRepo, Database,  SubscriptionRepo
from app.domain import TaskState
from app.services.pipeline import PipelineEngine


SHARE = "https://115.com/s/swzpack?password=a1b2"
ED2K = (
    "ed2k://|file|凡人修仙传.S01E14.2160p.mp4|1234567890"
    "|ABCDEF0123456789ABCDEF0123456789|/"
)
MAGNET = (
    "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567"
    "&dn=%E5%87%A1%E4%BA%BA%E4%BF%AE%E4%BB%99%E4%BC%A0.S01E15.mp4"
)
MESSAGE = f"""凡人修仙传 第一季 全12集 4K 内嵌
{SHARE}
第14集补链 {ED2K}
第15集补链 {MAGNET}
"""


@pytest.fixture()
def engine(tmp_path):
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
    built = PipelineEngine(
        conn, SubscriptionRepo(conn), CloudDriveRepo(conn), config, None, SimpleNamespace(send=AsyncMock()),
    )
    built._default_drive = lambda: ({"id": "drive", "name": "115"}, None)
    from current_pipeline import configure_delivery
    configure_delivery(built, tmp_path)
    return built


def waiting(engine, *, sub_id, title, kind, season, tmdb, episodes=()):
    subscription = {
        "id": sub_id, "title": title, "original_title": title, "tmdb_id": tmdb,
        "season": season, "kind": kind, "enabled": True, "start_episode": 1,
        "category": "动漫" if kind == "tv" else "电影", "aliases": "",
        "first_air_date": "2020-07-25", "release_date": "2023-01-22",
    }
    SubscriptionRepo(engine.conn).add(subscription)
    for pair in (episodes or [(0, 0)]):
        task, _ = engine.store.create_task(subscription, pair[0], pair[1])
        engine.store.transition(task["id"], TaskState.SEARCHING, "search", "开始检索")
        engine.store.transition(
            task["id"], TaskState.WAITING_RESOURCE, "search", "没有找到资源",
        )
    return subscription


def series(engine, episodes=((1, 12), (1, 14), (1, 15))):
    return waiting(
        engine, sub_id="sub-tv", title="凡人修仙传", kind="tv", season=1,
        tmdb=111, episodes=episodes,
    )


def movie(engine):
    return waiting(
        engine, sub_id="sub-movie", title="流浪地球2", kind="movie", season=None,
        tmdb=222,
    )


def row_of(preview, transfer_type):
    return next(
        row for row in preview["rows"] if row["transferType"] == transfer_type
    )


def test_three_kinds_of_link_in_one_message_are_each_recognised(engine):
    show = series(engine)
    preview = engine.preview_message_links(MESSAGE, [show["id"]])

    assert [row["transferType"] for row in preview["rows"]] == [
        "share", "ed2k", "magnet",
    ]
    # 离线链接自己的文件名压过正文里的「全12集」：它只送来它点名的那一集。
    assert [
        (fill["season"], fill["episode"])
        for fill in row_of(preview, "ed2k")["matches"][0]["fills"]
    ] == [(1, 14)]
    assert row_of(preview, "magnet")["issue"] == "torrent_metadata_required"
    assert not row_of(preview, "magnet")["matches"]
    # 分享读不到目录之前说不清哪个文件是哪一集，所以整批缺口都摆出来，
    # 精确到集的活儿留给确认之后那次扫描。
    assert len(row_of(preview, "share")["matches"][0]["fills"]) == 3


def test_one_message_naming_two_works_reads_each_link_against_its_own_line(engine):
    show = series(engine)
    film = movie(engine)
    mixed = f"""{MESSAGE}另外 流浪地球2 2023 4K https://115.com/s/mvzabc
"""
    preview = engine.preview_message_links(mixed, [show["id"], film["id"]])
    by_url = {row["url"]: row for row in preview["rows"]}

    # 每条链接读它自己那一段，而不是共用整段消息的开头——否则最后这条会自称
    # 是《凡人修仙传》，电影那一部一个缺口都对不上。
    movie_share = by_url["https://115.com/s/mvzabc"]
    assert movie_share["structuredTitle"].endswith("流浪地球2")
    agreement = {
        match["title"]: match["titleAgrees"] for match in movie_share["matches"]
    }
    # 电影那一部认了它。剧集那一部也还摆着——一条分享读目录之前说不清里头是
    # 什么，而作用域是人指定的，所以标题对不上只挂提示，不替人否掉。
    assert agreement == {"流浪地球2": True, "凡人修仙传": False}

    # 而「第14集补链」这样的一行只说了第几集，作品名在上面那行——离线链接照样
    # 认得出是哪一部，不会平白挂一句「标题对不上」。
    offline = by_url[ED2K]
    assert offline["structuredTitle"] == "凡人修仙传 第一季"
    assert offline["matches"][0]["titleAgrees"] is True


def test_the_access_code_is_recognised_but_never_handed_back(engine):
    show = series(engine)
    preview = engine.preview_message_links(
        "凡人修仙传 第一季\n https://115.com/s/swzpack 访问码：9x8y", [show["id"]],
    )
    share = row_of(preview, "share")
    assert share["hasAccessCode"] is True
    assert "9x8y" not in share["url"]
    assert "password" not in share["url"]


def test_the_scope_has_to_be_named_by_a_person(engine):
    series(engine)
    with pytest.raises(ValueError):
        engine.preview_message_links(MESSAGE, [])
    with pytest.raises(ValueError):
        engine.preview_message_links(MESSAGE, ["   "])


def test_only_the_chosen_subscriptions_are_compared(engine):
    series(engine)
    other = waiting(
        engine, sub_id="sub-other", title="斗破苍穹", kind="tv", season=1,
        tmdb=333, episodes=((1, 14),),
    )
    preview = engine.preview_message_links(MESSAGE, [other["id"]])
    # 没选凡人修仙传，它的缺口就不该出现在任何一行里。
    assert all(
        match["subscriptionId"] == "sub-other"
        for row in preview["rows"] for match in row["matches"]
    )


def test_a_different_work_cannot_claim_an_episode_by_its_number(engine):
    other = waiting(
        engine, sub_id="sub-other", title="斗破苍穹", kind="tv", season=1,
        tmdb=333, episodes=((1, 14),),
    )
    preview = engine.preview_message_links(MESSAGE, [other["id"]])
    assert not row_of(preview, "ed2k")["matches"]
    assert row_of(preview, "ed2k")["state"] != "matched"


def test_a_movie_link_finds_the_movie_and_a_season_link_does_not(engine):
    film = movie(engine)
    preview = engine.preview_message_links(
        "流浪地球2 2023 4K\nhttps://115.com/s/mvzabc", [film["id"]],
    )
    assert [
        (fill["season"], fill["episode"])
        for fill in row_of(preview, "share")["matches"][0]["fills"]
    ] == [(0, 0)]

    # 同一部电影的订阅，遇到点名了季的链接：那不是它。
    season_link = engine.preview_message_links(MESSAGE, [film["id"]])
    assert all(row["state"] == "unmatched" for row in season_link["rows"])


def test_a_bare_link_still_fills_a_series(engine):
    """转发一条光秃秃的链接，是这个功能最常见的用法。

    剧集这条路上标题从来不是闸门：分享的真实内容只有读目录才知道，文件名的
    集号才说了算。要求消息里必须写作品名，等于把「在群里刷到就转给 Bot」这
    件事本身判死——而那正是它存在的理由。
    """

    show = series(engine)
    preview = engine.preview_message_links(
        "https://115.com/s/tvzabc?password=xbb0", [show["id"]],
    )
    row = row_of(preview, "share")
    assert row["state"] == "matched"
    assert [match["subscriptionId"] for match in row["matches"]] == [show["id"]]


def test_a_message_that_says_nothing_reports_no_title_at_all(engine):
    """「没说」和「说错了」是两件事，回给界面的字段要分得开。

    以前挑不出描述就把整段原文当标题回出去，于是一条裸链接的「作品名」是它
    自己——既对不上任何作品，又把带访问码的地址原样带了出去，而同一行代码正
    在用 normalize_share_url 把码摘掉。
    """

    show = series(engine)
    preview = engine.preview_message_links(
        "https://115.com/s/tvzabc?password=xbb0", [show["id"]],
    )
    row = row_of(preview, "share")
    assert row["structuredTitle"] == ""
    assert row["hasAccessCode"] is True
    assert "xbb0" not in json.dumps(preview, ensure_ascii=False)


def test_a_movie_does_not_swallow_a_link_that_names_another_work(engine):
    """电影这条路上，标题是闸门，不是提示。

    真出过一次：转发的消息里一条 115 分享，正文写的是别的作品，作用域里恰好
    有一部缺片的电影。预览把它算成「可补 1 集（名字对不上）」，确认之后电影
    +分享不走目录扫描，整包直接转存，里头那集《遮天》被改名成了这部电影的正
    式名字，Emby 照单全收。

    剧集那条路有目录扫描兜底——文件名的集号对不上就自动落空。电影一次外部核
    对都没有，所以名字必须在提交之前就说了算。
    """

    film = movie(engine)
    preview = engine.preview_message_links(
        "遮天 2023 全集\nhttps://115.com/s/mvzabc", [film["id"]],
    )
    assert [row["state"] for row in preview["rows"]] == ["unmatched"]
    assert row_of(preview, "share")["matches"] == []


def test_a_movie_needs_the_message_to_say_which_work_it_is(engine):
    """读不出名字也算对不上。

    「不知道这是什么」正是最该停下的时候：包里是什么文件，就会被改名成这部
    电影的正式名字。
    """

    film = movie(engine)
    preview = engine.preview_message_links("https://115.com/s/mvzabc", [film["id"]])
    assert [row["state"] for row in preview["rows"]] == ["unmatched"]


def test_a_movie_has_no_gap_once_its_task_left_waiting_resource(engine):
    film = movie(engine)
    task = engine.store.list_tasks(subscription_id=film["id"], limit=10)[0]
    engine.store.transition(task["id"], TaskState.CANCELLED, "search", "手动取消")
    assert engine.manual_movie_gap(film["id"]) is None
    # 剧集订阅问「电影缺口」得到的是 None，不是它那一堆分集。
    assert engine.manual_movie_gap(series(engine)["id"]) is None


def test_previewing_writes_nothing(engine):
    show = series(engine)
    counts = lambda: [  # noqa: E731
        engine.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        for table in ("resource_item", "resource_origin", "resource_candidate",
                      "transfer_job", "job_run")
    ]
    before = counts()
    engine.preview_message_links(MESSAGE, [show["id"]])
    assert counts() == before


def test_confirming_an_offline_link_forces_it_onto_the_chosen_episode(engine):
    show = series(engine)
    preview = engine.preview_message_links(MESSAGE, [show["id"]])
    row = row_of(preview, "ed2k")
    fill = row["matches"][0]["fills"][0]

    result = engine.commit_message_links(MESSAGE, [{
        "url": row["url"], "subscriptionId": show["id"], "taskIds": [fill["taskId"]],
    }])
    assert result["attachedTaskCount"] == 1
    assert result["scanJobs"] == []

    task = engine.store.get_task(fill["taskId"])
    assert task["state"] == TaskState.PENDING_TRANSFER.value
    assert task["forced_candidate_id"]
    candidate = engine.conn.execute(
        "SELECT url, source FROM resource_candidate WHERE id = ?",
        (task["forced_candidate_id"],),
    ).fetchone()
    assert candidate["url"] == ED2K
    assert candidate["source"] == "人工链接"
    assert engine.conn.execute("SELECT task_id FROM episode_manual_source_scope").fetchone()[0] == task["id"]


def test_a_share_bound_for_a_series_is_handed_to_the_scan(engine):
    show = series(engine)
    enqueued = []
    engine.job_center = SimpleNamespace(
        enqueue_share_scan=lambda subscription_id, url, source: (
            enqueued.append((subscription_id, url, source))
            or {"jobId": "job-1", "state": "queued", "deduplicated": False}
        ),
    )
    preview = engine.preview_message_links(MESSAGE, [show["id"]])
    result = engine.commit_message_links(MESSAGE, [{
        "url": row_of(preview, "share")["url"], "subscriptionId": show["id"],
        "taskIds": [],
    }])
    assert result["scanJobs"] == [
        {"subscriptionId": show["id"], "title": "凡人修仙传", "jobId": "job-1"},
    ]
    assert result["attachedTaskCount"] == 0
    # 访问码从正文里补回链接上，扫描才读得开这个分享。
    assert enqueued[0][1] == SHARE


def test_a_movie_share_is_taken_whole_instead_of_scanned(engine):
    film = movie(engine)
    text = "流浪地球2 2023 4K\nhttps://115.com/s/mvzabc 访问码：9x8y"
    preview = engine.preview_message_links(text, [film["id"]])
    fill = row_of(preview, "share")["matches"][0]["fills"][0]

    result = engine.commit_message_links(text, [{
        "url": row_of(preview, "share")["url"], "subscriptionId": film["id"],
        "taskIds": [fill["taskId"]],
    }])
    assert result["scanJobs"] == []
    task = engine.store.get_task(fill["taskId"])
    candidate = engine.conn.execute(
        "SELECT url FROM resource_candidate WHERE id = ?",
        (task["forced_candidate_id"],),
    ).fetchone()
    assert "password=9x8y" in candidate["url"]


def test_a_link_that_did_not_come_from_this_message_is_refused(engine):
    show = series(engine)
    with pytest.raises(ValueError):
        engine.commit_message_links(MESSAGE, [{
            "url": "https://115.com/s/somewhere-else",
            "subscriptionId": show["id"], "taskIds": ["task-1"],
        }])


def test_an_episode_that_left_waiting_resource_cannot_be_confirmed(engine):
    show = series(engine)
    preview = engine.preview_message_links(MESSAGE, [show["id"]])
    row = row_of(preview, "ed2k")
    fill = row["matches"][0]["fills"][0]
    engine.store.transition(fill["taskId"], TaskState.CANCELLED, "search", "手动取消")
    with pytest.raises(ValueError):
        engine.commit_message_links(MESSAGE, [{
            "url": row["url"], "subscriptionId": show["id"],
            "taskIds": [fill["taskId"]],
        }])


def test_a_link_the_catalog_already_holds_is_flagged_before_the_scan(engine):
    """扫一遍已收录的分享只会白花 115 的限速预算。

    `walk_share` 每秒只发一个请求，一个深包要花掉账号几分钟的额度。预览本来
    只问「能不能补这一部」，从不问「这条是不是早就收录了」——而那正是转发来的
    消息最常见的形状：它来自一个已经在索引的频道。
    """

    from app.resource_catalog import ResourceCatalog

    show = series(engine)
    # 入库时带着访问码，消息里贴的那一版也带码但写法不同——认的是分享的身份，
    # 不是这一串字符。
    ResourceCatalog(engine.conn).ingest(
        "telegram", "凡人修仙传 第一季 全12集",
        "https://115.com/s/swzpack", access_code="a1b2",
        source_key="tg:1", source_name="某频道",
    )

    preview = engine.preview_message_links(MESSAGE, [show["id"]])
    share = row_of(preview, "share")
    assert share["knownResource"]["title"] == "凡人修仙传 第一季 全12集"
    assert share["knownResource"]["firstSeenAt"]
    # 离线链接这次没入过库，不该跟着被标成已有。
    assert row_of(preview, "ed2k")["knownResource"] is None
    assert row_of(preview, "magnet")["knownResource"] is None


def test_a_share_the_catalog_has_never_seen_is_not_flagged(engine):
    show = series(engine)
    preview = engine.preview_message_links(MESSAGE, [show["id"]])
    assert row_of(preview, "share")["knownResource"] is None


def test_grouped_authorization_revalidates_link_coverage_for_exact_gap(engine):
    show = series(engine)
    preview = engine.preview_message_links(MESSAGE, [show["id"]])
    link = row_of(preview, "ed2k")
    another = row_of(preview, "share")["matches"][0]["fills"][0]["taskId"]
    with pytest.raises(ValueError, match="不覆盖指定缺口"):
        engine.commit_message_links(MESSAGE, [{
            "url": link["url"], "subscriptionId": show["id"], "taskIds": [another],
            "action": "offline_download",
        }])
    assert engine.store.get_task(another)["state"] == TaskState.WAITING_RESOURCE.value
    assert not engine.conn.execute("SELECT 1 FROM transfer_job").fetchone()
    target = link["matches"][0]["fills"][0]["taskId"]
    result = engine.commit_message_links(MESSAGE, [{
        "url": link["url"], "subscriptionId": show["id"], "taskIds": [target],
        "action": "offline_download",
    }])
    assert result["attachedTasks"] == [{"taskId": target, "subscriptionId": show["id"]}]
    assert result["scanJobs"] == []
    assert engine.store.get_task(another)["state"] == TaskState.WAITING_RESOURCE.value


def _pioneer_torrent(leaf="Pioneer.One.S01E06.Xvid-VODO.avi", *, single=False, root="Pioneer.One.S01E06.Xvid-VODO"):
    from test_torrent_manifest import _args, _info
    stem, ext = leaf.rsplit(".", 1)
    sample = stem.replace("Xvid-VODO", "Xvid.Sample-VODO") if "Xvid-VODO" in stem else stem + ".Sample"
    info = _info(None if single else [
        (leaf, 346630728), (f"Sample/{sample}.{ext}", 8097330),
        ("Support.Pioneer.One!.URL", 65), ("vodo.nfo", 5842),
    ])
    info[b"name"] = (leaf if single else root).encode()
    url, data = _args(info)
    return url + "&dn=" + (leaf if single else root), data


def pioneer(engine):
    return waiting(engine, sub_id="pioneer-tv", title="Pioneer One", kind="tv", season=1,
                   tmdb=33050, episodes=[(1,6)])


def test_verified_directory_magnet_requires_manifest_not_mutable_display_name(engine):
    import asyncio
    show=pioneer(engine);url, data=_pioneer_torrent()
    for link in (url,url.split("&dn=")[0],url+".avi"):
        row=engine.preview_message_links(link,[show["id"]])["rows"][0]
        assert row["issue"]=="torrent_metadata_required" and not row["matches"]
        for action in ({},{"action":"offline_download"}):
            with pytest.raises(ValueError,match="种子文件"):
                engine.commit_message_links(link,[{"url":link,"subscriptionId":show["id"],"taskIds":["legacy"],**action}])
    for wrong_url,wrong_data in [
        (url.replace(url.split(":")[-1].split("&")[0], "0"*40),data),
        (url+"\nhttps://115.com/s/xyz",data), (url,"bad base64"),
    ]:
        with pytest.raises(ValueError):
            asyncio.run(engine.preview_message_links_async(wrong_url,[show["id"]],torrent_metadata=wrong_data))
    assert not engine.conn.execute("SELECT 1 FROM resource_candidate").fetchone()


@pytest.mark.parametrize("leaf,root", [
    ("Other.Show.S01E06.avi","Pioneer.One.S01E06.Xvid-VODO"),
    ("Pioneer.One.Orbital.S01E06.avi","Pioneer.One.Orbital.S01E06"),
    ("Pioneer.One.S01E06.avi","Pioneer.One.Orbital.S01E06"),
    ("Pioneer.One.S01E05.avi","Pioneer.One.S01E05.Xvid-VODO"),
    ("Pioneer.One.S01E06.avi","Pioneer.One.S01E05.Xvid-VODO"),
    ("Pioneer.One.S01E06.avi","Other.Show.S01E06.Xvid-VODO"),
    ("Pioneer.One.S01E05E06.avi","Pioneer.One.S01E06.Xvid-VODO"),
])
def test_verified_main_must_match_work_episode_and_consistent_folder(engine,leaf,root):
    import asyncio
    show=pioneer(engine);url,data=_pioneer_torrent(leaf,root=root)
    result=asyncio.run(engine.preview_message_links_async(url,[show["id"]],torrent_metadata=data))
    row=result["rows"][0]
    assert row["issue"]=="torrent_no_matching_gap" and not row["matches"]


@pytest.mark.parametrize("single",[False,True])
def test_verified_single_episode_acquisition_is_explicit_idempotent_and_not_delivery(engine,single):
    import asyncio
    from uuid import uuid4
    show=pioneer(engine);url,data=_pioneer_torrent(single=single)
    row=asyncio.run(engine.preview_message_links_async(url,[show["id"]],torrent_metadata=data))["rows"][0]
    scope=row["torrentScope"]
    assert scope["fileCount"]==(1 if single else 4)
    assert scope["totalBytes"]==(500000 if single else 354733965)
    assert scope["mainPath"].endswith("Pioneer.One.S01E06.Xvid-VODO.avi")
    fill,=row["matches"][0]["fills"]
    assert fill["season"]==1 and fill["episode"]==6
    assert not engine.conn.execute("SELECT 1 FROM resource_candidate").fetchone()
    choice={"url":url,"subscriptionId":show["id"],"taskIds":[fill["taskId"]],
            "action":"offline_download","torrentFingerprint":scope["fingerprint"]}
    operation=str(uuid4())
    for kwargs, selection in [
        ({"operation_id":operation},choice),({"torrent_metadata":data},choice),
        ({"operation_id":operation,"torrent_metadata":data},dict(choice,torrentFingerprint="a"*64)),
        ({"operation_id":operation,"torrent_metadata":data},dict(choice,taskIds=["unrelated"])),
    ]:
        with pytest.raises(ValueError):
            asyncio.run(engine.commit_message_links_async(url,[selection],**kwargs))
    assert not engine.conn.execute("SELECT 1 FROM resource_candidate").fetchone()
    def commit():
        return asyncio.run(engine.commit_message_links_async(url,[choice],operation_id=operation,torrent_metadata=data))
    result=commit()
    assert result==commit() and result["attachedTaskCount"]==1
    assert engine.store.get_task(fill["taskId"])["state"]==TaskState.PENDING_TRANSFER.value
    assert engine.conn.execute("SELECT COUNT(*) FROM resource_candidate").fetchone()[0]==1
    assert engine.conn.execute("SELECT url FROM resource_candidate").fetchone()[0]==url
    assert not engine.conn.execute("SELECT 1 FROM transfer_job").fetchone()


def test_http_attachment_contract_for_same_episode_and_safe_operation_readback(engine):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from uuid import uuid4
    from app.routes.message import create_router
    app=FastAPI(); app.include_router(create_router(SimpleNamespace(api_pipeline=engine)),prefix="/api/v1")
    show=pioneer(engine);url,data=_pioneer_torrent()
    with TestClient(app) as client:
        preview={"text":url,"subscriptionIds":[show["id"]]}
        assert client.post("/api/v1/message/preview",json=preview).json()["rows"][0]["issue"]=="torrent_metadata_required"
        row=client.post("/api/v1/message/preview",json={**preview,"torrentMetadata":data}).json()["rows"][0]
        target=row["matches"][0]["fills"][0]["taskId"]
        selected={"taskIds":[target],"url":url,"subscriptionId":show["id"],"action":"offline_download",
                  "torrentFingerprint":row["torrentScope"]["fingerprint"]}
        body={"text":url,"torrentMetadata":data,"selections":[selected]}
        assert client.post("/api/v1/message/commit",json=body).status_code==400
        op=str(uuid4());body["operationId"]=op
        result=client.post("/api/v1/message/commit",json=body)
        assert result.status_code==200 and result.json()["attachedTaskCount"]==1
        assert client.get("/api/v1/message/operations/"+op).json()==result.json()
        assert client.post("/api/v1/message/commit",json=body).json()==result.json()
        assert client.post("/api/v1/message/preview",json={**preview,"torrentMetadata":"0"*349529}).status_code==422
        assert not engine.conn.execute("SELECT 1 FROM transfer_job").fetchone()


def test_archive_http_only_exact_preview_and_separate_idempotent_confirmation(engine, monkeypatch):
    from uuid import uuid4
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.routes import message
    from app.application import message_commands

    show = pioneer(engine)
    url, data = _pioneer_torrent()
    live = [True]
    lookups = []

    async def lookup(subscription_id, magnet):
        lookups.append((subscription_id, magnet))
        return {"sourceHost": "archive.example", "torrentMetadata": data}

    def current(subscription_id, magnet):
        assert (subscription_id, magnet) == (show["id"], url)
        return data if live[0] else None
    monkeypatch.setattr(message, "lookup_registered_torrent", lookup)
    monkeypatch.setattr(message_commands, "registered_torrent_cached", current)
    app = FastAPI()
    app.include_router(message.create_router(SimpleNamespace(api_pipeline=engine)))
    with TestClient(app) as client:
        body = {"text": url, "subscriptionIds": [show["id"]]}
        assert "archiveProof" not in client.post("/message/preview", json={**body, "torrentMetadata": data}).json()
        assert "archiveProof" not in client.post("/message/preview", json={**body, "subscriptionIds": [show["id"]]*2}).json()
        assert "archiveProof" not in client.post("/message/preview", json={**body, "text": url+"\nhttps://115.com/s/other"}).json()
        assert lookups == []
        preview = client.post("/message/preview", json=body).json()
        assert preview["archiveProof"] == {"sourceHost": "archive.example"}
        assert data not in str(preview) and lookups == [(show["id"], url)]
        row, = preview["rows"]
        match, = row["matches"]
        fill, = match["fills"]
        assert (fill["season"], fill["episode"], row["torrentScope"]["fileCount"]) == (1, 6, 4)
        choice = {"url": url, "subscriptionId": show["id"], "taskIds": [fill["taskId"]],
                  "torrentFingerprint": row["torrentScope"]["fingerprint"], "action": "offline_download"}
        commit = {"text": url, "operationId": str(uuid4()), "registeredArchive": True, "selections": [choice]}
        assert client.post("/message/commit", json={**commit, "torrentMetadata": data}).status_code == 400
        assert client.post("/message/commit", json={**commit, "selections": [choice, choice]}).status_code == 400
        live[0] = False
        assert client.post("/message/commit", json=commit).status_code == 410
        assert not engine.conn.execute("SELECT 1 FROM resource_candidate").fetchone()
        live[0] = True
        first = client.post("/message/commit", json=commit)
        assert first.status_code == 200 and first.json()["attachedTaskCount"] == 1
        live[0] = False
        assert client.get("/message/operations/"+commit["operationId"]).json() == first.json()
        assert client.post("/message/commit", json=commit).json() == first.json()
        assert len(lookups) == 1
        assert engine.conn.execute("SELECT COUNT(*) FROM resource_candidate").fetchone()[0] == 1
        assert not engine.conn.execute("SELECT 1 FROM transfer_job").fetchone()
