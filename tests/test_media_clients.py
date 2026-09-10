import asyncio
import re
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx

from app.config import CredentialStore
from app.pipeline_store import SnapshotStore
from app.services.emby import EmbyClient, MediaItem, MediaLibrary, MediaUser
from app.services.library_sync import EmbyLibrarySyncService
from app.services.notify import NotifyRouter, format_ingest_batch
from app.services.organizer import AutoOrganizer, MediaNaming, decision_lines
from app.services.pan115 import CloudFile
from app.services.tmdb import TMDBClient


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


def test_emby_models_and_full_client_surface(monkeypatch):
    calls = {"items": 0}

    def handler(method, url, kwargs):
        if url.endswith("/System/Info/Public"):
            return response()
        if url.endswith("/Users"):
            return response(payload=[
                {"Id": "u1", "Name": "管理员", "Policy": {"IsAdministrator": True}},
                {"Id": "u2", "Name": "访客"},
            ])
        if url.endswith("/Library/VirtualFolders"):
            return response(payload=[
                {"ItemId": "lib-tv", "Name": "剧集", "CollectionType": "tvshows"}
            ])
        if "/Images/Primary" in url:
            return response(content=b"poster", headers={"content-type": "image/png"})
        if url.endswith("/Items") and kwargs.get("params", {}).get("IncludeItemTypes") == "Series,Movie":
            calls["items"] += 1
            if calls["items"] == 1:
                return response(payload={
                    "Items": [{
                        "Id": "series-1", "Name": "测试剧", "Type": "Series",
                        "ProviderIds": {"Tmdb": "101"}, "Overview": "简介",
                        "ProductionYear": 2026, "RunTimeMinutes": 45,
                    }],
                    "TotalRecordCount": 1,
                })
            return response(payload={"Items": [], "TotalRecordCount": 1})
        if url.endswith("/Items") and kwargs.get("params", {}).get("IncludeItemTypes") == "Season":
            return response(payload={"Items": [
                {"Id": "season-1", "Name": "第 1 季", "Type": "Season",
                 "IndexNumber": 1, "Overview": "季简介", "ProductionYear": 2026},
                {"Id": "special", "Name": "特别篇", "Type": "Season"},
            ]})
        if url.endswith("/Items") and kwargs.get("params", {}).get("IncludeItemTypes") == "Episode":
            return response(payload={"Items": [
                {"Id": "ep-1", "Name": "第一集", "Type": "Episode",
                 "IndexNumber": 1, "Overview": "集简介", "RunTimeMinutes": 45}
            ]})
        if method == "POST":
            return response(status=204)
        raise AssertionError((method, url, kwargs))

    client = EmbyClient("s1", "Emby", "http://emby.invalid/", "api-key")
    fake = FakeAsyncClient(handler)
    monkeypatch.setattr(client, "_httpx_client", lambda: fake)

    assert client._headers() == {"X-Emby-Token": "api-key"}
    assert asyncio.run(client.ping()) is True
    users = asyncio.run(client.users())
    assert [item.to_dict() for item in users] == [
        {"id": "u1", "name": "管理员", "isAdmin": True},
        {"id": "u2", "name": "访客", "isAdmin": False},
    ]
    libraries = asyncio.run(client.libraries())
    assert libraries[0].to_dict()["kind"] == "tvshows"
    items = asyncio.run(client.items("lib-tv"))
    assert items[0].tmdb_id == 101
    assert items[0].to_dict()["overview"] == "简介"
    assert asyncio.run(client.series_seasons("series-1"))[0].sort_meta["IndexNumber"] == "1"
    assert asyncio.run(client.episodes("season-1"))[0].sort_meta["IndexNumber"] == "1"
    assert asyncio.run(client.image("series-1")) == (b"poster", "image/png")
    asyncio.run(client.refresh())
    asyncio.run(client.refresh("lib-tv"))
    assert "api_key=api-key" in client.poster_url("series-1")
    assert MediaItem("x", "x", "Movie", "lib", provider_ids={"Tmdb": "bad"}).tmdb_id is None
    assert MediaUser("u", "n", False).to_dict()["isAdmin"] is False
    assert MediaLibrary("l", "n", "movie").to_dict()["id"] == "l"

    broken = EmbyClient("s2", "Broken", "http://broken.invalid")
    monkeypatch.setattr(
        broken,
        "_httpx_client",
        lambda: FakeAsyncClient(lambda *_: (_ for _ in ()).throw(RuntimeError("offline"))),
    )
    assert asyncio.run(broken.ping()) is False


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
    assert asyncio.run(broken.ping()) is False
    failed = asyncio.run(broken.tv_show_details(404))
    assert failed.expected_episodes == {}
    assert asyncio.run(broken.tv_show_details(404)) is failed


