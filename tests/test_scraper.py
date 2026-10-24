"""刮削器：NFO 内容、幂等、失败降级与路径边界。"""

import asyncio
import xml.etree.ElementTree as ElementTree

import httpx
import pytest

from app.services.scraper import (
    MetadataScraper, render_nfo, scrape_many, tmdb_id_from_folder,
)


def details(**overrides):
    payload = {
        "id": 259537,
        "mediaType": "tv",
        "title": "剑来",
        "originalTitle": "Sword of Coming",
        "overview": "少年陈平安的故事。",
        "posterPath": "/poster.jpg",
        "backdropPath": "/backdrop.jpg",
        "releaseDate": "2024-08-15",
        "status": "Returning Series",
        "rating": 8.8,
        "runtime": 24,
        "genres": ["动画", "剧情"],
        "seasons": [],
    }
    payload.update(overrides)
    return payload


def season(number=1, episodes=(1, 2)):
    return {
        "season": number,
        "name": f"第 {number} 季",
        "overview": f"第 {number} 季的简介。",
        "posterPath": "/season.jpg",
        "airDate": "2024-08-15",
        "episodes": [
            {
                "id": 5000 + index,
                "season": number,
                "episode": index,
                "title": f"第{index}集",
                "overview": f"第 {index} 集的简介。",
                "airDate": "2024-08-15",
                "rating": 8.1,
            }
            for index in episodes
        ],
    }


class FakeTMDB:
    """只提供刮削器用到的三个入口：详情查询、分季查询与 HTTP 客户端。"""

    def __init__(self, payload, handler=None, seasons=None):
        self.payload = payload
        self.handler = handler or (lambda _request: httpx.Response(200, content=b"\xff\xd8jpeg"))
        self.seasons = seasons or {}
        self.requests = []
        self.season_requests = []

    async def media_details(self, kind, tmdb_id):
        return details(**{**self.payload, "mediaType": "movie" if kind == "movie" else "tv"})

    async def season_details(self, tmdb_id, number):
        # TMDB 对没有的季直接 404，httpx 的 raise_for_status 会抛出来。
        self.season_requests.append(number)
        if number not in self.seasons:
            raise httpx.HTTPStatusError(
                "404 Not Found",
                request=httpx.Request("GET", "https://api.tmdb.org/3"),
                response=httpx.Response(404),
            )
        return self.seasons[number]

    def _httpx_client(self):
        def record(request):
            self.requests.append(str(request.url))
            return self.handler(request)

        return httpx.AsyncClient(transport=httpx.MockTransport(record))


def scrape(tmdb, root, folder="剧集/剑来 (2024) {tmdb-259537}", kind="tv", force=False):
    media_dir = root / folder
    media_dir.mkdir(parents=True, exist_ok=True)
    return asyncio.run(
        MetadataScraper(tmdb).scrape(259537, kind, media_dir, root, force=force)
    )


def test_tv_nfo_carries_the_three_series_only_nodes_movie_nfo_does_not():
    tv = render_nfo(details())
    assert "<lockdata>true</lockdata>" in tv
    assert '<uniqueid type="tmdb">259537</uniqueid>' in tv
    assert '<episodeguide>{"tmdb":"259537"}</episodeguide>' in tv
    assert tv.startswith('<?xml version="1.0" encoding="utf-8" standalone="yes"?>')
    assert ElementTree.fromstring(tv.split("?>", 1)[1]).tag == "tvshow"
    # 剧集的总时长没有意义，Emby 自己按集算。
    assert "<runtime>" not in tv

    movie = render_nfo(details(mediaType="movie"))
    root = ElementTree.fromstring(movie.split("?>", 1)[1])
    assert root.tag == "movie"
    assert [node.tag for node in root if node.tag in
            ("episodeguide", "season", "episode", "displayorder")] == []
    assert root.findtext("runtime") == "24"
    # lockdata 与 uniqueid 是两种类型都要有的。
    assert root.findtext("lockdata") == "true"
    assert root.find("uniqueid").get("type") == "tmdb"


