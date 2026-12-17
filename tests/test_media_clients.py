import asyncio
import re
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.config import CredentialStore
from app.services.notify import NoticeRetry, NotifyRouter, format_ingest_batch
from app.services.organizer import AutoOrganizer, MediaNaming, decision_lines
from app.services.pan115 import CloudFile
from app.services.tmdb import TMDBClient, TMDBSearchUnavailable


class FakeAsyncClient:
    def __init__(self, handler):
        self.handler = handler
        self.requests = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def get(self, url, **kwargs):
        self.requests.append(("GET", url, kwargs))
        return self.handler("GET", url, kwargs)

    async def post(self, url, **kwargs):
        self.requests.append(("POST", url, kwargs))
        return self.handler("POST", url, kwargs)


def response(status=200, payload=None, content=b"", headers=None):
    request = httpx.Request("GET", "http://test.invalid")
    return httpx.Response(
        status,
        json=payload,
        content=None if payload is not None else content,
        headers=headers,
        request=request,
    )




def test_tmdb_full_client_surface_and_caching(monkeypatch):
    future = (date.today() + timedelta(days=5)).isoformat()
    past = (date.today() - timedelta(days=5)).isoformat()

    def handler(_method, url, _kwargs):
        if url.endswith("/search/movie"):
            return response(payload={"results": [{
                "id": 1, "title": "电影", "original_title": "Movie",
                "release_date": "2025-02-03", "poster_path": "/p.jpg",
                "origin_country": ["CN"], "original_language": "zh",
            }]})
        if url.endswith("/search/tv"):
            return response(payload={"results": [{
                "id": 2, "name": "剧集", "original_name": "Series",
                "first_air_date": "2024-01-02", "origin_country": ["CN"],
                "original_language": "zh",
            }]})
        if url.endswith("/tv/2"):
            return response(payload={
                "seasons": [{"season_number": 1, "episode_count": 10}],
                "last_episode_to_air": {
                    "season_number": 1, "episode_number": 3,
                    "name": "第三集", "air_date": past,
                },
                "next_episode_to_air": {
                    "season_number": 1, "episode_number": 4,
                    "name": "第四集", "air_date": future,
                },
                "status": "Returning Series", "poster_path": "/tv.jpg",
                "overview": "剧集简介", "first_air_date": "2024-01-02",
            })
        if url.endswith("/tv/2/season/1"):
            return response(payload={"episodes": [
                {"season_number": 1, "episode_number": 1, "name": "已播", "air_date": past},
                {"season_number": 1, "episode_number": 2, "name": "待播", "air_date": future},
                {"season_number": 1, "episode_number": 0, "name": "无效", "air_date": "bad"},
            ]})
        if url.endswith("/movie/1"):
            return response(payload={
                "id": 1, "title": "电影", "original_title": "Movie",
                "overview": "简介", "poster_path": "/p", "backdrop_path": "/b",
                "release_date": "2025-02-03", "status": "Released",
                "genres": [{"name": "剧情"}, {}],
            })
        if url.endswith("/configuration"):
            return response()
        raise AssertionError(url)

    client = TMDBClient("key")
    monkeypatch.setattr(client, "_httpx_client", lambda: FakeAsyncClient(handler))
    movie = asyncio.run(client.search_movie("电影", 2025))[0]
    tv = asyncio.run(client.search_tv("剧集", 2024))[0]
    assert movie.to_dict()["year"] == 2025
    assert tv.to_dict()["firstAirDate"] == "2024-01-02"
    details = asyncio.run(client.tv_show_details(2))
    assert details.expected_episodes == {1: 10}
    assert details.next_aired_episode == 4
    assert asyncio.run(client.tv_show_details(2)) is details
    episodes = asyncio.run(client.season_episodes(2, 1))
    assert [(item["episode"], item["aired"]) for item in episodes] == [(1, True), (2, False)]
    media = asyncio.run(client.media_details("movie", 1))
    assert media["genres"] == ["剧情"] and media["mediaType"] == "movie"
    assert asyncio.run(client.ping()) is True

    broken = TMDBClient("bad")
    monkeypatch.setattr(
        broken,
        "_httpx_client",
        lambda: FakeAsyncClient(lambda *_: (_ for _ in ()).throw(RuntimeError("offline"))),
    )
    assert asyncio.run(broken.search_movie("x")) == []
    assert asyncio.run(broken.search_tv("x")) == []
    for search in (broken.search_tv, broken.search_movie):
        with pytest.raises(TMDBSearchUnavailable):
            asyncio.run(search("x", strict=True))
    monkeypatch.setattr(broken, "_httpx_client", lambda: FakeAsyncClient(lambda *_: response(payload={"results": []})))
    assert asyncio.run(broken.search_tv("x", strict=True)) == []
    assert asyncio.run(broken.search_movie("x", strict=True)) == []
    monkeypatch.setattr(broken, "_httpx_client", lambda: FakeAsyncClient(lambda *_: response(503)))
    assert asyncio.run(broken.ping()) is False
    failed = asyncio.run(broken.tv_show_details(404))
    assert failed.expected_episodes == {}
    assert asyncio.run(broken.tv_show_details(404)) is failed




