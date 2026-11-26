"""Exercise matching with persisted subscriptions and no pipeline or provider."""

from contextlib import contextmanager
from copy import deepcopy
import gc
import sqlite3
import weakref

import pytest

from app.config import AppPaths
from app.db import Database, SubscriptionRepo
from app.services.pipeline_matching import (
    PipelineFileMatcher, file_declared_by_link, file_sizes, names_movie,
    path_names_series, subscription_titles,
)
from app.services.season_alias import AliasCandidate, SeasonAliasStore


@pytest.fixture
def matcher(tmp_path, monkeypatch):
    monkeypatch.setattr(AppPaths, "ROOT", tmp_path)
    monkeypatch.setattr(AppPaths, "DB", tmp_path / "automedia.sqlite")
    Database.initialize()
    conn = Database.connect()
    subscriptions = SubscriptionRepo(conn)
    subscriptions.add({"id": "mine", "title": "一念永恒", "kind": "tv", "tmdb_id": 907,
                       "enabled": True, "start_episode": 1, "category": "动漫"})
    yield PipelineFileMatcher(conn, subscriptions, SeasonAliasStore(conn))
    conn.close()


def task(**changes):
    return {"subscription_id": "mine", "media_kind": "tv", "tmdb_id": 907,
            "season": 1, "episode": 7, **changes}


def video(name, *, path=None, size=10):
    return {"id": name, "name": name, "path": path or f"/incoming/{name}", "size": size}


@contextmanager
def reads_only(conn):
    conn.set_authorizer(lambda action, *args: sqlite3.SQLITE_OK
                        if action in {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION}
                        else sqlite3.SQLITE_DENY)
    try:
        yield
    finally:
        conn.set_authorizer(None)


def test_standalone_matcher_reads_without_writing_or_mutating_inputs(matcher):
    requested, files = task(), [video("一念永恒.S01E07.mkv"), video("poster.jpg")]
    original = deepcopy((requested, files))
    before = matcher.conn.total_changes
    with reads_only(matcher.conn):
        assert matcher.select_file(requested, files) is files[0]
        assert matcher.subscription("mine")["enabled"] is True
    assert (requested, files) == original
    assert matcher.conn.total_changes == before
    assert not matcher.conn.in_transaction


def test_archived_other_subscription_still_excludes_its_unnamed_target_episode(matcher):
    matcher.subscriptions.add({"id": "other", "title": "遮天", "kind": "tv", "tmdb_id": 200,
                               "enabled": False, "start_episode": 1, "category": "动漫"})
    with matcher.conn:
        matcher.conn.execute("UPDATE subscription SET archived_at='2026-10-01' WHERE id='other'")
    mine, other = video("07.mkv"), video("遮天.S01E07.mkv")
    with reads_only(matcher.conn):
        assert matcher.select_file(task(), [other, mine]) is mine


def test_series_target_root_identifies_buried_files_but_not_neighboring_prefix(matcher):
    target = "/incoming/一念永恒"
    buried = video("07.mkv", path=target + "/PACK/Season 1/07.mkv")
    assert not path_names_series(buried["path"], ["一念永恒"])
    assert path_names_series(buried["path"], ["一念永恒"], target)
    assert not path_names_series(target + "-other/PACK/Season 1/07.mkv", ["一念永恒"], target)
    assert matcher.select_file(task(), [buried], {"target_dir": target}) is buried


def test_movie_target_root_is_not_share_title_evidence(matcher):
    target = "/incoming/一念永恒"
    other = video("遮天.S01E07.mkv", path=target + "/遮天.S01E07.mkv", size=100)
    unknown = video("feature.mkv", path=target + "/feature.mkv", size=50)
    assert not names_movie(other["path"], ["一念永恒"], target)
    assert matcher.select_file(task(media_kind="movie"), [other, unknown], {"target_dir": target}) is None
    # Preserve the existing single-video fallback; changing it is a separate rule.
    assert matcher.select_file(task(media_kind="movie"), [unknown], {"target_dir": target}) is unknown


def test_movie_selects_largest_named_video_and_retains_equal_size_order(matcher):
    first, second = video("一念永恒.1080p.mkv"), video("一念永恒.4K.mkv")
    larger = video("一念永恒.UHD.mkv", size=100)
    assert matcher.select_file(task(media_kind="movie"), [first, second]) is first
    assert matcher.select_file(task(media_kind="movie"), [first, second, larger]) is larger


