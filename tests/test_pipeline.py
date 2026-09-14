import asyncio
import json
import sqlite3
from datetime import timedelta

import httpx
import pytest

from app.db import Database, SubscriptionRepo
from app.domain import (
    CandidateMatcher,
    CandidateQuality,
    EpisodeFileMatcher,
    MissingEpisodeCalculator,
    TaskState,
    has_auto_exclusion,
    library_status,
    library_snapshot_status,
    normalize_resource_url,
    normalize_share_url,
    resource_access_code,
    resource_url_with_access,
    series_ended,
)
from app.pipeline_store import (
    SHARED_NOT_RECEIVABLE_WINDOW,
    PipelineStore,
    SnapshotStore,
    iso,
    utcnow,
)
from app.services.pansou import PansouSearchEngine, PansouSearchError
from app.services.pipeline import PipelineEngine, parse_iso


def database(tmp_path):
    connection = sqlite3.connect(tmp_path / "pipeline.sqlite", check_same_thread=False)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    Database.run_migrations(connection)
    return connection


def subscription(identifier="sub-1"):
    return {
        "id": identifier,
        "title": "测试剧集",
        "original_title": "Test Series",
        "tmdb_id": 100,
        "season": 1,
        "kind": "tv",
        "enabled": True,
        "start_episode": 2,
        "category": "剧集",
    }


def test_missing_episode_filter_and_candidate_confidence():
    missing = MissingEpisodeCalculator.calculate(
        aired={(1, 1), (1, 2), (1, 3), (2, 1)},
        present={(1, 2)},
        subscribed_seasons=[1],
        start_episode=2,
    )
    assert [(item.season, item.episode) for item in missing] == [(1, 3)]
    confident = CandidateMatcher.evaluate("测试剧集.S01E03.2160p.mkv", ["测试剧集"], 1, 3, "tv")
    ambiguous = CandidateMatcher.evaluate("测试剧集 第三季合集", ["测试剧集"], 1, 3, "tv")
    assert confident["high_confidence"] is True
    assert ambiguous["high_confidence"] is False
    season_range = CandidateMatcher.evaluate(
        "测试剧集.S01E01-E12.2160p", ["测试剧集"], 1, 8, "tv"
    )
    assert season_range["high_confidence"] is True


def test_multi_file_share_episode_name_matching_is_strict():
    assert EpisodeFileMatcher.score("/将夜/Season 01/S01E05.mkv", 1, 5) == 100
    assert EpisodeFileMatcher.score("/将夜/Season 01/01x05.mp4", 1, 5) == 95
    assert EpisodeFileMatcher.score("/将夜/第1季/第5集.mkv", 1, 5) == 95
    assert EpisodeFileMatcher.score("/将夜/Season 01/EP005.mkv", 1, 5) == 75
    assert EpisodeFileMatcher.score("/将夜/Season 01/005.mkv", 1, 5) == 50
    assert EpisodeFileMatcher.score("/将夜/Season 02/E05.mkv", 1, 5) == 0
    assert EpisodeFileMatcher.score("/将夜/S01E05-E06.mkv", 1, 5) == 0
    assert EpisodeFileMatcher.score("/将夜/S01E05-E06.mkv", 1, 6) == 0


def test_flat_temp_directory_file_is_read_by_its_leading_episode_number():
    """115 收下分享后把文件摊平放进一个临时目录，剧名和季都没了。

    真实失败样本是 ``/MediaTemp/182 4K.mp4``——原本在分享里是「第182集」，落到
    临时目录就只剩一个编号加清晰度标签。文件名开头那个数字就是它对自己是第几集
    的声明：对得上才收，对不上照样拒。
    """

    assert EpisodeFileMatcher.score("/MediaTemp/182 4K.mp4", 1, 182) == 50
    assert EpisodeFileMatcher.score("/MediaTemp/182.4K.高码率.mp4", 1, 182) == 50
    # 邻集的文件不能冒名顶替。
    assert EpisodeFileMatcher.score("/MediaTemp/181 4K.mp4", 1, 182) == 0
    # 数字后面直接跟字母的是清晰度标签，不是集号。
    assert EpisodeFileMatcher.score("/MediaTemp/4K.mp4", 1, 4) == 0
    assert EpisodeFileMatcher.score("/MediaTemp/1080p.mkv", 1, 1080) == 0
    # 路径里写明了别的季，仍然一票否决。
    assert EpisodeFileMatcher.score("/将夜/Season 02/005.mkv", 1, 5) == 0


def test_fansub_filenames_are_read_the_way_the_resource_titles_already_are():
    """字幕组的文件名，``parse_resource_structure`` 认得，文件匹配这一侧不认。

    真实事故：11 集从 nyaa 自动选源、磁力下载全部成功，文件就躺在 /MediaTemp
    里，任务却整批倒在「未找到与本任务季集明确匹配的视频文件」。两种写法各占
    一半——中文集号被当成了季号，破折号后面的集号根本没有规则去读。
    """

    # ``第19话`` 是集号。旧的季号探测器读成「第 19 季」，第 1 季的任务因此被
    # 一票否决。
    assert EpisodeFileMatcher.score(
        "/MediaTemp/[Doomdos] - 将夜 - 第19话 - [4K BILIBILI COM WEB-DL].mp4", 1, 19
    ) == 65
    assert EpisodeFileMatcher.score(
        "/MediaTemp/[Doomdos] - 将夜 - 第19话 - [4K].mp4", 1, 18
    ) == 0
    # 集号跟在破折号后面，季号一个字不写。
    assert EpisodeFileMatcher.score(
        "/MediaTemp/[Shridhuu][4k] Renegade Immortal - 仙逆 Xian NI - 153.mkv", 1, 153
    ) == 60
    assert EpisodeFileMatcher.score(
        "/MediaTemp/[BonoboSubs][4k]Renegade Immortal - 仙逆 Xian Ni - 151.mkv", 1, 152
    ) == 0
    # 破折号前面是数字的，是集数范围，不是集号；``720`` 这类是画质标记。
    assert EpisodeFileMatcher.score("/MediaTemp/仙逆 4K 1-49.mkv", 1, 49) == 0
    assert EpisodeFileMatcher.score("/MediaTemp/仙逆 4K - 720.mkv", 1, 720) == 0
    # 写明了别的季，两种写法都照样一票否决。
    assert EpisodeFileMatcher.score("/将夜/Season 02/[Doomdos] - 第19话.mp4", 1, 19) == 0
    assert EpisodeFileMatcher.score("/仙逆/第2季/Xian Ni - 153.mkv", 1, 153) == 0


def test_a_leftover_file_can_be_asked_which_episode_it_is():
    """整理临时目录时没人替遗留文件提问，得让文件自己报出季集。

    ``identify`` 不另写一套解析，只是把名字里出现过的数字交给 ``score`` 那条
    梯子逐个作答，所以四种写法一个不少地认得出来。
    """

    assert EpisodeFileMatcher.identify("/将夜/Season 01/S01E05.mkv", [1]) == (1, 5)
    assert EpisodeFileMatcher.identify("/将夜/Season 01/01x05.mp4", [1]) == (1, 5)
    assert EpisodeFileMatcher.identify("/将夜/第1季/第5集.mkv", [1]) == (1, 5)
    # 摊平进临时目录、只剩一个编号的文件，季号由目录给出。
    assert EpisodeFileMatcher.identify("/凡人修仙传/Season 4/182 4K.mp4", [4]) == (4, 182)
    # 线上真实样本：季集、中文集号、tmdb 标记挤在一个名字里，两季都是候选。
    assert EpisodeFileMatcher.identify(
        "/斩神/Slay the Gods.2024 - S02E01 - 第 1 集 - 2160p {tmdb-259231}.mp4", [1, 2]
    ) == (2, 1)
    # Sonarr 那种用空格破折号分段的名字，破折号后面跟的是画质而不是第二个集号。
    assert EpisodeFileMatcher.identify("/九门/九门 - S01E02 - 1080p.mp4", [1]) == (1, 2)