@pytest.mark.parametrize("kind,opposite", [("movie", "tvshow.nfo"), ("tv", "movie.nfo")])
@pytest.mark.parametrize("force", [False, True])
def test_scrape_preserves_mixed_type_sidecars_without_requests(tmp_path, kind, opposite, force):
    root = tmp_path / "media"
    media_dir = root / "作品"
    media_dir.mkdir(parents=True)
    existing = media_dir / opposite
    existing.write_bytes(b"existing metadata")

    class NoRequests(FakeTMDB):
        async def media_details(self, *_args):
            pytest.fail("混合类型应在请求之前停止")

    with pytest.raises(ValueError, match="目录已有不同类型"):
        asyncio.run(MetadataScraper(NoRequests({})).scrape(259537, kind, media_dir, root, force=force))
    assert {path.name: path.read_bytes() for path in media_dir.iterdir()} == {opposite: b"existing metadata"}


@pytest.mark.parametrize("bad", [
    details(mediaType="movie"), details(mediaType=None), details(id=123), details(id="259537"),
])
def test_scrape_rejects_wrong_response_identity_before_any_write(tmp_path, bad):
    root = tmp_path / "media"
    media_dir = root / "作品"
    media_dir.mkdir(parents=True)

    class WrongIdentity(FakeTMDB):
        async def media_details(self, *_args):
            return bad

    tmdb = WrongIdentity({})
    with pytest.raises(ValueError, match="作品身份不一致"):
        asyncio.run(MetadataScraper(tmdb).scrape(259537, "tv", media_dir, root))
    assert list(media_dir.iterdir()) == []
    assert tmdb.requests == [] and tmdb.season_requests == []


def test_scrape_rechecks_type_after_async_lookup(tmp_path):
    root = tmp_path / "media"
    media_dir = root / "作品"
    media_dir.mkdir(parents=True)

    class ChangedDirectory(FakeTMDB):
        async def media_details(self, *_args):
            (media_dir / "movie.nfo").write_bytes(b"concurrent metadata")
            return details()

    with pytest.raises(ValueError, match="目录已有不同类型"):
        asyncio.run(MetadataScraper(ChangedDirectory({})).scrape(259537, "tv", media_dir, root))
    assert {path.name: path.read_bytes() for path in media_dir.iterdir()} == {"movie.nfo": b"concurrent metadata"}


def test_scrape_rejects_unknown_media_kind_before_request(tmp_path):
    class NoRequests(FakeTMDB):
        async def media_details(self, *_args):
            pytest.fail("未知类型不能进入 TMDB 请求")

    with pytest.raises(ValueError, match="媒体类型必须"):
        asyncio.run(MetadataScraper(NoRequests({})).scrape(259537, "unknown", tmp_path, tmp_path))


def test_scrape_rejects_dangling_opposite_sidecar(tmp_path):
    opposite = tmp_path / "movie.nfo"
    opposite.symlink_to(tmp_path / "missing")
    with pytest.raises(ValueError, match="目录已有不同类型"):
        asyncio.run(MetadataScraper(FakeTMDB({})).scrape(259537, "tv", tmp_path, tmp_path))
    assert opposite.is_symlink() and not (tmp_path / "tvshow.nfo").exists()


def test_hostile_overview_still_produces_parseable_xml():
    # 手拼 CDATA 会被简介里的 ]]> 撕开，这里守的是「必须走 ElementTree 转义」。
    overview = "含 ]]> 与 & 与 <b> 的简介"
    document = render_nfo(details(overview=overview))
    parsed = ElementTree.fromstring(document.split("?>", 1)[1])
    assert parsed.findtext("plot") == overview
    assert parsed.findtext("outline") == overview


def test_missing_fields_are_omitted_rather_than_written_empty():
    document = render_nfo(details(
        overview=None, originalTitle=None, rating=None, releaseDate=None, genres=[],
    ))
    parsed = ElementTree.fromstring(document.split("?>", 1)[1])
    assert [node.tag for node in parsed] == [
        "lockdata", "title", "tmdbid", "uniqueid",
        "episodeguide", "season", "episode", "displayorder",
    ]


