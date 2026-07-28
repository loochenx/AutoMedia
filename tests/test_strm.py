import asyncio
from pathlib import Path

from app.services.strm import (
    EpisodeParser,
    PathReplacer,
    StrmGenerator,
    StrmPathResolver,
)


def test_render_template_percent_encodes_cloud_path(tmp_path: Path):
    resolver = StrmPathResolver(tmp_path, [], PathReplacer())
    generator = StrmGenerator("http://127.0.0.1:11580", tmp_path, resolver)
    rendered = generator.render_template("/电视剧/Show Name #1.mkv", "a b")
    assert "%E7%94%B5%E8%A7%86%E5%89%A7" in rendered
    assert "Show%20Name%20%231.mkv" in rendered
    assert "pickcode=a%20b" in rendered


def test_generate_single_writes_strm(tmp_path: Path):
    resolver = StrmPathResolver(tmp_path, [], PathReplacer())
    generator = StrmGenerator("http://127.0.0.1:11580", tmp_path, resolver)
    result = asyncio.run(generator.generate_single("/TV/Show S01E01.mkv", "pick"))
    assert result == "generated"
    assert (tmp_path / "TV" / "Show S01E01.mkv.strm").read_text().startswith("http://127.0.0.1:11580/redirect?")


def test_episode_parsing_replacement_and_path_mapping(tmp_path: Path):
    standard = EpisodeParser.parse("My.Show-S02E07.1080p.mkv")
    assert standard.to_dict() == {
        "series": "my show", "season": 2, "episode": 7
    }
    chinese = EpisodeParser.parse_chinese("测试_剧集_第12集.mkv")
    assert chinese.series == "测试 剧集"
    assert chinese.season == 1 and chinese.episode == 12
    assert EpisodeParser.parse("普通电影.mkv") is None
    assert EpisodeParser.parse_chinese("普通电影.mkv") is None

    replacer = PathReplacer([
        {"pattern": r"^电视剧$", "replacement": "TV"},
        {"pattern": "[", "replacement": "invalid"},
        {"replacement": "ignored"},
    ])
    resolver = StrmPathResolver(
        tmp_path,
        [{"cloud_path": "/Media", "emby_path": "/Libraries"}],
        replacer,
    )
    assert resolver.resolve("/Media/电视剧/测试剧.mkv") == (
        tmp_path / "Libraries" / "TV" / "测试剧.mkv"
    )
    assert resolver.resolve("电影/测试.mkv") == tmp_path / "电影" / "测试.mkv"


def test_generate_single_skip_failure_and_local_metadata(monkeypatch, tmp_path: Path):
    resolver = StrmPathResolver(tmp_path, [], PathReplacer())
    generator = StrmGenerator("http://127.0.0.1:11580", tmp_path, resolver)
    assert asyncio.run(
        generator.generate_single("/TV/Show S01E01.mkv", "pick")
    ) == "generated"
    assert asyncio.run(
        generator.generate_single("/TV/Show S01E01.mkv", "pick")
    ) == "skipped"

    def fail_write(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr("app.services.strm.atomic_write_text", fail_write)
    assert asyncio.run(
        generator.generate_single("/TV/Show S01E02.mkv", "pick")
    ) == "failed"

    asyncio.run(generator.generate_local_metadata(
        "/TV/Example/Season 01/Example S01E01.mkv",
        "Example",
        overview="简介",
        year=2026,
        tmdb_id=123,
    ))
    nfo = tmp_path / "TV" / "Example" / "tvshow.nfo"
    assert "<title>Example</title>" in nfo.read_text()
    assert "<uniqueid type=\"tmdb\">123</uniqueid>" in nfo.read_text()