def test_library_sync_organizer_and_telegram_notification(monkeypatch, tmp_path):
    from app.db import Database
    from app.config import AppPaths

    AppPaths.ROOT = tmp_path
    AppPaths.DB = tmp_path / "mediaauto.sqlite"
    AppPaths.CONFIG = tmp_path / "config.json"
    AppPaths.SECRETS = tmp_path / "secrets.json"
    AppPaths.SESSION_KEY = tmp_path / ".session-key"
    AppPaths.TELEGRAM_SESSION = tmp_path / "telegram.session.enc"
    AppPaths.LOGS = tmp_path / "logs"
    Database.close_connection()
    Database.initialize()
    conn = Database.connect()
    snapshots = SnapshotStore(conn)

    class Repo:
        def fetch_all(self):
            return [{"id": "s1", "name": "Emby", "url": "http://emby", "api_key": "k"}]

    fake_emby = SimpleNamespace(
        libraries=AsyncMock(return_value=[
            MediaLibrary("lib-tv", "剧集", "tvshows"),
            MediaLibrary("lib-movie", "电影", "movies"),
        ]),
        items=AsyncMock(side_effect=[
            [MediaItem("series", "测试剧", "Series", "lib-tv", provider_ids={"Tmdb": "22"})],
            [MediaItem("movie", "测试电影", "Movie", "lib-movie", provider_ids={"Tmdb": "11"})],
        ]),
        series_seasons=AsyncMock(return_value=[
            MediaItem("season", "第一季", "Season", "series", sort_meta={"IndexNumber": "1"})
        ]),
        episodes=AsyncMock(return_value=[
            MediaItem("episode", "第一集", "Episode", "season", sort_meta={"IndexNumber": "1"})
        ]),
        refresh=AsyncMock(),
    )
    sync = EmbyLibrarySyncService(Repo(), snapshots)
    monkeypatch.setattr(sync, "client_for", lambda _server: fake_emby)
    result = asyncio.run(sync.sync_all(force=True))
    assert result["ok"] and result["servers"][0]["episodeCount"] == 1
    assert asyncio.run(sync.sync_all()) is result
    asyncio.run(sync.refresh("s1", "lib-tv"))
    assert snapshots.media_by_tmdb(22, "tv")["title"] == "测试剧"
    assert {item["category"] for item in snapshots.mappings("s1")} >= {"电影", "剧集"}
    assert sync._category("其它", "movie") == "电影"

    drive = SimpleNamespace(
        get_dir_id=AsyncMock(side_effect=FileNotFoundError()),
        list=AsyncMock(return_value=[]),
        ensure_dir_id=AsyncMock(return_value="target-cid"),
        rename_file=AsyncMock(),
        move_file_id=AsyncMock(),
        invalidate_directory_cache=lambda _cid: None,
    )
    organized = asyncio.run(AutoOrganizer().organize_task_file(
        drive,
        CloudFile("f1", "牧神记.2160p.SDR.x264.30fps.AAC 2.0.mkv", "/incoming/raw.mkv", 10, False),
        {"title": "牧神/记", "media_kind": "tv", "season": 1, "episode": 1, "tmdb_id": 236534},
        "剧集",
        "/Media",
        {"release_date": "2024-01-01", "tmdb_id": 236534},
    ))
    assert organized["cloudPath"] == "/Media/剧集/牧神 记 (2024) {tmdb-236534}/Season 1/牧神 记.2024.S01E01.第1集.2160p.SDR.H.264.30fps.AAC 2.0.mkv"
    drive.rename_file.assert_awaited_once()
    drive.move_file_id.assert_awaited_once()

    completed_drive = SimpleNamespace(
        ensure_dir_id=AsyncMock(return_value="target-cid"),
        list=AsyncMock(return_value=[CloudFile(
            "f1", "测试剧.2024.S01E02.第2集.mkv", "/Media/剧集/测试剧 (2024) {tmdb-901}/Season 1/测试剧.2024.S01E02.第2集.mkv",
            10, False,
        )]),
        rename_file=AsyncMock(),
        move_file_id=AsyncMock(),
        invalidate_directory_cache=lambda _cid: None,
        invalidate_directory_path_cache=lambda _path: None,
    )
    resumed = asyncio.run(AutoOrganizer().organize_task_file(
        completed_drive,
        CloudFile("f1", "raw.mkv", "/incoming/raw.mkv", 10, False),
        {"title": "测试剧", "media_kind": "tv", "season": 1, "episode": 2, "tmdb_id": 901},
        "剧集",
        "/Media",
        {"release_date": "2024-01-01", "tmdb_id": 901},
    ))
    assert resumed["cloudPath"].endswith("S01E02.第2集.mkv")
    completed_drive.rename_file.assert_not_awaited()
    completed_drive.move_file_id.assert_not_awaited()

    movie_drive = SimpleNamespace(
        ensure_dir_id=AsyncMock(return_value="movie-cid"),
        list=AsyncMock(return_value=[]),
        rename_file=AsyncMock(),
        move_file_id=AsyncMock(),
        invalidate_directory_cache=lambda _cid: None,
    )
    movie = asyncio.run(AutoOrganizer().organize_task_file(
        movie_drive,
        CloudFile("m1", "电影.2160p.HEVC.AAC 5.1.mkv", "/incoming/movie.mkv", 10, False),
        {"title": "测试电影", "media_kind": "movie", "tmdb_id": 123456},
        "电影",
        "/Media",
        {"release_date": "2024-06-01", "tmdb_id": 123456},
    ))
    assert movie["cloudPath"] == "/Media/电影/测试电影 (2024) {tmdb-123456}/测试电影.2024.2160p.H.265.AAC 5.1.mkv"

    CredentialStore.save({
        "telegram.bot.token": "bot-token",
        "telegram.bot.chat.default": "chat-id",
    })
    notifier = NotifyRouter()
    posted = FakeAsyncClient(lambda *_: response())
    monkeypatch.setattr(notifier, "_httpx_client", lambda: posted)
    asyncio.run(notifier.send("已入库"))
    assert posted.requests[0][2]["json"]["chat_id"] == "chat-id"
    CredentialStore.save({})
    asyncio.run(notifier.send("未配置"))
    conn.close()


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