def test_scrape_writes_sidecars_then_leaves_them_alone(tmp_path):
    tmdb = FakeTMDB({})
    first = scrape(tmdb, tmp_path)
    media_dir = tmp_path / "剧集/剑来 (2024) {tmdb-259537}"

    assert first["nfo"] == "tvshow.nfo"
    assert first["images"] == ["poster.jpg", "fanart.jpg"]
    assert (media_dir / "poster.jpg").read_bytes() == b"\xff\xd8jpeg"
    assert tmdb.requests == [
        "https://image.tmdb.org/t/p/w780/poster.jpg",
        "https://image.tmdb.org/t/p/w1280/backdrop.jpg",
    ]

    stamp = (media_dir / "tvshow.nfo").stat().st_mtime_ns
    second = scrape(tmdb, tmp_path)
    # 一部剧 30 集会排到 30 次；内容没变就不该重写文件，也不该再下 356KB 的图。
    assert second == {**first, "nfo": None, "images": []}
    assert (media_dir / "tvshow.nfo").stat().st_mtime_ns == stamp
    assert len(tmdb.requests) == 2

    third = scrape(tmdb, tmp_path, force=True)
    assert third["nfo"] == "tvshow.nfo"
    assert third["images"] == ["poster.jpg", "fanart.jpg"]
    assert len(tmdb.requests) == 4


def test_unreadable_existing_nfo_counts_as_changed(tmp_path):
    # Emby 自己写的 NFO 属主是它自己、模式 700，我们读不了。读不了就必须覆盖，
    # 否则 4 个坏条目永远修不好。
    media_dir = tmp_path / "剧集/剑来 (2024) {tmdb-259537}"
    media_dir.mkdir(parents=True)
    stale = media_dir / "tvshow.nfo"
    stale.write_text("<tvshow><lockdata>false</lockdata></tvshow>", encoding="utf-8")
    stale.chmod(0o000)
    try:
        result = scrape(FakeTMDB({}), tmp_path)
    finally:
        if stale.exists():
            stale.chmod(0o644)
    assert result["nfo"] == "tvshow.nfo"
    assert "<lockdata>true</lockdata>" in stale.read_text(encoding="utf-8")


def test_image_failure_leaves_the_nfo_on_disk(tmp_path):
    tmdb = FakeTMDB({}, handler=lambda _request: httpx.Response(404))
    result = scrape(tmdb, tmp_path)
    media_dir = tmp_path / "剧集/剑来 (2024) {tmdb-259537}"

    assert result["nfo"] == "tvshow.nfo"
    assert result["images"] == []
    assert (media_dir / "tvshow.nfo").exists()
    assert not (media_dir / "poster.jpg").exists()


def test_empty_image_body_is_not_published(tmp_path):
    tmdb = FakeTMDB({}, handler=lambda _request: httpx.Response(200, content=b""))
    assert scrape(tmdb, tmp_path)["images"] == []


def make_strm(season_dir, name):
    season_dir.mkdir(parents=True, exist_ok=True)
    target = season_dir / name
    target.write_text("http://127.0.0.1:11580/redirect?token=x", encoding="utf-8")
    return target


def test_season_and_episode_nfo_land_beside_every_strm(tmp_path):
    tmdb = FakeTMDB({}, seasons={1: season()})
    media_dir = tmp_path / "剧集/剑来 (2024) {tmdb-259537}"
    first = make_strm(media_dir / "Season 1", "剑来.S01E01.2160p.WEB-DL.strm")
    second = make_strm(media_dir / "Season 1", "剑来.S01E02.2160p.WEB-DL.strm")

    result = scrape(tmdb, tmp_path)

    assert result["seasons"] == [{
        "season": 1,
        "written": ["season.nfo", first.with_suffix(".nfo").name,
                    second.with_suffix(".nfo").name],
        "removed": [],
    }]

    parsed = ElementTree.fromstring(
        (media_dir / "Season 1/season.nfo").read_text(encoding="utf-8").split("?>", 1)[1]
    )
    assert parsed.tag == "season"
    assert parsed.findtext("lockdata") == "true"
    assert parsed.findtext("seasonnumber") == "1"
    # 季级不写 id：Emby 靠剧集下的季号定位，多一个 id 就多一处对不上的可能。
    assert parsed.findtext("tmdbid") is None and parsed.find("uniqueid") is None

    episode = ElementTree.fromstring(
        first.with_suffix(".nfo").read_text(encoding="utf-8").split("?>", 1)[1]
    )
    assert episode.tag == "episodedetails"
    assert episode.findtext("lockdata") == "true"
    assert episode.findtext("title") == "第1集"
    assert episode.findtext("season") == "1"
    assert episode.findtext("episode") == "1"
    assert episode.findtext("aired") == "2024-08-15"
    assert episode.findtext("tmdbid") == "5001"
    assert episode.find("uniqueid").get("type") == "tmdb"