def test_organizing_an_already_organized_name_is_idempotent():
    """A retried task re-enters整理 with the name整理 itself produced.

    Those names read "...H.265.60fps...", and the frame-rate pattern used to
    match from the codec number, turning 60fps into 265.60fps and moving the
    file to a name nothing else referred to.  The 25.001fps case is the reason
    the decimal part has to stay: it is a real frame rate, not a codec.
    """
    for name in (
        "九门.2026.S01E11.第11集.2160p.HDR.H.265.60fps.DTS 5.1.mkv",
        "凡人修仙传.2020.S01E99.第99集.2160p.SDR.H.264.25.001fps.AAC 2.0.mkv",
    ):
        task = {"title": name.split(".")[0], "media_kind": "tv", "season": 1,
                "episode": int(re.search(r"E(\d+)", name).group(1)), "tmdb_id": 1}
        built = MediaNaming.build(
            CloudFile("f1", name, f"/Media/x/{name}", 10, False), task, "剧集", "/Media",
            {"title": task["title"], "first_air_date": f"{name.split('.')[1]}-01-01",
             "tmdb_id": 1},
        )
        assert built["fileName"] == name



def test_a_frame_rate_after_a_source_tag_keeps_its_place_in_the_name():
    """"WEB-DL.25fps" 里的 25 前面是一个字母加一个点——和 "H.264" 同形。

    挡编解码器号的办法本来是「字母 + 点」的反向断言，代价是这种名字的帧率
    整个被丢掉，改完名就少了一项本来写得出来的信息。
    """
    name = "沧元图.S01E01.2160p.SDR.H.265.WEB-DL.25fps.AAC 2.0.mkv"
    built = MediaNaming.build(
        CloudFile("f1", name, f"/incoming/{name}", 10, False),
        {"title": "沧元图", "media_kind": "tv", "season": 1, "episode": 1,
         "tmdb_id": 2},
        "剧集", "/Media",
        {"title": "沧元图", "first_air_date": "2023-01-01", "tmdb_id": 2},
    )
    assert built["fileName"] == (
        "沧元图.2023.S01E01.第1集.2160p.SDR.H.265.25fps.AAC 2.0.mkv"
    )


def _dedupe_drive(existing):
    return SimpleNamespace(
        ensure_dir_id=AsyncMock(return_value="target-cid"),
        get_dir_id=AsyncMock(return_value="target-cid"),
        list=AsyncMock(return_value=existing),
        delete_file_id=AsyncMock(),
        rename_file=AsyncMock(),
        move_file_id=AsyncMock(),
        invalidate_directory_cache=lambda _cid: None,
        invalidate_directory_path_cache=lambda _path: None,
    )


def _dedupe_organize(drive, incoming, rule="quality", dry_run=False):
    return asyncio.run(AutoOrganizer().organize_task_file(
        drive,
        incoming,
        {"title": "凡人修仙传", "media_kind": "tv", "season": 1, "episode": 187, "tmdb_id": 106449},
        "动漫",
        "/Media",
        {"first_air_date": "2020-07-25", "tmdb_id": 106449},
        rule=rule,
        dry_run=dry_run,
    ))


def _library_copy(tokens, size, name=None):
    name = name or f"凡人修仙传.2020.S01E187.第187集.{tokens}.mkv"
    return CloudFile("old", name, f"{SEASON_DIR}/{name}", size, False, pickcode="pc-old")


