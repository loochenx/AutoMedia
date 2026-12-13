"""全量生成的取材与差异计算：云端目录是权威源，本地树是被对齐的一方。"""

import asyncio
from pathlib import Path

import pytest

from app.services.pan115 import CloudFile
from app.services.strm import build_strm_url
from app.services.strm_plan import (
    ACTION_CREATE,
    ACTION_IDENTICAL,
    ACTION_REWRITE,
    ACTION_TAKEOVER,
    ORPHAN_FOREIGN,
    ORPHAN_MISSING,
    ORPHAN_RELOCATED,
    build_plan,
    walk_cloud,
)

BASE = "https://media.example.com"
DRIVE = "drive-a"


class FakeDrive:
    """按目录返回条目；strict 只是转述给调用方看的语义，这里如实记录。"""

    def __init__(self, tree, failing=()):
        self.tree = tree
        self.failing = set(failing)
        self.strict_calls = []

    async def list(self, path, *, strict=False):
        self.strict_calls.append((path, strict))
        if path in self.failing:
            raise RuntimeError(f"115 目录读取失败：{path}")
        return self.tree.get(path, [])


def node(path, *, directory=False, pickcode="pc"):
    return CloudFile(
        id=path, name=Path(path).name, path=path, size=0,
        is_directory=directory, pickcode="" if directory else pickcode,
    )


def test_walk_cloud_recurses_and_keeps_only_videos():
    drive = FakeDrive({
        "/Media": [node("/Media/剧集", directory=True), node("/Media/说明.txt")],
        "/Media/剧集": [node("/Media/剧集/某剧 (2026) {tmdb-1}", directory=True)],
        "/Media/剧集/某剧 (2026) {tmdb-1}": [
            node("/Media/剧集/某剧 (2026) {tmdb-1}/Season 1", directory=True),
        ],
        "/Media/剧集/某剧 (2026) {tmdb-1}/Season 1": [
            node("/Media/剧集/某剧 (2026) {tmdb-1}/Season 1/S01E01.mkv", pickcode="p1"),
            node("/Media/剧集/某剧 (2026) {tmdb-1}/Season 1/S01E01.nfo"),
        ],
    })
    videos = asyncio.run(walk_cloud(drive, "/Media"))
    assert [item.pickcode for item in videos] == ["p1"]
    # 一次都不能走非 strict：空目录与读取失败必须能被区分开。
    assert all(strict for _path, strict in drive.strict_calls)


def test_walk_cloud_stops_on_a_directory_it_could_not_read():
    drive = FakeDrive(
        {"/Media": [node("/Media/剧集", directory=True)]}, failing={"/Media/剧集"}
    )
    with pytest.raises(RuntimeError):
        asyncio.run(walk_cloud(drive, "/Media"))


def test_walk_cloud_refuses_an_unbounded_tree():
    tree = {f"/Media/d{index}": [node(f"/Media/d{index + 1}", directory=True)]
            for index in range(10)}
    tree["/Media"] = [node("/Media/d0", directory=True)]
    with pytest.raises(RuntimeError, match="停止遍历"):
        asyncio.run(walk_cloud(FakeDrive(tree), "/Media", max_directories=3))


def _plan(cloud_files, local_root, orphan_root=None):
    return build_plan(
        cloud_files, target_root="/Media", local_root=local_root,
        base_url=BASE, drive_id=DRIVE, orphan_root=orphan_root,
    )


def test_plan_classifies_every_local_state(tmp_path):
    root = tmp_path / "media"
    season = root / "剧集" / "某剧" / "Season 1"
    season.mkdir(parents=True)
    cloud = "/Media/剧集/某剧/Season 1"
    files = [node(f"{cloud}/S01E0{index}.mkv", pickcode=f"p{index}") for index in range(1, 5)]

    # 1 一致、2 需重写（我们的形状、地址过期）、3 待接管（别的工具写的）、4 缺失
    (season / "S01E01.strm").write_text(
        build_strm_url(BASE, files[0].path, "p1", DRIVE), encoding="utf-8"
    )
    (season / "S01E02.strm").write_text(
        build_strm_url("http://old.example.com", files[1].path, "p2", DRIVE),
        encoding="utf-8",
    )
    (season / "S01E03.strm").write_text(
        "http://127.0.0.1:1152/play115/pick/1/SHA1/9/name.mkv", encoding="utf-8"
    )

    plan = _plan(files, root)
    assert {entry.local_path.name: entry.action for entry in plan.entries} == {
        "S01E01.strm": ACTION_IDENTICAL,
        "S01E02.strm": ACTION_REWRITE,
        "S01E03.strm": ACTION_TAKEOVER,
        "S01E04.strm": ACTION_CREATE,
    }
    assert plan.counts()["orphan"] == 0
    # 预览不写盘：一个字节都不该动。
    assert not (season / "S01E04.strm").exists()