def test_files_the_season_payload_cannot_describe_are_left_alone(tmp_path):
    tmdb = FakeTMDB({}, seasons={1: season()})
    media_dir = tmp_path / "剧集/剑来 (2024) {tmdb-259537}"
    stray = make_strm(media_dir / "Season 1", "剑来.S02E01.strm")
    unaired = make_strm(media_dir / "Season 1", "剑来.S01E99.strm")
    unnamed = make_strm(media_dir / "Season 1", "剑来 第三集.strm")
    (media_dir / "extras").mkdir()

    result = scrape(tmdb, tmp_path)

    assert result["seasons"] == [
        {"season": 1, "written": ["season.nfo"], "removed": []},
    ]
    for path in (stray, unaired, unnamed):
        assert not path.with_suffix(".nfo").exists()
    # extras 不是 Season N，连一次 TMDB 都不该问。
    assert tmdb.season_requests == [1]


def test_a_season_tmdb_does_not_have_is_skipped_not_fatal(tmp_path):
    tmdb = FakeTMDB({}, seasons={1: season()})
    media_dir = tmp_path / "剧集/剑来 (2024) {tmdb-259537}"
    make_strm(media_dir / "Season 0", "剑来.S00E01.strm")
    make_strm(media_dir / "Season 1", "剑来.S01E01.strm")
    # 特典季一样会攒下失效元数据，清理它不用问 TMDB。
    orphan = media_dir / "Season 0/剑来.S00E02.nfo"
    orphan.write_text("<episodedetails/>", encoding="utf-8")

    result = scrape(tmdb, tmp_path)

    # 特典季 TMDB 没有，不能因此拖垮整次刮削。
    assert result["nfo"] == "tvshow.nfo"
    assert [item["season"] for item in result["seasons"]] == [0, 1]
    assert result["seasons"][0] == {
        "season": 0, "written": [], "removed": [orphan.name],
    }
    assert not orphan.exists()
    assert not (media_dir / "Season 0/season.nfo").exists()
    assert tmdb.season_requests == [0, 1]


def test_season_sidecars_are_rewritten_only_when_asked(tmp_path):
    tmdb = FakeTMDB({}, seasons={1: season(episodes=(1,))})
    media_dir = tmp_path / "剧集/剑来 (2024) {tmdb-259537}"
    strm = make_strm(media_dir / "Season 1", "剑来.S01E01.strm")

    scrape(tmdb, tmp_path)
    stamp = strm.with_suffix(".nfo").stat().st_mtime_ns

    # 30 集会把同一个季刮 30 遍，内容没变就一个字节都不该重写。
    assert scrape(tmdb, tmp_path)["seasons"] == [
        {"season": 1, "written": [], "removed": []},
    ]
    assert strm.with_suffix(".nfo").stat().st_mtime_ns == stamp

    forced = scrape(tmdb, tmp_path, force=True)
    assert forced["seasons"] == [
        {
            "season": 1,
            "written": ["season.nfo", strm.with_suffix(".nfo").name],
            "removed": [],
        },
    ]


