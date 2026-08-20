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


class FakeTMDB:
    """只提供刮削器用到的两个入口：详情查询与 HTTP 客户端。"""

    def __init__(self, payload, handler=None):
        self.payload = payload
        self.handler = handler or (lambda _request: httpx.Response(200, content=b"\xff\xd8jpeg"))
        self.requests = []

    async def media_details(self, kind, tmdb_id):
        return details(**{**self.payload, "mediaType": "movie" if kind == "movie" else "tv"})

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
    assert summary == {"written": 1, "skipped": 0, "errors": 1, "total": 2}
    assert seen == [(1, 2), (2, 2)]