def test_plan_separates_the_three_kinds_of_orphan(tmp_path):
    root = tmp_path / "media"
    season = root / "剧集" / "某剧" / "Season 1"
    season.mkdir(parents=True)
    kept = node("/Media/剧集/某剧/Season 1/S01E01.mkv", pickcode="p1")

    (season / "S01E01.strm").write_text(
        build_strm_url(BASE, kept.path, "p1", DRIVE), encoding="utf-8"
    )
    # 云端已经没有这个文件了。
    (season / "S01E09.strm").write_text(
        build_strm_url(BASE, "/Media/剧集/某剧/Season 1/S01E09.mkv", "p9", DRIVE),
        encoding="utf-8",
    )
    # 云端文件还在，但现在落到另一个本地名字下——旧的这份是残留。
    (season / "旧名.strm").write_text(
        build_strm_url(BASE, kept.path, "p1", DRIVE), encoding="utf-8"
    )
    # 别的工具写的，指向哪儿我们无从判断。
    (season / "别人的.strm").write_text("http://127.0.0.1:1152/play115/x", encoding="utf-8")

    plan = _plan([kept], root)
    assert {Path(item["path"]).name: item["reason"] for item in plan.orphans} == {
        "S01E09.strm": ORPHAN_MISSING,
        "旧名.strm": ORPHAN_RELOCATED,
        "别人的.strm": ORPHAN_FOREIGN,
    }


def test_plan_reports_same_name_collisions_instead_of_picking_one(tmp_path):
    root = tmp_path / "media"
    (root / "电影").mkdir(parents=True)
    files = [
        node("/Media/电影/某片.mkv", pickcode="p1"),
        node("/Media/电影/某片.mp4", pickcode="p2"),
    ]
    plan = _plan(files, root)
    assert len(plan.entries) == 1
    assert plan.conflicts[0]["otherCloudPath"] == "/Media/电影/某片.mkv"


def test_plan_skips_cloud_files_without_a_pickcode(tmp_path):
    root = tmp_path / "media"
    (root / "电影").mkdir(parents=True)
    plan = _plan([node("/Media/电影/某片.mkv", pickcode="")], root)
    assert plan.entries == []
    assert plan.skipped_no_pickcode == 1


def test_plan_ignores_cloud_files_outside_the_media_folder(tmp_path):
    root = tmp_path / "media"
    root.mkdir()
    plan = _plan([node("/别处/某片.mkv", pickcode="p1")], root)
    assert plan.entries == []


def test_orphan_scan_stays_inside_the_scope_it_was_given(tmp_path):
    """只比对了一个目录，就不能替整棵树宣布哪些文件是孤儿。"""
    root = tmp_path / "media"
    scoped = root / "剧集" / "某剧"
    scoped.mkdir(parents=True)
    (root / "剧集" / "别的剧").mkdir(parents=True)
    inside = scoped / "多余.strm"
    inside.write_text(build_strm_url(BASE, "/Media/剧集/某剧/多余.mkv", "p9", DRIVE),
                      encoding="utf-8")
    outside = root / "剧集" / "别的剧" / "多余.strm"
    outside.write_text("http://127.0.0.1:1152/play115/abc", encoding="utf-8")

    files = [node("/Media/剧集/某剧/S01E01.mkv", pickcode="p1")]
    assert {row["path"] for row in _plan(files, root).orphans} == {
        str(inside), str(outside),
    }
    assert [row["path"] for row in _plan(files, root, scoped).orphans] == [str(inside)]


def test_orphan_scan_tolerates_a_scope_with_no_local_folder_yet(tmp_path):
    """云端有、本地还没有这个目录时，计划照样要算得出来。"""
    root = tmp_path / "media"
    root.mkdir()
    files = [node("/Media/剧集/新剧/S01E01.mkv", pickcode="p1")]
    plan = _plan(files, root, root / "剧集" / "新剧")
    assert [entry.action for entry in plan.entries] == [ACTION_CREATE]
    assert plan.orphans == []


@pytest.mark.parametrize("scoped", [True, False])
def test_episode_folder_skips_unrelated_videos_without_orphaning_existing_files(tmp_path, scoped):
    scope = Path("动漫/某剧 (2020) {tmdb-123}/Season 1")
    folder = scope / "某剧.2020.S01E185.第185集.mp4"
    (tmp_path / folder).mkdir(parents=True)
    unrelated = tmp_path / folder / "Another.Movie.2024.strm"
    unrelated.write_text("existing")
    paths = [
        folder / "Another.Movie.2024.mkv", folder / "某剧.S01E186.mp4",
        folder / "extras/clip.mp4", folder / "某剧.S01E185E186.mkv",
        folder / "某剧.S01E185.mkv", scope / "某剧.S01E186.mp4",
    ]
    plan = _plan([node(f"/Media/{path}") for path in paths], tmp_path, tmp_path / scope if scoped else None)
    assert [entry.local_path for entry in plan.entries] == [
        (tmp_path / path).with_suffix(".strm") for path in paths[-2:]
    ]
    assert plan.skipped_episode_mismatch == 4
    assert not plan.orphans
    assert unrelated.read_text() == "existing"


def test_generation_preserves_movie_and_ordinary_pack_directories(tmp_path):
    paths = ["电影/Example.mp4/Example.mkv", "剧集/某剧.S01E12/特典.mp4", "剧集/某剧/Season 1/某剧.S01E01.mkv"]
    plan = _plan([node(f"/Media/{path}") for path in paths], tmp_path)
    assert len(plan.entries) == len(paths)
    assert not plan.skipped_episode_mismatch