def test_a_bigger_incoming_file_replaces_the_same_episode_already_in_the_library():
    """The two releases never share a filename, so only S01E187 identifies them.

    Before the season/episode comparison the name check found nothing in
    common between the two and the episode landed in the library twice.
    """
    old = CloudFile(
        "old", "凡人修仙传.2020.S01E187.第187集.1080p.SDR.H.264.25fps.AAC 2.0.mkv",
        f"{SEASON_DIR}/凡人修仙传.2020.S01E187.第187集.1080p.SDR.H.264.25fps.AAC 2.0.mkv",
        1_000, False, pickcode="pc-old",
    )
    drive = _dedupe_drive([old])
    incoming = CloudFile(
        "new", "凡人修仙传.2020.S01E187 - 慕兰之战11.2160p.HDR10.H265.AAC 2.0.mp4",
        "/MediaTemp/凡人修仙传.2020.S01E187 - 慕兰之战11.2160p.HDR10.H265.AAC 2.0.mp4",
        2_000, False, pickcode="pc-new",
    )
    result = _dedupe_organize(drive, incoming)

    assert result["removed"] == [old.path]
    drive.delete_file_id.assert_awaited_once_with(old.id, "target-cid")
    drive.rename_file.assert_awaited_once()
    drive.move_file_id.assert_awaited_once()
    assert result["cloudPath"].endswith("S01E187.第187集.2160p.HDR.H.265.AAC 2.0.mp4")


def test_a_smaller_incoming_file_is_deleted_and_the_task_follows_the_library_copy():
    old = CloudFile(
        "old", "凡人修仙传.2020.S01E187.第187集.2160p.SDR.H.264.25fps.AAC 2.0.mkv",
        f"{SEASON_DIR}/凡人修仙传.2020.S01E187.第187集.2160p.SDR.H.264.25fps.AAC 2.0.mkv",
        3_000, False, pickcode="pc-old",
    )
    drive = _dedupe_drive([old])
    incoming = CloudFile("new", "raw.S01E187.mp4", "/MediaTemp/raw.S01E187.mp4", 2_000, False)
    result = _dedupe_organize(drive, incoming)

    assert result["keptExisting"] is True
    # Every later stage has to address the file that won, not the one deleted.
    assert (result["cloudPath"], result["cloudFileId"], result["pickcode"]) == (
        old.path, "old", "pc-old",
    )
    drive.delete_file_id.assert_awaited_once_with(incoming.id)
    drive.rename_file.assert_not_awaited()
    drive.move_file_id.assert_not_awaited()