def test_the_sidecars_of_a_replaced_episode_do_not_outlive_it(tmp_path):
    """画质替换会换一个文件名落地，旧名字的 .nfo 和剧照没人删。

    留下的是一份描述已删文件的元数据，跟目录里真正有的东西对不上。刮削本来
    就在遍历这个目录，是唯一看得见「配不上对」的地方。
    """
    tmdb = FakeTMDB({}, seasons={1: season(episodes=(1,))})
    media_dir = tmp_path / "剧集/剑来 (2024) {tmdb-259537}"
    season_dir = media_dir / "Season 1"
    strm = make_strm(season_dir, "剑来.S01E01.2160p.HDR.strm")
    orphan = season_dir / "剑来.S01E01.1080p.SDR.nfo"
    orphan.write_text("<episodedetails/>", encoding="utf-8")
    # 剧照跟着它的那一集走，媒体文件没了就一起清掉。
    orphan_art = season_dir / "剑来.S01E01.1080p.SDR.jpg"
    orphan_art.write_bytes(b"jpg")
    # 只按同名清：这张剧照属于 -HiveWeb 那一集，前缀相同不代表是同一个文件。
    neighbour = make_strm(season_dir, "剑来.S01E01.1080p.SDR-HiveWeb.strm")
    neighbour_art = season_dir / "剑来.S01E01.1080p.SDR-HiveWeb.jpg"
    neighbour_art.write_bytes(b"jpg")
    # 目录级海报没有同名 .nfo，永远轮不到它。
    poster = season_dir / "poster.jpg"
    poster.write_bytes(b"jpg")
    # 手放进来的视频不是 .strm，它的 sidecar 一样有主。
    (season_dir / "番外.mkv").write_text("video", encoding="utf-8")
    keep = season_dir / "番外.nfo"
    keep.write_text("<episodedetails/>", encoding="utf-8")

    result = scrape(tmdb, tmp_path)

    assert result["seasons"] == [{
        "season": 1,
        "written": ["season.nfo", neighbour.with_suffix(".nfo").name,
                    strm.with_suffix(".nfo").name],
        "removed": [orphan_art.name, orphan.name],
    }]
    assert not orphan.exists() and not orphan_art.exists()
    assert neighbour_art.exists() and poster.exists()
    assert keep.read_text(encoding="utf-8") == "<episodedetails/>"
    # season.nfo 从来没有同名伙伴，清理不能把它当孤儿。
    assert (season_dir / "season.nfo").exists()


def test_scrape_many_counts_a_new_episode_even_when_the_series_nfo_is_current(tmp_path):
    root = tmp_path / "media"
    media_dir = root / "剧集/剑来 (2024) {tmdb-259537}"
    tmdb = FakeTMDB({}, seasons={1: season(episodes=(1,))})
    scraper = MetadataScraper(tmdb)
    targets = [{"tmdbId": 259537, "kind": "tv", "dir": str(media_dir)}]
    make_strm(media_dir / "Season 1", "剑来.S01E01.strm")
    assert asyncio.run(scrape_many(scraper, targets, root))["written"] == 1

    # 剧集级 sidecar 已是最新，但新到一集——这仍然算「写过」。
    tmdb.seasons = {1: season(episodes=(1, 2))}
    make_strm(media_dir / "Season 1", "剑来.S01E02.strm")
    assert asyncio.run(scrape_many(scraper, targets, root))["written"] == 1


def test_directory_outside_the_media_root_is_refused(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    root = tmp_path / "media"
    root.mkdir()
    with pytest.raises(ValueError, match="越界"):
        asyncio.run(MetadataScraper(FakeTMDB({})).scrape(1, "tv", outside, root))
    with pytest.raises(ValueError, match="越界"):
        asyncio.run(MetadataScraper(FakeTMDB({})).scrape(1, "tv", root / ".." / "outside", root))


def test_tmdb_id_from_folder_reads_the_organizer_suffix():
    assert tmdb_id_from_folder("九门 (2026) {tmdb-271016}") == 271016
    assert tmdb_id_from_folder("剑来 (2024)") is None


def test_scrape_many_counts_outcomes_instead_of_stopping(tmp_path):
    root = tmp_path / "media"
    good = root / "剧集/剑来 (2024) {tmdb-259537}"
    good.mkdir(parents=True)
    targets = [
        {"tmdbId": 259537, "kind": "tv", "dir": str(good)},
        {"tmdbId": 1, "kind": "tv", "dir": str(tmp_path / "outside")},
    ]
    seen = []
    summary = asyncio.run(scrape_many(
        MetadataScraper(FakeTMDB({})), targets, root,
        on_progress=lambda index, total: seen.append((index, total)),
    ))
    assert summary == {
        "written": 1, "changed": [targets[0]], "skipped": 0, "errors": 1,
        "removed": 0, "total": 2,
    }
    assert seen == [(1, 2), (2, 2)]