def test_a_file_that_could_be_two_episodes_is_not_identified_as_either():
    """认错的代价是把别人的一集当成这一集删掉——说不清就不认。"""

    # 合并集：一个云端文件搬不进两集，``score`` 的既有护栏原样继承。
    assert EpisodeFileMatcher.identify("/将夜/S01E05-E06.mkv", [1]) is None
    assert EpisodeFileMatcher.identify("/将夜/S01E05-06.mkv", [1]) is None
    assert EpisodeFileMatcher.identify("/将夜/S01E05 - E06.mkv", [1]) is None
    assert EpisodeFileMatcher.identify("/将夜/S01E05~E07.mkv", [1]) is None
    # ``480`` 是画质标记，不是集号。
    assert EpisodeFileMatcher.identify("/MediaTemp/仙逆 4K - 480.mkv", [1]) is None
    # 没写季号的文件，两季都同样像，并列即弃权。
    assert EpisodeFileMatcher.identify("/MediaTemp/E05.mkv", [1, 2]) is None
    # 一部剧连有哪些季都不知道，就没有可问的问题。
    assert EpisodeFileMatcher.identify("/MediaTemp/E05.mkv", []) is None
    # 集号上限之外的数字整段排除，不切开凑出一个像样的集号。
    assert EpisodeFileMatcher.identify(
        "/MediaTemp/斩神 {tmdb-259231}.mp4", [1], max_episode=200
    ) is None


def test_candidate_quality_respects_subscription_preferences():
    preferred = CandidateQuality.score(
        "测试剧集 S01E03 2160p Dolby Vision HEVC", "4K", "Dolby Vision,HEVC"
    )
    fallback = CandidateQuality.score(
        "测试剧集 S01E03 1080p SDR AVC", "4K", "Dolby Vision,HEVC"
    )
    assert preferred == {
        "resolution": "4K",
        "video_codec": "HEVC",
        "dynamic_range": "Dolby Vision",
        "quality_score": 218,
    }
    assert preferred["quality_score"] > fallback["quality_score"]


def test_library_snapshot_status_does_not_claim_untracked_tv_is_complete():
    present = {(1, 1), (1, 2)}
    # 没有订阅就数不出缺集，但播出状态照样分得出完结与追更中；两样都不知道才是
    # in_library。一部已完结的剧即使还缺集，缺集也要压过完结——那才是要动手的。
    assert library_snapshot_status("tv", present, None) == "in_library"
    assert library_snapshot_status("tv", present, None, "Returning Series") == "current_complete"
    assert library_snapshot_status("tv", present, None, "Ended") == "ended"
    assert library_snapshot_status("tv", set(), None, "Ended") == "not_in_library"
    assert library_snapshot_status("tv", present, {(1, 1), (1, 2)}) == "current_complete"
    assert library_snapshot_status("tv", present, {(1, 1), (1, 2)}, "Canceled") == "ended"
    assert library_snapshot_status("tv", present, {(1, 1), (1, 2), (1, 3)}) == "partial"
    assert library_snapshot_status("tv", present, {(1, 1), (1, 2), (1, 3)}, "Ended") == "partial"
    assert library_snapshot_status("movie", set(), None) == "complete"


def test_snapshot_exposes_all_cached_episode_metadata(tmp_path):
    conn = database(tmp_path)
    snapshots = SnapshotStore(conn)
    snapshots.replace_tmdb_episodes(100, [
        {"season": 1, "episode": 1, "title": "已播出", "air_date": "2026-01-01", "aired": True},
        {"season": 1, "episode": 2, "title": "待播出", "air_date": "2026-08-01", "aired": False},
    ])
    rows = snapshots.cached_episodes(100)
    assert [(row["episode"], row["title"], bool(row["aired"])) for row in rows] == [
        (1, "已播出", True),
        (2, "待播出", False),
    ]


def test_media_page_read_status_agrees_with_library_status(tmp_path):
    """CTE 与 ``library_status`` 是同一套判定的两份实现，用同一张表钉住。

    它们分开写过一次，代价是 ``importing`` 那条分支只存在于 SQL 里：将夜卡在等
    待资源上，媒体库说它「入库中」，而共享函数认为它「缺集」——货架上唯一一部真
    缺集的剧，恰恰被完整度筛选漏掉了。
    """

    conn = database(tmp_path)
    snapshots = SnapshotStore(conn)
    repo = SubscriptionRepo(conn)
    # 订阅只覆盖前两部：另外两部是货架上的大多数——没人替它数集数，可播出状态
    # 照样分得出完结与追更中。
    for index, (identifier, tmdb_id) in enumerate((("sub-1", 100), ("sub-2", 101))):
        item = subscription(identifier)
        item.update({"tmdb_id": tmdb_id, "start_episode": 1, "title": f"订阅剧 {index}"})
        repo.add(item)
    snapshots.replace_emby_snapshot("srv", [
        {"library_id": "lib", "emby_item_id": f"e{tmdb_id}", "tmdb_id": tmdb_id,
         "title": title, "kind": "tv"}
        for tmdb_id, title in (
            (100, "a 订阅缺集"), (101, "b 订阅追平"),
            (102, "c 未订阅完结"), (103, "d 未订阅未知"),
        )
    ] + [
        {"library_id": "lib", "emby_item_id": "e200", "tmdb_id": 200,
         "title": "e 电影", "kind": "movie"},
    ], [
        {"library_id": "lib", "series_item_id": "e100", "emby_item_id": "ep1",
         "tmdb_id": 100, "season": 1, "episode": 1},
        {"library_id": "lib", "series_item_id": "e101", "emby_item_id": "ep2",
         "tmdb_id": 101, "season": 1, "episode": 1},
        {"library_id": "lib", "series_item_id": "e102", "emby_item_id": "ep3",
         "tmdb_id": 102, "season": 1, "episode": 1},
        {"library_id": "lib", "series_item_id": "e103", "emby_item_id": "ep4",
         "tmdb_id": 103, "season": 1, "episode": 1},
    ])
    for tmdb_id, aired in ((100, [1, 2]), (101, [1])):
        snapshots.replace_tmdb_episodes(tmdb_id, [
            {"season": 1, "episode": episode, "aired": True} for episode in aired
        ])
    # 订阅缺集的那部已经完结了，缺集依然要压过完结。
    snapshots.record_series_status(100, "Ended")
    snapshots.record_series_status(101, "Returning Series")
    snapshots.record_series_status(102, "Ended")

    page = snapshots.media_page(limit=50)
    by_title = {item["title"]: item for item in page["items"]}
    assert by_title["a 订阅缺集"]["status"] == "partial"
    assert by_title["b 订阅追平"]["status"] == "current_complete"
    assert by_title["c 未订阅完结"]["status"] == "ended"
    assert by_title["d 未订阅未知"]["status"] == "in_library"
    assert by_title["e 电影"]["status"] == "complete"

    for item in page["items"]:
        expected = library_snapshot_status(
            item["kind"],
            {(1, index) for index in range(item["presentEpisodeCount"])},
            (
                {(1, index) for index in range(item["expectedEpisodeCount"])}
                if item["expectedEpisodeCountKnown"] else None
            ),
            item["airingStatus"],
        )
        assert item["status"] == expected, item["title"]

    ended = snapshots.media_page(status="ended", limit=50)
    assert [item["title"] for item in ended["items"]] == ["c 未订阅完结"]
    assert snapshots.media_page(status="partial", limit=50)["total"] == 1