def test_an_equal_sized_file_keeps_the_copy_the_library_already_scanned():
    old = CloudFile(
        "old", "凡人修仙传.2020.S01E187.第187集.2160p.SDR.H.264.25fps.AAC 2.0.mkv",
        f"{SEASON_DIR}/凡人修仙传.2020.S01E187.第187集.2160p.SDR.H.264.25fps.AAC 2.0.mkv",
        2_000, False, pickcode="pc-old",
    )
    drive = _dedupe_drive([old])
    result = _dedupe_organize(
        drive, CloudFile("new", "raw.S01E187.mp4", "/MediaTemp/raw.S01E187.mp4", 2_000, False)
    )
    assert result["keptExisting"] is True
    drive.delete_file_id.assert_awaited_once_with("new")


def test_the_dedupe_decision_records_both_sides_and_the_axis_that_settled_it():
    """删除只在整理的那一瞬间可见，事后能查的只有这条记录。

    输掉的文件已经进了回收站，再也问不出它多大、标着什么画质。所以名字、
    画质轴、体积和决定胜负的那一条，必须在删之前就记下来。
    """
    old = _library_copy("1080p.SDR.H.264.25fps.AAC 2.0", 1_500_000_000)
    drive = _dedupe_drive([old])
    incoming = CloudFile(
        "new", "凡人修仙传.S01E187.2160p.HDR.10bit.mp4",
        "/MediaTemp/凡人修仙传.S01E187.2160p.HDR.10bit.mp4", 5_600_000_000, False,
    )
    result = _dedupe_organize(drive, incoming)

    assert decision_lines(result["decision"]) == [
        "留下 凡人修仙传.S01E187.2160p.HDR.10bit.mp4（本次）：2160p · HDR · 10bit · 5.2 GB",
        "删除 凡人修仙传.2020.S01E187.第187集.1080p.SDR.H.264.25fps.AAC 2.0.mkv"
        "（媒体库）：1080p · SDR · 1.4 GB",
        # 两边体积差着 4GB，但赢在分辨率——写「体积」就把判定说反了。
        "判定依据 分辨率",
    ]


def test_a_file_that_lost_on_a_tie_says_so_instead_of_naming_an_axis():
    """打平是一种判定，不是「没有判定」。

    输的那份画质一个字没标、体积也一样，赢家赢在「它已经在库里」。这条规则
    不写出来，人看到的就是一次没有理由的删除。
    """
    old = _library_copy("2160p.SDR.H.264.25fps.AAC 2.0", 2_000)
    drive = _dedupe_drive([old])
    result = _dedupe_organize(
        drive, CloudFile("new", "raw.S01E187.mp4", "/MediaTemp/raw.S01E187.mp4", 2_000, False)
    )

    assert result["keptExisting"] is True
    assert decision_lines(result["decision"]) == [
        "留下 凡人修仙传.2020.S01E187.第187集.2160p.SDR.H.264.25fps.AAC 2.0.mkv"
        "（媒体库）：2160p · SDR · 2.0 KB",
        "删除 raw.S01E187.mp4（本次）：2.0 KB",
        "判定依据 两边分不出高下，按规则保留媒体库中已有的那份",
    ]


def test_a_file_with_no_rival_leaves_no_decision_to_explain():
    """没有比较就没有删除，也就没有什么要交代的。"""
    drive = _dedupe_drive([])
    result = _dedupe_organize(
        drive, CloudFile("new", "raw.S01E187.mp4", "/MediaTemp/raw.S01E187.mp4", 2_000, False)
    )
    assert result["decision"] is None
    assert decision_lines(result["decision"]) == []


