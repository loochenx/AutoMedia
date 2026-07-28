import asyncio
from pathlib import Path

from app.services.strm import PathReplacer, StrmGenerator, StrmPathResolver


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