def test_series_status_refresh_targets_skip_the_fresh_and_the_unlisted(tmp_path):
    conn = database(tmp_path)
    snapshots = SnapshotStore(conn)
    snapshots.replace_emby_snapshot("srv", [
        {"library_id": "lib", "emby_item_id": "e1", "tmdb_id": 100,
         "title": "待更新", "kind": "tv"},
        {"library_id": "lib", "emby_item_id": "e2", "tmdb_id": 101,
         "title": "刚更新过", "kind": "tv"},
        {"library_id": "lib", "emby_item_id": "e3", "tmdb_id": 200,
         "title": "电影", "kind": "movie"},
    ], [])
    snapshots.record_series_status(101, "Ended")
    targets = snapshots.series_status_refresh_targets(timedelta(hours=12))
    assert [item["tmdbId"] for item in targets] == [100]
    # TMDB 查不到也要落一行，否则每一轮都会重新去问同一部剧。
    snapshots.record_series_status(100, None)
    assert snapshots.series_status_refresh_targets(timedelta(hours=12)) == []
    assert snapshots.series_status(100) is None
    assert snapshots.series_status(101) == "Ended"
    assert snapshots.series_status(None) is None


def test_pansou_uses_only_supported_post_contract_and_metadata():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/search"
        assert request.method == "POST"
        body = json.loads(request.content)
        assert body == {
            "kw": "将夜", "res": "merge", "src": "all",
            "cloud_types": ["115", "ed2k", "magnet"], "refresh": False,
        }
        return httpx.Response(200, json={
            "code": 0,
            "data": {"merged_by_type": {"115": [
                {"url": "https://115.com/s/abc", "note": "将夜 S01E01-E60", "source": "TG", "datetime": "2026-07-01", "work_title": "将夜"}
            ]}},
        })

    engine = PansouSearchEngine("http://pansou.test", transport=httpx.MockTransport(handler))
    hits = asyncio.run(engine.search("将夜"))
    assert [(hit.title, hit.link) for hit in hits] == [
        ("将夜 S01E01-E60", "https://115.com/s/abc")
    ]
    assert hits[0].source == "TG" and hits[0].published_at == "2026-07-01" and hits[0].work_title == "将夜"


def test_a_season_never_enters_the_pansou_keyword():
    """PanSou matches every keyword word against the caption.

    No caption contains the token "S1" -- they say "S01E228" or "更新至238集" --
    so a season appended to the keyword matched nothing and the whole provider
    returned zero results for every subscription it was asked about.
    """

    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content)["kw"])
        return httpx.Response(200, json={"code": 0, "data": {"merged_by_type": {}}})

    engine = PansouSearchEngine("http://pansou.test", transport=httpx.MockTransport(handler))
    asyncio.run(engine.search("吞噬星空", 1))
    asyncio.run(engine.search("斩神之凡尘神域", 2))

    assert seen == ["吞噬星空", "斩神之凡尘神域"]


def test_punctuation_in_a_title_never_reaches_the_pansou_keyword():
    """PanSou 按空格切词，标点会粘在词上。

    订阅名「八仙！」原样发出去，PanSou 要求资源标题里也有那个全角叹号，
    生产上这一部因此一条都搜不到；「八仙」搜得到。
    """

    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content)["kw"])
        return httpx.Response(200, json={"code": 0, "data": {"merged_by_type": {}}})

    engine = PansouSearchEngine("http://pansou.test", transport=httpx.MockTransport(handler))
    for title in ("八仙！", "灵魂摆渡·蝴蝶梦", "Spider-Man: No Way Home", "  将夜  ", "！！"):
        asyncio.run(engine.search(title))

    assert seen == [
        "八仙",
        # 换成空格而不是删掉：拆成两个词，标题写「灵魂摆渡之蝴蝶梦」的也能命中。
        "灵魂摆渡 蝴蝶梦",
        "Spider Man No Way Home",
        "将夜",
        # 整串都是标点时原样发，空关键词不能发出去。
        "！！",
    ]