def test_a_dry_run_answers_the_same_thing_without_touching_a_single_file():
    """预演和执行必须是同一段判定，否则「先看一眼」就是在看另一件事。

    这里跑两遍同一个局面：一遍预演、一遍真做，比对它们说的删除清单、判定
    依据和落点。预演那一遍连 ensure_dir_id 都不许调——它会把整条目标路径
    建出来，那已经是写了。
    """
    old = _library_copy("1080p.SDR.H.264.25fps.AAC 2.0", 1_500_000_000)
    incoming = CloudFile(
        "new", "凡人修仙传.S01E187.2160p.HDR.10bit.mp4",
        "/MediaTemp/凡人修仙传.S01E187.2160p.HDR.10bit.mp4", 5_600_000_000, False,
    )

    rehearsal = _dedupe_drive([old])
    planned = _dedupe_organize(rehearsal, incoming, dry_run=True)
    real = _dedupe_organize(_dedupe_drive([old]), incoming)

    assert planned["dryRun"] is True
    assert planned["removed"] == real["removed"] == [old.path]
    assert planned["decision"] == real["decision"]
    assert planned["cloudPath"] == real["cloudPath"]
    for method in ("ensure_dir_id", "delete_file_id", "rename_file", "move_file_id"):
        getattr(rehearsal, method).assert_not_awaited()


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
        assert "无法确定本次文件体积" in str(exc)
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


def test_a_replacement_that_ends_up_with_the_old_name_is_not_blocked_by_it():
    """两份同集常常带着同样的画质标记，改名之后新旧同名。

    115 的删除是异步的：负方删进回收站之后，目录列表还会带着它一小会儿。整理
    要是把那一行读成「有人占着这个名字」，就会在改名之后中止——赢的那份留在临
    时目录，输的那份已经删了。线上第一次跑整理，5 集正是这样没进库。
    """
    old = _library_copy("2160p.HDR.H.265.60fps.AAC 2.0", 3_000)
    # 这个替身每次都返回同一份列表，恰好就是删不掉的幽灵行。
    drive = _dedupe_drive([old])
    incoming = CloudFile(
        "new",
        "凡人修仙传.2020.S01E187.第187集.2160p.WEB-DL.HDR10.H.265.10-bit.60fps.AAC 2.0.mkv",
        "/MediaTemp/凡人修仙传.2020.S01E187.第187集.2160p.WEB-DL.HDR10.H.265.10-bit.60fps.AAC 2.0.mkv",
        9_000, False,
    )
    result = _dedupe_organize(drive, incoming)

    assert result["removed"] == [old.path]
    assert result["fileName"] == old.name
    drive.rename_file.assert_awaited_once_with("new", old.name)
    drive.move_file_id.assert_awaited_once_with("new", "target-cid")


def test_a_dolby_vision_release_is_recognised_by_the_name_the_packers_use():
    """DoVi 就是杜比视界。名字里认不出它，库里的文件名会把这条信息丢掉，
    同集比对也就少了一条判据，只能退回比体积。"""
    old = _library_copy("2160p.HDR.H.265.60fps.AAC 2.0", 9_000)
    drive = _dedupe_drive([old])
    result = _dedupe_organize(drive, CloudFile(
        "new", "凡人修仙传.2020.S01E187.2160p.WEB-DL.HQ.DoVi.HEVC.60fps.AAC 2.0.mkv",
        "/MediaTemp/凡人修仙传.2020.S01E187.2160p.WEB-DL.HQ.DoVi.HEVC.60fps.AAC 2.0.mkv",
        500, False,
    ))

    assert result["removed"] == [old.path]
    assert result["fileName"] == "凡人修仙传.2020.S01E187.第187集.2160p.DV.H.265.60fps.AAC 2.0.mkv"


def test_quality_first_keeps_the_hdr_encode_over_a_bigger_sdr_one():
    """This is the whole point of the setting: bigger is not better.

    A 4K H.265 HDR encode is routinely a third the size of the 4K H.264 SDR
    release of the same episode, and under a plain byte comparison it loses.
    """
    old = _library_copy("2160p.SDR.H.264.25fps.AAC 2.0", 8_000)
    drive = _dedupe_drive([old])
    incoming = CloudFile(
        "new", "凡人修仙传.2020.S01E187.2160p.HDR10.WEB-DL.10bit.H265.AAC 2.0.mp4",
        "/MediaTemp/凡人修仙传.2020.S01E187.2160p.HDR10.WEB-DL.10bit.H265.AAC 2.0.mp4",
        3_000, False,
    )
    result = _dedupe_organize(drive, incoming)

    assert result["removed"] == [old.path]
    drive.delete_file_id.assert_awaited_once_with(old.id, "target-cid")
    drive.move_file_id.assert_awaited_once()