SEASON_DIR = "/Media/动漫/凡人修仙传 (2020) {tmdb-106449}/Season 1"


@pytest.mark.parametrize("rule",["quality","size"])
@pytest.mark.parametrize("preview",[True,False])
@pytest.mark.parametrize("size",[0,100,200,300])
def test_fill_never_removes_a_rival_or_an_incoming_file(rule,preview,size):
    drive=_dedupe_drive([_library_copy("1080p.SDR",200)])
    incoming=CloudFile("new","raw.S01E187.2160p.HDR.mkv","/incoming/raw.S01E187.2160p.HDR.mkv",size,False)
    with pytest.raises(FileExistsError,match="洗版"):
        _dedupe_organize(drive,incoming,rule=rule,dry_run=preview)
    drive.delete_file_id.assert_not_awaited()
    drive.rename_file.assert_not_awaited()
    drive.move_file_id.assert_not_awaited()
    if preview:
        drive.ensure_dir_id.assert_not_awaited()


def test_a_file_with_no_rival_leaves_no_decision_to_explain():
    """没有比较就没有删除，也就没有什么要交代的。"""
    drive = _dedupe_drive([])
    result = _dedupe_organize(
        drive, CloudFile("new", "raw.S01E187.mp4", "/MediaTemp/raw.S01E187.mp4", 2_000, False)
    )
    assert result["decision"] is None
    assert decision_lines(result["decision"]) == []



def test_a_dry_run_on_a_library_folder_that_does_not_exist_yet_creates_nothing():
    """目录不存在本身就是答案：库里没有这一集。

    ensure_dir_id 遇到 FileNotFoundError 会把整条路径建出来——预演走
    get_dir_id，让那个异常留在原地。
    """
    drive = _dedupe_drive([])
    drive.get_dir_id = AsyncMock(side_effect=FileNotFoundError("目录不存在"))
    planned = _dedupe_organize(
        drive,
        CloudFile("new", "raw.S01E187.mp4", "/MediaTemp/raw.S01E187.mp4", 2_000, False),
        dry_run=True,
    )

    assert planned["decision"] is None and planned["removed"] == []
    assert planned["cloudPath"].endswith("/Season 1/凡人修仙传.2020.S01E187.第187集.mp4")
    drive.ensure_dir_id.assert_not_awaited()
    # 目录都没有，就没有什么可列的。
    drive.list.assert_not_awaited()


def test_a_different_episode_in_the_same_season_is_never_a_rival():
    other = CloudFile(
        "other", "凡人修仙传.2020.S01E186.第186集.2160p.SDR.H.264.25fps.AAC 2.0.mkv",
        f"{SEASON_DIR}/凡人修仙传.2020.S01E186.第186集.2160p.SDR.H.264.25fps.AAC 2.0.mkv",
        9_000, False,
    )
    drive = _dedupe_drive([other])
    result = _dedupe_organize(
        drive, CloudFile("new", "raw.S01E187.mp4", "/MediaTemp/raw.S01E187.mp4", 10, False)
    )
    drive.delete_file_id.assert_not_awaited()
    drive.move_file_id.assert_awaited_once()
    assert result["removed"] == []


def test_a_missing_incoming_size_refuses_to_delete_anything():
    """A deletion is only ever justified by a comparison that actually happened."""
    old = CloudFile(
        "old", "凡人修仙传.2020.S01E187.第187集.2160p.mkv",
        f"{SEASON_DIR}/凡人修仙传.2020.S01E187.第187集.2160p.mkv", 2_000, False,
    )
    drive = _dedupe_drive([old])
    drive.list = AsyncMock(side_effect=[[old], []])
    try:
        _dedupe_organize(
            drive, CloudFile("new", "raw.S01E187.mp4", "/MediaTemp/raw.S01E187.mp4", 0, False)
        )
    except FileExistsError as exc:
        assert "洗版" in str(exc)
    else:
        raise AssertionError("体积未知时不该继续整理")
    drive.delete_file_id.assert_not_awaited()