def test_pansou_reports_every_link_115_can_ingest():
    """A share is received; an ed2k or magnet link is downloaded offline.

    All three are things this service can act on, so all three must come back
    from a search.  An access code, however, belongs to a share alone -- an
    ed2k link carries its fields between pipes, and a query string appended to
    it is a broken link rather than a password.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content)["cloud_types"] == ["115", "ed2k", "magnet"]
        return httpx.Response(200, json={"code": 0, "data": {"merged_by_type": {
            "115": [{"url": "https://115cdn.com/s/abc", "note": "吞噬星空 S01E228", "password": "x1y2"}],
            "ed2k": [{"url": "ed2k://|file|吞噬星空.S01E233.mkv|1525444425|5DCAFC47980F999F63A1FD684E03EB90|/",
                      "note": "吞噬星空 (2020) S01E233", "password": "ignored"}],
            "magnet": [{"url": "magnet:?xt=urn:btih:1234567890abcdef", "note": "吞噬星空 S01E234"}],
            "quark": [{"url": "https://pan.quark.cn/s/abc", "note": "吞噬星空 更新至238集"}],
        }}})

    engine = PansouSearchEngine("http://pansou.test", transport=httpx.MockTransport(handler))
    hits = asyncio.run(engine.search("吞噬星空"))

    assert [hit.link for hit in hits] == [
        "https://115cdn.com/s/abc?password=x1y2",
        "ed2k://|file|吞噬星空.S01E233.mkv|1525444425|5DCAFC47980F999F63A1FD684E03EB90|/",
        "magnet:?xt=urn:btih:1234567890abcdef",
    ]
    assert [hit.password for hit in hits] == ["x1y2", None, None]


def test_private_pansou_endpoint_bypasses_external_proxy():
    private = PansouSearchEngine(
        "http://172.17.0.1:805", "http://proxy.example:7890"
    )
    public = PansouSearchEngine(
        "https://pansou.example.com", "http://proxy.example:7890"
    )

    assert private.proxy is None
    assert public.proxy == "http://proxy.example:7890"


def test_pansou_link_check_uses_token_and_maps_response():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/check/links"
        assert request.headers["authorization"] == "Bearer test-token"
        assert json.loads(request.content) == {"items": [{"disk_type": "115", "url": "https://115.com/s/a", "password": "pass"}]}
        return httpx.Response(200, json={"data": [{
            "disk_type": "115", "url": "https://115.com/s/a", "state": "bad",
            "summary": "分享已失效", "checked_at": "2026-07-01T00:00:00+00:00",
            "expires_at": "2026-07-02T00:00:00+00:00", "cache_hit": True,
        }]})

    engine = PansouSearchEngine("http://pansou.test", token="test-token", transport=httpx.MockTransport(handler))
    checked = asyncio.run(engine.check_links([engine.split_share_link("https://115.com/s/a?password=pass")]))
    assert checked[0].state == "bad" and checked[0].cache_hit is True


def test_pansou_link_check_accepts_results_envelope_and_millisecond_times():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/check/links"
        return httpx.Response(200, json={"results": [{
            "disk_type": "115", "url": "https://115.com/s/a",
            "normalized_url": "https://115.com/s/a", "state": "locked",
            "summary": "115 需要提取码", "checked_at": 1785344752127,
            "expires_at": 1785387952127, "cache_hit": False,
        }]})

    engine = PansouSearchEngine("http://pansou.test", transport=httpx.MockTransport(handler))
    checked = asyncio.run(engine.check_links([{"disk_type": "115", "url": "https://115.com/s/a"}]))

    assert checked[0].state == "locked"
    assert checked[0].checked_at == "2026-07-29T17:05:52.127000+00:00"
    assert checked[0].expires_at == "2026-07-30T05:05:52.127000+00:00"


def test_link_health_cache_and_bad_candidate_cannot_be_selected(tmp_path):
    conn = database(tmp_path)
    sub = subscription()
    SubscriptionRepo(conn).add(sub)
    store = PipelineStore(conn)
    task, _ = store.create_task(sub, 1, 3)
    candidate = store.replace_candidates(task["id"], [{"title": "资源", "url": "https://115.com/s/bad"}])[0]
    store.cache_link_health([{"url": candidate["url"], "state": "bad", "summary": "已失效", "checked_at": iso(), "expires_at": iso(utcnow() + timedelta(hours=1)), "cache_hit": True}])
    listed = store.candidates(task["id"])[0]
    assert listed["link_state"] == "bad" and listed["link_cache_hit"] is True
    with pytest.raises(ValueError):
        store.select_candidate(task["id"], candidate["id"], force=True)


def test_task_event_pruning_spares_running_tasks_and_keeps_the_task_row(tmp_path):
    conn = database(tmp_path)
    sub = subscription()
    SubscriptionRepo(conn).add(sub)
    store = PipelineStore(conn)

    settled, _ = store.create_task(sub, 1, 3)
    store.transition(settled["id"], TaskState.CANCELLED, "cancel", "不追了")
    running, _ = store.create_task(sub, 1, 4)
    store.transition(running["id"], TaskState.SEARCHING, "search", "搜索中")
    with conn:
        conn.execute(
            "UPDATE pipeline_event SET created_at = ?",
            (iso(utcnow() - timedelta(days=400)),),
        )

    # 0 是「永久保留」，一行不删。
    assert store.prune_task_events(0) == 0
    assert len(store.events(settled["id"])) == 2

    assert store.prune_task_events(90) == 2
    assert store.events(settled["id"]) == []
    # 还在跑的那个一个字都不能少：它的时间线就是排查现场，按时间一刀切会把
    # 「它为什么卡住」的那几条先删掉。
    assert len(store.events(running["id"])) == 2
    # 任务行本身是媒体履历，删的只是过程。
    assert store.get_task(settled["id"])["state"] == "cancelled"


def test_pansou_network_failure_is_distinct_from_empty_results():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline", request=request)

    engine = PansouSearchEngine("http://pansou.test", transport=httpx.MockTransport(handler))
    with pytest.raises(PansouSearchError):
        asyncio.run(engine.search("将夜"))


def test_irrelevant_candidates_are_removed_and_empty_task_is_requeued(tmp_path):
    conn = database(tmp_path)
    sub = subscription()
    SubscriptionRepo(conn).add(sub)
    store = PipelineStore(conn)
    task, _ = store.create_task(sub, 1, 3)
    store.transition(task["id"], TaskState.SEARCHING, "search", "搜索")
    store.replace_candidates(task["id"], [{
        "title": "完全无关的剧", "url": "https://115.com/s/wrong",
        "title_matched": False, "season_matched": True,
        "episode_matched": True, "high_confidence": False,
    }])
    store.transition(task["id"], TaskState.AWAITING_SELECTION, "search", "人工选择")
    result = store.sanitize_candidates()
    assert result == {"deleted": 1, "requeued": 1}
    assert store.candidates(task["id"]) == []
    assert store.get_task(task["id"])["state"] == TaskState.PENDING_SEARCH.value


def test_task_dedup_transition_retry_and_lease_recovery(tmp_path):
    conn = database(tmp_path)
    sub = subscription()
    SubscriptionRepo(conn).add(sub)
    store = PipelineStore(conn)
    first, created = store.create_task(sub, 1, 3)
    duplicate, duplicate_created = store.create_task(sub, 1, 3)
    assert created is True and duplicate_created is False
    assert first["id"] == duplicate["id"]

    leased = store.acquire_next(lease_seconds=30)
    assert leased["id"] == first["id"]
    conn.execute(
        "UPDATE pipeline_task SET lease_until = ? WHERE id = ?",
        (iso(utcnow() - timedelta(seconds=1)), first["id"]),
    )
    conn.commit()
    assert store.recover_expired_leases() == 1

    store.transition(first["id"], TaskState.SEARCHING, "search", "搜索")
    store.fail(first["id"], "search", "no_result", "无结果", True, TaskState.PENDING_SEARCH)
    retried = store.retry(first["id"])
    assert retried["state"] == TaskState.PENDING_SEARCH.value
    assert retried["attempt_count"] == 1


def test_correcting_a_settled_task_does_not_restate_when_it_landed(tmp_path):
    """入库时间说的是这一集什么时候进的库，不是这一行什么时候被改过。

    整理顶替之后要把任务改指新文件，走的是同一个状态的原地转换。若那也重
    盖 ``completed_at``，一部半个月前入库的剧就会因为换了个文件而跳到媒体
    历史最前面——排序说它是新的，页面上没有任何东西能解释这个「新」。
    """

    conn = database(tmp_path)
    sub = subscription()
    SubscriptionRepo(conn).add(sub)
    store = PipelineStore(conn)
    task, _ = store.create_task(sub, 1, 3)
    conn.execute(
        "UPDATE pipeline_task SET state = ? WHERE id = ?",
        (TaskState.AWAITING_EMBY.value, task["id"]),
    )
    conn.commit()
    store.transition(task["id"], TaskState.COMPLETED, "emby", "Emby 已确认入库")
    landed = store.get_task(task["id"])["completed_at"]

    store.transition(
        task["id"], TaskState.COMPLETED, "organize", "同集只留画质更优的一份",
        {"cloud_path": "/Media/剧集/某剧/Season 1/更好的那一份.mkv"},
    )
    corrected = store.get_task(task["id"])

    assert corrected["completed_at"] == landed
    assert corrected["cloud_path"] == "/Media/剧集/某剧/Season 1/更好的那一份.mkv"


def test_a_task_that_moves_on_stops_carrying_its_old_failure(tmp_path):
    """失败信息说的是「现在卡在哪」，不是履历。

    一集在转存阶段失败、后来被推完全程之后，卡片上会同时出现「确认 Emby 入库」
    和当初那句「115 未明确确认分享内容」——状态和说明各说各的，还多一个按下去
    只会报错的「重试」。离开 failed，这几列就该跟着走。
    """

    conn = database(tmp_path)
    sub = subscription()
    SubscriptionRepo(conn).add(sub)
    store = PipelineStore(conn)
    task, _ = store.create_task(sub, 1, 177)
    store.transition(task["id"], TaskState.SEARCHING, "search", "开始检索")
    store.transition(task["id"], TaskState.PENDING_TRANSFER, "search", "已选源")
    failed = store.fail(
        task["id"], "transfer", "share_unavailable_uncertain",
        "115 未明确确认分享内容", True, TaskState.PENDING_TRANSFER,
    )
    assert failed["failure_code"] == "share_unavailable_uncertain"
    assert failed["retryable"] is True

    store.retry(task["id"])
    moved_on = store.transition(
        task["id"], TaskState.TRANSFERRING, "transfer", "115 已接受",
    )
    assert moved_on["failure_stage"] is None
    assert moved_on["failure_code"] is None
    assert moved_on["failure_detail"] is None
    assert moved_on["retryable"] is False


def test_startup_recovers_future_leases_and_intermediate_states(tmp_path):
    conn = database(tmp_path)
    sub = subscription()
    SubscriptionRepo(conn).add(sub)
    store = PipelineStore(conn)
    searching, _ = store.create_task(sub, 1, 3)
    organizing, _ = store.create_task(sub, 1, 4)
    generating, _ = store.create_task(sub, 1, 5)
    future = iso(utcnow() + timedelta(hours=1))
    with conn:
        conn.execute(
            "UPDATE pipeline_task SET state = 'searching', lease_until = ? WHERE id = ?",
            (future, searching["id"]),
        )
        conn.execute(
            "UPDATE pipeline_task SET state = 'organizing', lease_until = ? WHERE id = ?",
            (future, organizing["id"]),
        )
        conn.execute(
            "UPDATE pipeline_task SET state = 'generating_strm', lease_until = ? WHERE id = ?",
            (future, generating["id"]),
        )

    assert store.recover_expired_leases() == 3
    assert store.get_task(searching["id"])["state"] == TaskState.PENDING_SEARCH.value
    assert store.get_task(organizing["id"])["state"] == TaskState.PENDING_ORGANIZE.value
    assert store.get_task(generating["id"])["state"] == TaskState.PENDING_STRM.value
    assert all(store.get_task(item["id"])["lease_until"] is None for item in (searching, organizing, generating))
    assert store.events(searching["id"])[-1]["stage"] == "recovery"


def test_paused_subscription_blocks_search_but_not_later_stages(tmp_path):
    conn = database(tmp_path)
    sub = subscription()
    SubscriptionRepo(conn).add(sub)
    store = PipelineStore(conn)
    task, _ = store.create_task(sub, 1, 3)
    with conn:
        conn.execute("UPDATE subscription SET enabled = 0 WHERE id = ?", (sub["id"],))
    assert store.acquire_next() is None

    with conn:
        conn.execute(
            "UPDATE pipeline_task SET state = 'pending_strm', next_run_at = ? WHERE id = ?",
            (iso(), task["id"]),
        )
    assert store.acquire_next()["id"] == task["id"]


def test_search_retry_uses_bounded_backoff(tmp_path):
    conn = database(tmp_path)
    sub = subscription()
    SubscriptionRepo(conn).add(sub)
    store = PipelineStore(conn)
    task, _ = store.create_task(sub, 1, 3)
    store.transition(task["id"], TaskState.SEARCHING, "search", "搜索")
    engine = PipelineEngine.__new__(PipelineEngine)
    engine.store = store
    engine._schedule_search_retry(task, "暂无结果")
    retried = store.get_task(task["id"])
    assert retried["state"] == TaskState.PENDING_SEARCH.value
    assert retried["attempt_count"] == 1
    assert retried["next_run_at"] is not None
    assert "30 分钟后自动重试" in store.events(task["id"])[-1]["detail"]


def test_post_search_business_retry_is_bounded_and_resumes_stage(tmp_path):
    conn = database(tmp_path)
    sub = subscription()
    SubscriptionRepo(conn).add(sub)
    store = PipelineStore(conn)
    task, _ = store.create_task(sub, 1, 3)
    with conn:
        conn.execute(
            "UPDATE pipeline_task SET state = 'organizing', next_run_at = NULL WHERE id = ?",
            (task["id"],),
        )
    engine = PipelineEngine.__new__(PipelineEngine)
    engine.store = store

    for expected_attempt in range(1, 4):
        current = store.get_task(task["id"])
        if expected_attempt > 1:
            with conn:
                conn.execute(
                    "UPDATE pipeline_task SET state = 'organizing' WHERE id = ?", (task["id"],)
                )
            current = store.get_task(task["id"])
        engine._schedule_business_retry(current, "temporary network error")
        retried = store.get_task(task["id"])
        assert retried["state"] == TaskState.PENDING_ORGANIZE.value
        assert retried["attempt_count"] == expected_attempt
        assert retried["next_run_at"] is not None

    with conn:
        conn.execute("UPDATE pipeline_task SET state = 'organizing' WHERE id = ?", (task["id"],))
    engine._schedule_business_retry(store.get_task(task["id"]), "still unavailable")
    exhausted = store.get_task(task["id"])
    assert exhausted["state"] == TaskState.FAILED.value
    assert exhausted["failure_code"] == "automatic_retry_exhausted"
    assert exhausted["retryable"] is True


def test_candidate_store_sorts_by_quality_score(tmp_path):
    conn = database(tmp_path)
    sub = subscription()
    SubscriptionRepo(conn).add(sub)
    store = PipelineStore(conn)
    task, _ = store.create_task(sub, 1, 3)
    candidates = store.replace_candidates(task["id"], [
        {"title": "1080p AVC", "url": "https://115.com/s/low", "high_confidence": True, "quality_score": 20},
        {"title": "4K HEVC", "url": "https://115.com/s/high", "high_confidence": True, "resolution": "4K", "video_codec": "HEVC", "quality_score": 100},
    ])
    assert [item["title"] for item in candidates] == ["4K HEVC", "1080p AVC"]


def test_season_pack_transfer_is_shared_across_episode_tasks(tmp_path):
    conn = database(tmp_path)
    sub = subscription()
    SubscriptionRepo(conn).add(sub)
    store = PipelineStore(conn)
    first, _ = store.create_task(sub, 1, 2)
    second, _ = store.create_task(sub, 1, 3)
    url = "https://115.com/s/season-pack?password=abcd"
    job_one = store.find_or_create_transfer(first["id"], url, "drive-1", "/115暂存")
    job_two = store.find_or_create_transfer(second["id"], url, "drive-1", "/115暂存")
    assert job_one["id"] == job_two["id"]
    assert {task["id"] for task in store.tasks_for_transfer(job_one["id"])} == {first["id"], second["id"]}


def test_same_share_in_different_target_directories_is_not_reused(tmp_path):
    conn = database(tmp_path)
    sub = subscription()
    SubscriptionRepo(conn).add(sub)
    store = PipelineStore(conn)
    first, _ = store.create_task(sub, 1, 2)
    second, _ = store.create_task(sub, 1, 3)
    url = "https://115.com/s/target-aware"
    first_job = store.find_or_create_transfer(first["id"], url, "drive-1", "/incoming-a")
    second_job = store.find_or_create_transfer(second["id"], url, "drive-1", "/incoming-b")
    assert first_job["id"] != second_job["id"]
    assert first_job["target_dir"] == "/incoming-a"
    assert second_job["target_dir"] == "/incoming-b"


def test_invalid_season_pack_is_shared_without_another_transfer_attempt(tmp_path):
    conn = database(tmp_path)
    sub = subscription()
    SubscriptionRepo(conn).add(sub)
    store = PipelineStore(conn)
    first, _ = store.create_task(sub, 1, 2)
    second, _ = store.create_task(sub, 1, 3)
    url = "https://115.com/s/expired-season-pack"
    failed = store.find_or_create_transfer(first["id"], url, "drive-1", "/115暂存")
    store.update_transfer(failed["id"], state="failed")
    conn.execute(
        "UPDATE pipeline_task SET state = 'failed', failure_code = 'share_invalid' WHERE id = ?",
        (first["id"],),
    )
    conn.commit()
    reused = store.find_or_create_transfer(second["id"], url, "drive-1", "/115暂存")
    assert reused["id"] == failed["id"]
    assert reused["state"] == "failed"
    assert store.known_invalid_resource(url) is True


def test_invalid_share_marker_survives_task_returning_to_search(tmp_path):
    conn = database(tmp_path)
    sub = subscription()
    SubscriptionRepo(conn).add(sub)
    store = PipelineStore(conn)
    task, _ = store.create_task(sub, 1, 2)
    url = "https://115.com/s/permanently-invalid"
    transfer = store.find_or_create_transfer(task["id"], url, "drive-1", "/115暂存")
    store.update_transfer(transfer["id"], state="failed", failure_code="share_invalid")
    with conn:
        conn.execute("UPDATE pipeline_task SET state = 'pending_transfer' WHERE id = ?", (task["id"],))
    engine = PipelineEngine.__new__(PipelineEngine)
    engine.store = store
    engine._schedule_invalid_share_retry(store.get_task(task["id"]), "分享已失效")

    retried = store.get_task(task["id"])
    assert retried["state"] == TaskState.PENDING_SEARCH.value
    assert retried["next_run_at"] is not None
    assert store.known_invalid_resource(url) is True


def test_transient_failed_transfer_relinks_task_to_replacement_job(tmp_path):
    conn = database(tmp_path)
    sub = subscription()
    SubscriptionRepo(conn).add(sub)
    store = PipelineStore(conn)
    task, _ = store.create_task(sub, 1, 2)
    url = "https://115.com/s/transient-season-pack"
    first = store.find_or_create_transfer(task["id"], url, "drive-1", "/115暂存")
    store.update_transfer(first["id"], state="failed")

    replacement = store.find_or_create_transfer(task["id"], url, "drive-1", "/115暂存")
    assert replacement["id"] != first["id"]
    assert [item["id"] for item in store.tasks_for_transfer(first["id"])] == []
    assert [item["id"] for item in store.tasks_for_transfer(replacement["id"])] == [task["id"]]


def test_manual_retry_does_not_reuse_any_older_unconfirmed_failure(tmp_path):
    conn = database(tmp_path)
    sub = subscription()
    SubscriptionRepo(conn).add(sub)
    store = PipelineStore(conn)
    task, _ = store.create_task(sub, 1, 2)
    url = "https://115.com/s/manual-retry"

    first = store.find_or_create_transfer(task["id"], url, "drive-1", "/115暂存")
    store.update_transfer(
        first["id"], state="failed", failure_code="share_unavailable_uncertain"
    )
    sibling, _ = store.create_task(sub, 1, 3)
    second = store.find_or_create_transfer(sibling["id"], url, "drive-1", "/115暂存")
    assert second["id"] == first["id"]

    replacement = store.find_or_create_transfer(
        task["id"], url, "drive-1", "/115暂存",
        reuse_unconfirmed_failure=False,
    )
    assert replacement["id"] != first["id"]
    assert replacement["state"] == "pending"


def test_a_fresh_refusal_answers_the_batch_but_not_forever(tmp_path):
    """115 拒绝转存这个分享，是给整批任务的答案——但只在它还新鲜的时候。

    同一个分享、同一个目标目录，第二集不必再去问一遍：答案不会两样，问一次却
    要花掉一次写请求和对应的风控预算。可这也不是永久判决，115 隔一阵子会改口,
    所以过了窗口就让下一个任务重新问。
    """
    conn = database(tmp_path)
    sub = subscription()
    SubscriptionRepo(conn).add(sub)
    store = PipelineStore(conn)
    first, _ = store.create_task(sub, 1, 2)
    sibling, _ = store.create_task(sub, 1, 3)
    latecomer, _ = store.create_task(sub, 1, 4)
    url = "https://115.com/s/refused-pack"
    refused = store.find_or_create_transfer(first["id"], url, "drive-1", "/115暂存")
    store.update_transfer(
        refused["id"], state="failed", failure_code="share_not_receivable"
    )

    shared = store.find_or_create_transfer(sibling["id"], url, "drive-1", "/115暂存")
    assert shared["id"] == refused["id"], "第二集读的是同一条结论，不是新的一次请求"

    conn.execute(
        "UPDATE transfer_job SET updated_at = ? WHERE id = ?",
        (iso(utcnow() - SHARED_NOT_RECEIVABLE_WINDOW - timedelta(minutes=1)),
         refused["id"]),
    )
    conn.commit()
    again = store.find_or_create_transfer(latecomer["id"], url, "drive-1", "/115暂存")
    assert again["id"] != refused["id"]
    assert again["state"] == "pending"


def test_retrying_a_refused_share_goes_back_to_picking_a_source(tmp_path):
    """短路是替同批任务省请求的，不该把用户亲手点的那一次也一起挡掉。"""
    conn = database(tmp_path)
    sub = subscription()
    SubscriptionRepo(conn).add(sub)
    store = PipelineStore(conn)
    task, _ = store.create_task(sub, 1, 2)
    url = "https://115.com/s/refused-retry"
    refused = store.find_or_create_transfer(task["id"], url, "drive-1", "/115暂存")
    store.update_transfer(
        refused["id"], state="failed", failure_code="share_not_receivable"
    )
    store.transition(task["id"], TaskState.SEARCHING, "search", "开始检索")
    store.transition(task["id"], TaskState.PENDING_TRANSFER, "search", "已选源")
    store.fail(
        task["id"], "transfer", "share_not_receivable",
        "115 拒绝转存这个分享里的文件", True, TaskState.PENDING_SEARCH,
    )

    retried = store.retry(task["id"])
    # 卡片上写的是「重新检索时优先换源」，重试就该真的回到换源那一步。
    assert retried["state"] == TaskState.PENDING_SEARCH.value
    # 带上它，这一次才不会又去读那条还新鲜的拒绝记录。
    assert retried["retry_transfer_id"] == refused["id"]


def test_retrying_one_refused_episode_takes_the_whole_group_back_to_search(tmp_path):
    conn = database(tmp_path)
    sub = subscription()
    SubscriptionRepo(conn).add(sub)
    store = PipelineStore(conn)
    leader, _ = store.create_task(sub, 1, 2)
    sibling, _ = store.create_task(sub, 1, 3)
    url = "https://115.com/s/refused-group"
    refused = store.find_or_create_transfer(leader["id"], url, "drive-1", "/115暂存")
    store.find_or_create_transfer(sibling["id"], url, "drive-1", "/115暂存")
    store.update_transfer(
        refused["id"], state="failed", failure_code="share_not_receivable"
    )
    for task in (leader, sibling):
        store.transition(task["id"], TaskState.SEARCHING, "search", "开始检索")
        store.transition(task["id"], TaskState.PENDING_TRANSFER, "search", "已选源")
        store.fail(
            task["id"], "transfer", "share_not_receivable",
            "115 拒绝转存这个分享里的文件", True, TaskState.PENDING_SEARCH,
        )

    store.retry(leader["id"])
    revived = store.get_task(leader["id"])
    followed = store.get_task(sibling["id"])
    assert revived["state"] == TaskState.PENDING_SEARCH.value
    assert followed["state"] == TaskState.PENDING_SEARCH.value
    # 只有被点的那一集去问 115，其余各集晚一步醒来读它的结果。
    assert revived["retry_transfer_id"] == refused["id"]
    assert followed["retry_transfer_id"] is None
    assert parse_iso(followed["next_run_at"]) > parse_iso(revived["next_run_at"])


def test_finished_season_pack_is_reused_by_a_sibling_episode(tmp_path):
    conn = database(tmp_path)
    sub = subscription()
    SubscriptionRepo(conn).add(sub)
    store = PipelineStore(conn)
    first, _ = store.create_task(sub, 1, 2)
    second, _ = store.create_task(sub, 1, 3)
    url = "https://115.com/s/finished-pack"
    done = store.find_or_create_transfer(first["id"], url, "drive-1", "/115暂存")
    store.update_transfer(done["id"], state="completed")

    assert store.completed_transfer_for(url, "drive-1", "/115暂存")["id"] == done["id"]
    reused = store.find_or_create_transfer(second["id"], url, "drive-1", "/115暂存")
    assert reused["id"] == done["id"]


def test_a_grown_season_pack_gets_its_own_receive_instead_of_the_old_one(tmp_path):
    """The finished record answers the episodes it holds, not the ones it never saw."""
    conn = database(tmp_path)
    sub = subscription()
    SubscriptionRepo(conn).add(sub)
    store = PipelineStore(conn)
    first, _ = store.create_task(sub, 1, 2)
    latecomer, _ = store.create_task(sub, 1, 9)
    url = "https://115.com/s/growing-pack"
    done = store.find_or_create_transfer(first["id"], url, "drive-1", "/115暂存")
    store.update_transfer(done["id"], state="completed")

    fresh = store.find_or_create_transfer(
        latecomer["id"], url, "drive-1", "/115暂存", reuse_completed=False,
    )
    assert fresh["id"] != done["id"]
    assert fresh["state"] == "pending"
    # The pack the other episodes already rode keeps carrying them.
    assert [item["id"] for item in store.tasks_for_transfer(done["id"])] == [first["id"]]


def test_completed_transfer_lookup_is_scoped_like_the_reuse_it_feeds(tmp_path):
    conn = database(tmp_path)
    sub = subscription()
    SubscriptionRepo(conn).add(sub)
    store = PipelineStore(conn)
    task, _ = store.create_task(sub, 1, 2)
    url = "https://115.com/s/scoped-pack"
    done = store.find_or_create_transfer(task["id"], url, "drive-1", "/115暂存")
    store.update_transfer(done["id"], state="completed")

    assert store.completed_transfer_for(url, "drive-2", "/115暂存") is None
    assert store.completed_transfer_for(url, "drive-1", "/别的目录") is None
    assert store.completed_transfer_for("https://115.com/s/other", "drive-1", "/115暂存") is None
    store.update_transfer(done["id"], state="transferring")
    assert store.completed_transfer_for(url, "drive-1", "/115暂存") is None


def test_a_long_wait_shows_only_where_the_task_moved(tmp_path):
    conn = database(tmp_path)
    sub = subscription()
    SubscriptionRepo(conn).add(sub)
    store = PipelineStore(conn)
    task, _ = store.create_task(sub, 1, 3)

    # 一集迟迟没有资源，调度器每过一轮就把它重推一遍：检索 → 等待资源 → 待检索。
    # 等上一个月就是上万条「还在等」，而任务从头到尾没往前挪过一步。
    for _ in range(40):
        store.transition(task["id"], TaskState.SEARCHING, "search", "开始检索")
        store.transition(task["id"], TaskState.WAITING_RESOURCE, "search", "暂无可用资源")
        store.transition(task["id"], TaskState.PENDING_SEARCH, "search", "等待下一轮检索")

    # 审计用的全量日志一条不少，详情页读的是另一份。
    assert len(store.events(task["id"])) == 121
    assert [event["to_state"] for event in store.progress_events(task["id"])] == [
        TaskState.PENDING_SEARCH.value,     # 建任务
        TaskState.SEARCHING.value,          # 第一圈是真的在往前走
        TaskState.WAITING_RESOURCE.value,
        TaskState.PENDING_SEARCH.value,     # 末条永远保留：它就是此刻的位置
    ]


def test_a_retry_puts_the_task_back_on_the_timeline(tmp_path):
    conn = database(tmp_path)
    sub = subscription()
    SubscriptionRepo(conn).add(sub)
    store = PipelineStore(conn)
    task, _ = store.create_task(sub, 1, 3)
    store.transition(task["id"], TaskState.SEARCHING, "search", "开始检索")
    store.transition(task["id"], TaskState.PENDING_TRANSFER, "search", "已选定资源")
    store.transition(task["id"], TaskState.TRANSFERRING, "transfer", "转存进行中")
    store.fail(task["id"], "transfer", "provider_error", "115 拒绝了这次转存", True,
               TaskState.PENDING_TRANSFER)
    store.retry(task["id"])
    store.transition(task["id"], TaskState.TRANSFERRING, "transfer", "重新转存")

    # 失败和重试不在流水线的顺序上，它们本身就是要看的那几条。重试之后的转存回到
    # 了走过的位置，但那是新的一轮——不能因为「没比上次更远」就被当成空转吃掉。
    assert [event["to_state"] for event in store.progress_events(task["id"])] == [
        TaskState.PENDING_SEARCH.value,
        TaskState.SEARCHING.value,
        TaskState.PENDING_TRANSFER.value,
        TaskState.TRANSFERRING.value,
        TaskState.FAILED.value,
        TaskState.PENDING_TRANSFER.value,
        TaskState.TRANSFERRING.value,
    ]


def test_domain_helpers_and_state_classification_cover_edge_cases():
    assert normalize_resource_url("HTTPS://EXAMPLE.COM/a?b=2&a=1#fragment") == (
        "https://example.com/a?a=1&b=2"
    )
    assert normalize_resource_url("not-a-url") == "not-a-url"
    assert normalize_resource_url("http://[") == "http://["
    assert normalize_share_url(
        "HTTPS://115.COM/s/abc/?password=1234&foo=bar#fragment"
    ) == "https://115.com/s/abc?foo=bar"
    assert normalize_share_url("share-code") == "share-code"
    assert normalize_share_url("http://[") == "http://["
    assert resource_access_code("https://115.com/s/a?p= 1234 ") == "1234"
    assert resource_access_code("http://[") is None
    assert resource_url_with_access("https://115.com/s/a?foo=1", None) == (
        "https://115.com/s/a?foo=1"
    )
    assert resource_url_with_access("https://115.com/s/a?foo=1", "1234") == (
        "https://115.com/s/a?foo=1&password=1234"
    )
    assert has_auto_exclusion("测试剧集 预告片") is True
    assert has_auto_exclusion("测试剧集 正片") is False

    full_season = CandidateMatcher.evaluate(
        "测试剧集 S01 全12集 2160p", ["测试剧集"], 1, 8, "tv"
    )
    assert full_season["high_confidence"] is True
    assert CandidateQuality.inspect("720p HDR AVC") == {
        "resolution": "720p",
        "video_codec": "AVC",
        "dynamic_range": "HDR",
    }
    assert CandidateQuality.inspect("unknown") == {
        "resolution": None,
        "video_codec": None,
        "dynamic_range": None,
    }
    assert EpisodeFileMatcher.score("", 1, 1) == 0
    assert EpisodeFileMatcher.score("/测试剧集/README.txt", 1, 1) == 0
    assert library_status("tv", 0, 0) == "not_in_library"
    assert library_status("tv", 2, 1) == "partial"
    assert library_status("movie", 1, 0) == "complete"
    assert library_status("tv", 2, 0, "Ended") == "ended"
    assert library_status("tv", 2, 0, "Canceled") == "ended"
    assert library_status("tv", 2, 0, "Returning Series") == "current_complete"
    assert library_status("tv", 2, 0) == "current_complete"
    # 大小写和空白都是 TMDB 给什么算什么，映射只在 series_ended 一处做。
    assert series_ended("  ended ") and not series_ended(None)


def test_pipeline_store_edge_paths_and_snapshot_keyset_pagination(tmp_path):
    conn = database(tmp_path)
    sub = subscription()
    SubscriptionRepo(conn).add(sub)
    store = PipelineStore(conn)
    task, _ = store.create_task(sub, 1, 3)

    assert store.set_fields(task["id"])["id"] == task["id"]
    with pytest.raises(ValueError, match="invalid task transition"):
        store.transition(task["id"], TaskState.COMPLETED, "test", "非法跳转")
    store.transition(task["id"], TaskState.SEARCHING, "search", "搜索")
    with pytest.raises(ValueError, match="不能安全取消"):
        store.cancel(task["id"])
    store.fail(
        task["id"], "search", "no_result", "无结果", True, TaskState.PENDING_SEARCH
    )
    assert [item["id"] for item in store.list_tasks(failure_stage="search")] == [
        task["id"]
    ]

    assert store.link_health_for([]) == {}
    store.cache_link_health([])
    assert store.known_invalid_resources([]) == set()
    expired_url = "https://115.com/s/expired-cache"
    store.cache_link_health(
        [
            {
                "url": expired_url,
                "state": "bad",
                "expires_at": iso(utcnow() - timedelta(days=31)),
            }
        ]
    )
    assert store.prune_link_health() == 1

    candidate = store.replace_candidates(
        task["id"], [{"title": "测试资源", "url": "https://115.com/s/test"}]
    )[0]
    with conn:
        conn.execute(
            """UPDATE resource_candidate
               SET sources_json = '{', match_reasons_json = '{' WHERE id = ?""",
            (candidate["id"],),
        )
    malformed = store.candidates(task["id"])[0]
    assert malformed["sources"] == []
    assert malformed["match_reasons"] == []
    selected = store.select_candidate(task["id"], candidate["id"], force=True)
    assert selected["state"] == TaskState.PENDING_TRANSFER.value
    assert store.selected_candidate(task["id"])["transfer_url"] == candidate["url"]
    assert store.known_invalid_resources([candidate["url"]]) == set()

    store.save_pansou_runtime(healthy=1, last_checked_at=iso())
    assert store.pansou_runtime()["healthy"] == 1
    store.save_pansou_runtime(healthy=0)
    assert store.pansou_runtime()["healthy"] == 0

    snapshots = SnapshotStore(conn)
    snapshots.replace_emby_snapshot(
        "emby-1",
        [
            {
                "id": "media-a",
                "library_id": "lib-movie",
                "library_name": "电影",
                "emby_item_id": "emby-a",
                "tmdb_id": 201,
                "title": "阿尔法",
                "kind": "movie",
            },
            {
                "id": "media-b",
                "library_id": "lib-tv",
                "library_name": "剧集",
                "emby_item_id": "emby-b",
                "tmdb_id": 100,
                "title": "测试剧集",
                "kind": "tv",
            },
            {
                "id": "media-c",
                "library_id": "lib-movie",
                "library_name": "电影",
                "emby_item_id": "emby-c",
                "tmdb_id": 202,
                "title": "终章",
                "kind": "movie",
            },
        ],
        [
            {
                "id": "episode-1",
                "library_id": "lib-tv",
                "series_item_id": "emby-b",
                "season_item_id": "season-1",
                "emby_item_id": "emby-episode-1",
                "tmdb_id": 100,
                "season": 1,
                "episode": 1,
                "title": "第一集",
            }
        ],
    )
    assert len(snapshots.media()) == 3
    first_page = snapshots.media_page(limit=1)
    assert first_page["total"] == 3
    assert first_page["nextCursor"]
    second_page = snapshots.media_page(cursor=first_page["nextCursor"], limit=1)
    assert second_page["items"][0]["id"] != first_page["items"][0]["id"]
    assert snapshots.media_page(cursor="not-a-cursor", limit=100)["total"] == 3
    assert snapshots.media_page(query="阿尔", kind="movie", library_id="lib-movie")[
        "items"
    ][0]["id"] == "media-a"
    assert snapshots.media_page(status="complete")["total"] == 2
    assert snapshots.media_by_tmdb(201)["id"] == "media-a"
    assert snapshots.media_by_tmdb(100, "tv")["id"] == "media-b"
    assert snapshots.media_item("emby-b")["id"] == "media-b"
    library_tv = next(item for item in snapshots.media_page()["items"] if item["id"] == "media-b")
    assert library_tv["expectedEpisodeCountKnown"] is False
    assert library_tv["latestEpisodeSeason"] == 1
    assert library_tv["latestEpisodeNumber"] == 1
    assert library_tv["latestEpisodeSource"] == "emby"
    assert snapshots.present_episodes(100) == {(1, 1)}
    assert snapshots.episodes_for_item({"tmdb_id": 100})[0]["id"] == "episode-1"
    assert snapshots.episodes_for_item(
        {"tmdb_id": None, "emby_item_id": "emby-b"}
    )[0]["id"] == "episode-1"

    snapshots.replace_tmdb_episodes(
        100,
        [
            {
                "season": 1,
                "episode": 1,
                "title": "第一集",
                "air_date": "2026-01-01",
                "aired": True,
            },
            {
                "season": 1,
                "episode": 2,
                "title": "第二集",
                "air_date": "2026-08-01",
                "aired": False,
            },
        ],
    )
    assert snapshots.aired_episodes(100) == {(1, 1)}
    assert snapshots.tmdb_cache_fetched_at(100) is not None
    assert snapshots.tmdb_season_fetched_at(100, 1) is not None
    assert snapshots.tmdb_cache_fetched_at(999) is None
    assert snapshots.tmdb_season_fetched_at(999, 1) is None
    snapshots.replace_tmdb_episodes(
        100,
        [
            {"season": 1, "episode": 181, "title": "第一季终", "aired": True},
            {"season": 2, "episode": 16, "title": "第二季第十六集", "aired": True},
            {"season": 2, "episode": 17, "title": "未播", "aired": False},
        ],
    )
    latest_page_tv = next(item for item in snapshots.media_page()["items"] if item["id"] == "media-b")
    assert latest_page_tv["latestEpisodeSeason"] == 2
    assert latest_page_tv["latestEpisodeNumber"] == 16
    assert latest_page_tv["latestEpisodeSource"] == "tmdb"
    assert snapshots.latest_episode(100) == {"season": 2, "episode": 16, "source": "tmdb"}


def test_snapshot_spots_an_episode_emby_named_after_its_own_file(tmp_path):
    conn = database(tmp_path)
    snapshots = SnapshotStore(conn)
    def episode(number, title, name):
        return {
            "id": f"episode-{number}", "library_id": "lib-tv",
            "series_item_id": "emby-b", "season_item_id": "season-1",
            "emby_item_id": f"emby-episode-{number}", "tmdb_id": 100,
            "season": 1, "episode": number, "title": title,
            "path": f"/vol1/Media/剧集/某剧 (2024) {{tmdb-100}}/Season 1/{name}",
        }
    snapshots.replace_emby_snapshot(
        "emby-1",
        [{
            "id": "media-b", "library_id": "lib-tv", "library_name": "剧集",
            "emby_item_id": "emby-b", "tmdb_id": 100, "title": "某剧", "kind": "tv",
        }],
        [
            # 真集名：和文件名毫无关系。
            episode(1, "所有妖怪都得死", "某剧.2024.S01E01.第1集.2160p.strm"),
            # 只去掉了扩展名的文件名——Emby 从没读过我们写在旁边的 NFO。
            episode(2, "某剧.2024.S01E02.第2集.2160p", "某剧.2024.S01E02.第2集.2160p.strm"),
            # 集名恰好是文件名的一部分，不是全部：仍算正常。
            episode(3, "第3集", "某剧.2024.S01E03.第3集.strm"),
        ],
    )

    assert snapshots.series_named_after_files([100]) == [
        {"server_id": "emby-1", "item_id": "emby-b", "tmdb_id": 100},
    ]
    # 同一部剧多集中招只出一条，问的是别的剧或者什么都不问时一条都不出。
    assert snapshots.series_named_after_files([999]) == []
    assert snapshots.series_named_after_files([]) == []
    conn.close()


def test_import_trend_compares_two_equal_windows(tmp_path):
    """首页的「近 7 天入库」得有个参照系，所以上一个 7 天要单独数一遍。"""
    connection = database(tmp_path)
    SubscriptionRepo(connection).add(subscription())
    store = PipelineStore(connection)
    now = utcnow()
    ages = [1, 3, 6, 9, 11, 20]
    for index, days in enumerate(ages):
        task, _ = store.create_task(subscription(), season=1, episode=index + 1)
        connection.execute(
            "UPDATE pipeline_task SET state = 'completed', completed_at = ? WHERE id = ?",
            (iso(now - timedelta(days=days)), task["id"]),
        )
    connection.commit()
    # 还没跑完的任务不该算进来，哪怕它是今天建的。
    store.create_task(subscription(), season=1, episode=99)

    assert store.import_trend() == {"recent": 3, "previous": 2}
    assert store.import_trend(days=14) == {"recent": 5, "previous": 1}