def test_tied_series_prefers_only_self_named_file_and_leaves_real_ambiguity(matcher):
    target = "/incoming/一念永恒"
    bare = video("07.mkv", path=target + "/07.mkv")
    mine = video("一念永恒.S01E07.mkv", path=target + "/一念永恒.S01E07.mkv")
    duplicate = {**mine, "id": "second-release"}
    assert matcher.select_file(task(), [bare, mine], {"target_dir": target}) is mine
    assert matcher.select_file(task(), [mine, duplicate], {"target_dir": target}) is None


def test_applied_alias_changes_are_visible_to_an_existing_matcher(matcher):
    requested = task(episode=140)
    matching = video("一念永恒.S03E34.mkv")
    partial = [video(f"一念永恒.S03E{number:02d}.mkv") for number in range(1, 17)]
    assert matcher.select_file(requested, [matching]) is None
    assert matcher.observed_wrong_season(requested, partial) == (3, list(range(1, 17)))
    matcher.aliases.record(907, 3, {
        "candidate": AliasCandidate.plain(1, 106, 59, "已确认分季"),
        "state": "active", "reason": "测试已应用规则", "matches": [], "alternatives": [],
    }, applied_by="user")
    with reads_only(matcher.conn):
        assert matcher.select_file(requested, [matching]) is matching
        assert matcher.observed_wrong_season(requested, partial) is None
    # The partial pack does not contain E140, but its season is still legitimate.
    assert matcher.select_file(requested, partial) is None


def test_special_episode_zero_keeps_its_coordinates(matcher):
    special, regular = video("一念永恒.S00E01.mkv"), video("一念永恒.S01E01.mkv")
    assert matcher.select_file(task(season=0, episode=1), [regular, special]) is special


@pytest.mark.parametrize("title,guessed", [
    ("名称: 一念永恒S03E59+遮天119", False),
    ("一念永恒 更新至59集", True),
    ("遮天119+完美世界E284", True),
    ("", True),
])
def test_guessed_season_uses_this_show_segment(matcher, title, guessed):
    assert matcher.season_is_guessed(task(), {"season_guessed": 1, "title": title}) is guessed


def test_missing_subscription_stays_conservative_without_changing_known_season(matcher):
    missing = task(subscription_id="deleted")
    assert matcher.season_is_guessed(missing, {"season_guessed": 1, "title": "一念永恒E7"})
    assert not matcher.season_is_guessed(missing, {"season_guessed": 0})
    with pytest.raises(KeyError, match="deleted"):
        matcher.select_file(missing, [])


def test_offline_size_fallback_requires_one_video_and_rejects_share_pack_size(matcher):
    item = video("unknown.mkv", size=2519122504)
    transfer = {"transfer_type": "ed2k", "url": "ed2k://|file|183 4K.mp4|2519122504|91D140E4951068404770151D9E7EFCCD|/"}
    assert matcher.select_file(task(episode=183), [item], transfer) is item
    assert file_declared_by_link(transfer, [item, {**item, "id": "duplicate"}]) is None
    assert file_declared_by_link({**transfer, "transfer_type": "share"}, [item]) is None
    assert matcher.select_file(task(episode=183), [{**item, "name": "cover.jpg"}], transfer) is None
    assert file_declared_by_link({"transfer_type": "magnet", "url": "magnet:?xt=urn:btih:unknown"}, [item]) is None


def test_title_and_size_helpers_keep_order_deduplication_and_exact_bytes():
    assert subscription_titles({"title": " 中文名 ", "original_title": "Alias",
                                "aliases": "中文名，别名, Alias ,"}) == ["中文名", "Alias", "别名"]
    assert file_sizes([{"id": "b", "size": "45"}, {"id": "a", "size": None}]) == [("a", 0), ("b", 45)]


def test_cross_connection_matching_dependencies_are_rejected(matcher):
    other = sqlite3.connect(":memory:")
    try:
        with pytest.raises(ValueError, match="matching_connection_mismatch"):
            PipelineFileMatcher(other, matcher.subscriptions, matcher.aliases)
        with pytest.raises(ValueError, match="matching_connection_mismatch"):
            PipelineFileMatcher(matcher.conn, matcher.subscriptions, SeasonAliasStore(other))
    finally:
        other.close()


def test_engine_wires_matching_directly_without_being_retained_by_the_matcher(tmp_path):
    from test_pipeline_engine import engine_for
    conn, engine = engine_for(tmp_path)
    try:
        stage = engine.transfer
        assert isinstance(stage.dependencies.select_file.__self__, PipelineFileMatcher)
        matcher = engine.file_matcher
        assert engine.file_matcher is not matcher
        reference = weakref.ref(engine)
        del stage, engine
        gc.collect()
        assert reference() is None
        assert matcher.conn.execute("SELECT 1").fetchone()[0] == 1
    finally:
        conn.close()