def test_movie_extras_are_not_treated_as_a_second_copy_of_the_feature():
    trailer = CloudFile(
        "t1", "测试电影.2024-trailer.mp4",
        "/Media/电影/测试电影 (2024) {tmdb-123456}/测试电影.2024-trailer.mp4", 50_000, False,
    )
    drive = _dedupe_drive([trailer])
    result = asyncio.run(AutoOrganizer().organize_task_file(
        drive,
        CloudFile("m1", "电影.2160p.HEVC.AAC 5.1.mkv", "/MediaTemp/movie.mkv", 10, False),
        {"title": "测试电影", "media_kind": "movie", "tmdb_id": 123456},
        "电影",
        "/Media",
        {"release_date": "2024-06-01", "tmdb_id": 123456},
    ))
    drive.delete_file_id.assert_not_awaited()
    assert result["removed"] == []
    drive.move_file_id.assert_awaited_once()


@pytest.mark.parametrize("old,new,axis",[
    ("1080p","2160p","分辨率"),("SDR","HDR","动态范围"),
    ("8bit","10bit","位深"),("2160p","2160p","体积"),("SDR","DoVi","动态范围"),
])
def test_candidate_sorting_cannot_authorize_any_file_operation(old,new,axis):
    from app.services.organizer import _verdict
    assert _verdict("quality",(new+".mkv",200),(old+".mkv",100))==(True,axis)
    assert _verdict("size",(new+".mkv",100),(old+".mkv",200))==(False,"体积")


def test_one_message_per_work_says_which_episodes_landed():
    """整包入库那天，九门在一分钟里推了 16 条，每条只差两个数字。

    这三种形状都是生产库里真出现过的：一段连续的、补集打出来的洞
    （186 和 188，中间那集不在这一批里），以及跨两季的一批——季与季之间
    写成一个区间毫无意义，所以一季一行。
    """

    assert format_ingest_batch([
        {"title": "将夜", "media_kind": "tv", "season": 1, "episode": episode}
        for episode in range(1, 7)
    ]) == "🎬 将夜 · 入库 6 集\nS01E01–E06\n历史入库记录"

    assert format_ingest_batch([
        {"title": "凡人修仙传", "media_kind": "tv", "season": 1, "episode": episode}
        for episode in (186, 188)
    ]) == "🎬 凡人修仙传 · 入库 2 集\nS01E186、S01E188\n历史入库记录"

    assert format_ingest_batch([
        {"title": "九门", "media_kind": "tv", "season": season, "episode": episode}
        for season in (1, 2) for episode in (5, 6, 7, 8, 10, 21, 23)
    ]) == (
        "🎬 九门 · 入库 14 集\n"
        "S01E05–E08、S01E10、S01E21、S01E23\n"
        "S02E05–E08、S02E10、S02E21、S02E23\n"
        "历史入库记录"
    )

    # 电影没有集号，那一行就不该出现。
    assert format_ingest_batch([
        {"title": "流浪地球2", "media_kind": "movie", "season": 0, "episode": 0},
    ]) == "🎬 流浪地球2 · 已入库\n历史入库记录"

    assert format_ingest_batch([]) == ""


def test_a_wall_of_episode_codes_is_folded_and_the_caption_stays_sendable():
    """Telegram 一条 caption 超过 1024 字符就整条拒收。

    宁可让集号列表少一截，也不能因为它把整条通知弄丢。
    """

    scattered = format_ingest_batch([
        {"title": "长剧", "media_kind": "tv", "season": 1, "episode": episode}
        for episode in range(1, 200, 2)
    ])
    assert scattered.startswith("🎬 长剧 · 入库 100 集\n")
    assert "S01E01、S01E03、S01E05、S01E07、S01E09、S01E11、S01E13、S01E15、等 92 集" in scattered
    assert len(scattered) < 1024

    flooded = format_ingest_batch([
        {"title": "长" * 1000, "media_kind": "tv", "season": 1, "episode": 1},
    ])
    assert len(flooded) == 900