def test_the_size_rule_keeps_the_bigger_file_even_when_the_smaller_one_looks_better():
    """Same two files as above, opposite outcome -- the setting has to matter."""
    old = _library_copy("2160p.SDR.H.264.25fps.AAC 2.0", 8_000)
    drive = _dedupe_drive([old])
    incoming = CloudFile(
        "new", "凡人修仙传.2020.S01E187.2160p.HDR10.WEB-DL.10bit.H265.AAC 2.0.mp4",
        "/MediaTemp/凡人修仙传.2020.S01E187.2160p.HDR10.WEB-DL.10bit.H265.AAC 2.0.mp4",
        3_000, False,
    )
    result = _dedupe_organize(drive, incoming, rule="size")

    assert result["keptExisting"] is True
    drive.delete_file_id.assert_awaited_once_with(incoming.id)
    drive.move_file_id.assert_not_awaited()


def test_resolution_outranks_dynamic_range():
    """The axes are ordered, not summed: more pixels beats a wider gamut."""
    old = _library_copy("1080p.HDR.H.265.25fps.AAC 2.0", 9_000)
    drive = _dedupe_drive([old])
    result = _dedupe_organize(drive, CloudFile(
        "new", "凡人修仙传.2020.S01E187.2160p.SDR.H.264.AAC 2.0.mp4",
        "/MediaTemp/凡人修仙传.2020.S01E187.2160p.SDR.H.264.AAC 2.0.mp4", 500, False,
    ))
    assert result["removed"] == [old.path]


def test_bit_depth_decides_only_between_two_names_that_both_declare_it():
    old = _library_copy("2160p.HDR.H.265.8bit.AAC 2.0", 5_000)
    drive = _dedupe_drive([old])
    result = _dedupe_organize(drive, CloudFile(
        "new", "凡人修仙传.2020.S01E187.2160p.HDR10.10bit.H265.AAC 2.0.mp4",
        "/MediaTemp/凡人修仙传.2020.S01E187.2160p.HDR10.10bit.H265.AAC 2.0.mp4", 2_000, False,
    ))
    assert result["removed"] == [old.path]


def test_an_attribute_only_one_name_declares_never_decides_on_its_own():
    """A silent axis is not a losing one -- it just cannot break the tie.

    Counting it as last place would let an untagged 4K rip lose to a labelled
    1080p one, which is the reverse of what quality-first is for.
    """
    old = _library_copy("2160p.SDR.H.264.25fps.AAC 2.0", 3_000)
    drive = _dedupe_drive([old])
    result = _dedupe_organize(drive, CloudFile(
        "new", "raw.S01E187.10bit.mp4", "/MediaTemp/raw.S01E187.10bit.mp4", 2_000, False,
    ))
    # Nothing on the incoming name lines up with anything on the library one,
    # so every axis is skipped and the byte count is all that is left.
    assert result["keptExisting"] is True
    drive.delete_file_id.assert_awaited_once_with("new")


def test_emby_refresh_keeps_the_bare_scan_and_forwards_explicit_modes(monkeypatch):
    calls = []

    def handler(_method, url, kwargs):
        calls.append((url, kwargs.get("params")))
        return response()

    client = EmbyClient("s1", "Emby", "http://emby.invalid/", "api-key")
    monkeypatch.setattr(client, "_httpx_client", lambda: FakeAsyncClient(handler))

    asyncio.run(client.refresh())
    asyncio.run(client.refresh("lib-tv"))
    # 入库收尾一直是「只扫文件」，加了参数以后这条路径必须一个 query 都不多带。
    assert calls == [
        ("http://emby.invalid/Library/Refresh", None),
        ("http://emby.invalid/Items/lib-tv/Refresh", None),
    ]

    asyncio.run(client.refresh(
        "21305", metadata_mode="FullRefresh", image_mode="FullRefresh",
        recursive=True, replace_metadata=True, replace_images=True,
    ))
    assert calls[-1] == ("http://emby.invalid/Items/21305/Refresh", {
        "MetadataRefreshMode": "FullRefresh", "ImageRefreshMode": "FullRefresh",
        "Recursive": "true", "ReplaceAllMetadata": "true", "ReplaceAllImages": "true",
    })


def test_a_burst_of_plain_library_scans_collapses_into_one(monkeypatch):
    """入库收尾一集要一次扫描，整季转存的 16 集就是 16 次，全打在几分钟里。

    正在跑的扫描会顺带收走跑的过程中出现的文件，所以合并不丢东西；真漏了，
    确认轮询自己会补发一次。定点刷新（残件修复、NFO 重读）不合并——那是冲着
    某个 item 去的，丢一次就等于跳过了它要的修复。
    """

    server = {"id": "s1", "name": "Emby", "url": "http://emby.invalid/", "api_key": "k"}
    service = EmbyLibrarySyncService(
        SimpleNamespace(fetch_all=lambda: [server]), Mock(),
    )
    client = Mock()
    client.refresh = AsyncMock()
    service.client_for = lambda _server: client

    for _ in range(16):
        asyncio.run(service.refresh("s1", "lib-tv"))
    assert client.refresh.await_count == 1

    # 另一个库是另一条队，不该被上一条压掉。
    asyncio.run(service.refresh("s1", "lib-movie"))
    assert client.refresh.await_count == 2

    # 定点刷新每一次都要真发出去。
    for _ in range(3):
        asyncio.run(service.refresh("s1", "item-9", metadata_mode="FullRefresh"))
    assert client.refresh.await_count == 5


def test_one_message_per_work_says_which_episodes_landed():
    """整包入库那天，九门在一分钟里推了 16 条，每条只差两个数字。

    这三种形状都是生产库里真出现过的：一段连续的、补集打出来的洞
    （186 和 188，中间那集不在这一批里），以及跨两季的一批——季与季之间
    写成一个区间毫无意义，所以一季一行。
    """

    assert format_ingest_batch([
        {"title": "将夜", "media_kind": "tv", "season": 1, "episode": episode}
        for episode in range(1, 7)
    ]) == "🎬 将夜 · 入库 6 集\nS01E01–E06\n刚刚 · Emby 已识别"

    assert format_ingest_batch([
        {"title": "凡人修仙传", "media_kind": "tv", "season": 1, "episode": episode}
        for episode in (186, 188)
    ]) == "🎬 凡人修仙传 · 入库 2 集\nS01E186、S01E188\n刚刚 · Emby 已识别"

    assert format_ingest_batch([
        {"title": "九门", "media_kind": "tv", "season": season, "episode": episode}
        for season in (1, 2) for episode in (5, 6, 7, 8, 10, 21, 23)
    ]) == (
        "🎬 九门 · 入库 14 集\n"
        "S01E05–E08、S01E10、S01E21、S01E23\n"
        "S02E05–E08、S02E10、S02E21、S02E23\n"
        "刚刚 · Emby 已识别"
    )

    # 电影没有集号，那一行就不该出现。
    assert format_ingest_batch([
        {"title": "流浪地球2", "media_kind": "movie", "season": 0, "episode": 0},
    ]) == "🎬 流浪地球2 · 已入库\n刚刚 · Emby 已识别"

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

    posted = FakeAsyncClient(lambda *_: response())
    monkeypatch.setattr(notifier, "_httpx_client", lambda: posted)
    asyncio.run(notifier.send("已入库", photo="https://image.tmdb.org/t/p/w342/a.jpg"))
    assert len(posted.requests) == 1
    assert posted.requests[0][1].endswith("/sendPhoto")
    assert posted.requests[0][2]["json"]["caption"] == "已入库"
    # 去掉 parse_mode 之后，标题里的下划线和星号不会再把整条请求打成 400。
    assert "parse_mode" not in posted.requests[0][2]["json"]

    refused = FakeAsyncClient(
        lambda _method, url, _kwargs: response(400 if "sendPhoto" in url else 200)
    )
    monkeypatch.setattr(notifier, "_httpx_client", lambda: refused)
    asyncio.run(notifier.send("已入库", photo="https://image.tmdb.org/t/p/w342/gone.jpg"))
    assert [url.rsplit("/", 1)[-1] for _m, url, _k in refused.requests] == [
        "sendPhoto", "sendMessage",
    ]
    assert refused.requests[1][2]["json"]["text"] == "已入库"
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
    client.list = AsyncMock(return_value=[])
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

    client.move_file_id.assert_awaited_once()
    assert f"dir-id:{target_folder}" in client.guard.cache
    assert "list:target-cid:0" not in client.guard.cache