def test_the_poster_rides_along_but_never_takes_the_notice_down_with_it(monkeypatch):
    """海报是锦上添花：图挂了要退回纯文本，不能连通知一起丢。"""

    CredentialStore.save({
        "telegram.bot.token": "bot-token",
        "telegram.bot.chat.default": "chat-id",
    })
    notifier = NotifyRouter()

    posted = FakeAsyncClient(lambda *_: response(payload={"ok": True}))
    monkeypatch.setattr(notifier, "_httpx_client", lambda: posted)
    asyncio.run(notifier.send("已入库", photo="https://image.tmdb.org/t/p/w342/a.jpg"))
    assert len(posted.requests) == 1
    assert posted.requests[0][1].endswith("/sendPhoto")
    assert posted.requests[0][2]["json"]["caption"] == "已入库"
    # 去掉 parse_mode 之后，标题里的下划线和星号不会再把整条请求打成 400。
    assert "parse_mode" not in posted.requests[0][2]["json"]

    refused = FakeAsyncClient(
        lambda _method, url, _kwargs: response(400, {"description": "Bad Request: failed to get HTTP URL content"})
        if "sendPhoto" in url else response(payload={"ok": True})
    )
    monkeypatch.setattr(notifier, "_httpx_client", lambda: refused)
    asyncio.run(notifier.send("已入库", photo="https://image.tmdb.org/t/p/w342/gone.jpg"))
    assert [url.rsplit("/", 1)[-1] for _m, url, _k in refused.requests] == [
        "sendPhoto", "sendMessage",
    ]
    assert refused.requests[1][2]["json"]["text"] == "已入库"
    limited = FakeAsyncClient(lambda *_: response(429, payload={"parameters": {"retry_after": 93}}))
    monkeypatch.setattr(notifier, "_httpx_client", lambda: limited)
    with pytest.raises(NoticeRetry) as error:
        asyncio.run(notifier.send("已入库", photo="https://example.invalid/poster.jpg"))
    assert error.value.seconds == 93
    assert len(limited.requests) == 1
    from datetime import datetime, timezone
    from email.utils import format_datetime

    deadline = format_datetime(datetime.now(timezone.utc) + timedelta(minutes=5), usegmt=True)
    dated = FakeAsyncClient(lambda *_: response(429, headers={"Retry-After": deadline}))
    monkeypatch.setattr(notifier, "_httpx_client", lambda: dated)
    with pytest.raises(NoticeRetry) as error:
        asyncio.run(notifier.send("已入库"))
    assert 295 <= error.value.seconds <= 300
    CredentialStore.save({})


def test_moving_a_file_in_does_not_forget_where_the_target_folder_is():
    """把文件搬进一个目录，改不了这个目录自己的 cid。

    整理的每一集开头都要 ensure_dir_id(target_folder) 拿目标目录的 cid。上一集
    收尾时连着路径缓存一起丢掉，下一集这一步必然落空——一次 115 读，1 秒，
    一整季 157 集就是两分半，全花在重新问同一个答案上。

    目录清单（``list:{cid}:{offset}``）该丢，而且必须丢：下一集要靠它看目标
    文件名有没有被占。丢的是清单，不是这个目录在哪。
    """

    from app.services.pan115 import Pan115Client

    client = Pan115Client("drive-dir-id-keep", "115", {"cookie": "UID=test"})
    target_folder = "/Media/剧集/测试剧 (2024) {tmdb-777}/Season 1"
    client.guard.cache[f"dir-id:{target_folder}"] = (float("inf"), "target-cid")
    client.guard.cache["list:target-cid:0"] = (float("inf"), [])

    client.ensure_dir_id = AsyncMock(return_value="target-cid")
    client.list = AsyncMock(side_effect=AssertionError('must use freshly bound CID'))
    client.list_bound_directory = AsyncMock(return_value=[])
    client.rename_file = AsyncMock()
    client.move_file_id = AsyncMock()

    asyncio.run(AutoOrganizer().organize_task_file(
        client,
        CloudFile("f1", "raw.mkv", "/incoming/raw.mkv", 10, False),
        {"title": "测试剧", "media_kind": "tv", "season": 1, "episode": 1,
         "tmdb_id": 777},
        "剧集",
        "/Media",
        {"release_date": "2024-01-01", "tmdb_id": 777},
    ))

    assert client.list_bound_directory.await_count == 2
    assert all(call.args == (target_folder, 'target-cid') and call.kwargs == {'max_items': 20001}
               for call in client.list_bound_directory.await_args_list)
    client.move_file_id.assert_awaited_once()
    assert f"dir-id:{target_folder}" in client.guard.cache
    assert "list:target-cid:0" not in client.guard.cache
