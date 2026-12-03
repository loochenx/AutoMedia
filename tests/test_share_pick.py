"""挑集：文件名怎么读，谁配得上哪一集，以及确认之后落成什么。"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.config import AppConfig, AppPaths
from app.db import CloudDriveRepo, Database,  SubscriptionRepo
from app.domain import TaskState
from app.pipeline_store import TransferAlreadySubmittedError
from app.services.pan115 import Pan115Client
from app.services.pipeline import PipelineEngine
from app.services.share_pick import (
    build_preview,
    coverage_from_names,
    episode_span,
    names_work,
)


TITLES = ["吞噬星空", "Swallowed Star"]


def wanted(*episodes, season=1):
    return [
        {"taskId": f"task-{episode}", "season": season, "episode": episode}
        for episode in episodes
    ]


def video(name, parents=(), size=1000, file_id=None):
    return {
        "fileId": file_id or f"fid-{name}",
        "name": name,
        "size": size,
        "parents": list(parents),
    }


def reply(payload):
    return httpx.Response(
        200, json=payload, request=httpx.Request("GET", "http://test.invalid")
    )


def test_episode_span_reads_the_spellings_packs_actually_use():
    assert episode_span("吞噬星空.S01E85.2160p.mp4") == (1, 85, 85)
    assert episode_span("吞噬星空 第086集.mp4") == (None, 86, 86)
    assert episode_span("Swallowed.Star.EP087.mkv") == (None, 87, 87)
    assert episode_span("吞噬星空 第088-090集.mp4") == (None, 88, 90)
    assert episode_span("吞噬星空.S01E091-093.mp4") == (1, 91, 93)
    # 4K 是画质，2026 是年份，都不是集号。
    assert episode_span("吞噬星空 4K 2026 合集.mp4") is None


def test_a_title_is_recognised_across_spacing_and_brackets():
    assert names_work("【4K】吞噬星空 第85集.mp4", TITLES)
    assert names_work("swallowed.star.s01e85.mkv", TITLES)
    assert not names_work("斗破苍穹 第85集.mp4", TITLES)


def test_a_file_that_does_not_name_the_work_is_not_offered():
    # 同一个整包里塞着别的剧，集号照样对得上——只有剧名能把它们分开。
    rows = build_preview(
        [
            video("斗破苍穹 第85集.mp4"),
            video("其他/第85集.mp4", parents=["某某合集", "第一季"]),
        ],
        wanted(85),
        TITLES,
    )
    assert rows[0]["status"] == "missing"
    assert rows[0]["fileId"] is None


def test_the_folder_can_carry_the_name_for_the_file():
    rows = build_preview(
        [video("第85集.mp4", parents=["动画", "吞噬星空 4K"])],
        wanted(85),
        TITLES,
    )
    assert rows[0]["status"] == "matched"
    assert rows[0]["selected"] is True
    # 上上级也算，但再往上就不算了。
    far = build_preview(
        [video("第85集.mp4", parents=["吞噬星空", "第一季", "正片"])],
        wanted(85),
        TITLES,
    )
    assert far[0]["status"] == "missing"


def test_a_merged_file_is_offered_to_nobody_and_says_why():
    rows = build_preview(
        [video("吞噬星空 第085-090集.mp4", size=9_000)],
        wanted(85, 86),
        TITLES,
    )
    assert [row["status"] for row in rows] == ["merged", "merged"]
    assert all(row["fileId"] is None for row in rows)
    assert all("无法拆分" in row["note"] for row in rows)


def test_the_better_release_wins_even_when_the_quality_is_on_the_folder():
    rows = build_preview(
        [
            video("吞噬星空 第85集.mp4", parents=["吞噬星空 1080P"], size=9_000_000),
            video("吞噬星空 第85集.mp4", parents=["【4K.60帧收藏版】吞噬星空"],
                  size=3_000_000, file_id="fid-4k"),
        ],
        wanted(85),
        TITLES,
    )
    assert rows[0]["fileId"] == "fid-4k"
    assert "2 个版本" in rows[0]["note"]
    assert len(rows[0]["options"]) == 2


def test_when_quality_cannot_be_told_apart_the_bigger_file_wins():
    rows = build_preview(
        [
            video("吞噬星空 第85集.mp4", size=3_000_000, file_id="fid-small"),
            video("吞噬星空 第85集.mkv", size=9_000_000, file_id="fid-big"),
        ],
        wanted(85),
        TITLES,
    )
    assert rows[0]["fileId"] == "fid-big"


def test_one_season_lets_an_unnumbered_file_stand_for_that_season():
    rows = build_preview(
        [video("吞噬星空 第85集.mp4")], wanted(85, season=4), TITLES,
    )
    assert rows[0]["status"] == "matched"
    assert rows[0]["selected"] is True


def test_several_seasons_leave_the_season_to_a_person_and_default_to_unchecked():
    rows = build_preview(
        [video("吞噬星空 第85集.mp4")],
        [
            {"taskId": "task-a", "season": 1, "episode": 85},
            {"taskId": "task-b", "season": 4, "episode": 85},
        ],
        TITLES,
    )
    assert [row["status"] for row in rows] == ["season_unknown", "season_unknown"]
    assert not any(row["selected"] for row in rows)
    assert all(row["fileId"] == "fid-吞噬星空 第85集.mp4" for row in rows)


# 发布组的第 3 季从 TMDB 第 1 季的第 107 集开始——生产库里《一念永恒》就是
# 这么一条已生效的对照，而它名下的资源全按发布组的季号命名。
PUBLISHER_S3 = {
    3: [{
        "publisher_episode_from": 1, "episode_span": 59,
        "tmdb_season": 1, "episode_offset": 106,
    }],
}


def test_a_pack_named_by_the_publishers_season_still_fills_the_episode():
    """``S03E49`` 就是 TMDB 的第 155 集，翻译一下才认得出来。

    这条路原先拿任务的 TMDB 坐标直接比文件名里的发布组坐标，一部靠对照才搜得
    到源的剧扫出来必然是「一集都没对上」——而那句话读起来像「这个包没用」。
    """

    rows = build_preview(
        [video("吞噬星空 S03E49.mp4")], wanted(155), TITLES, PUBLISHER_S3,
    )
    assert rows[0]["status"] == "matched"
    assert rows[0]["fileName"] == "吞噬星空 S03E49.mp4"


def test_without_an_applied_alias_nothing_gets_translated():
    """没有对照就不翻译：第 3 季的文件不能凭空算成第 1 季的某一集。"""

    rows = build_preview([video("吞噬星空 S03E49.mp4")], wanted(155), TITLES)
    assert rows[0]["status"] == "missing"
    assert rows[0]["note"] == "这个包里没有这一集"


def test_an_unnumbered_name_becomes_a_question_once_the_show_has_an_alias():
    """「第 49 集」有了对照就不再只有一种读法，那就别替人决定。

    只有一季要填时，不写季号的名字本来可以直接归给那一季——季号只有一个可能。
    对照一生效，这个前提就没了：它既可能是 TMDB 的第 49 集，也可能是发布组的
    第 49 集，也就是 TMDB 的第 155 集。两种都提，都提成问题。
    """

    rows = build_preview(
        [video("吞噬星空 第49集.mp4")], wanted(49, 155), TITLES, PUBLISHER_S3,
    )
    assert [row["status"] for row in rows] == ["season_unknown", "season_unknown"]
    assert not any(row["selected"] for row in rows)
    assert all(row["fileId"] == "fid-吞噬星空 第49集.mp4" for row in rows)


# 生产库里《沧元图》就是这个形状：两条对照都是 ``offset=0``、``episode_span``
# 为空——发布组的季标签只是装饰，集号从头到尾连着数。不封顶的段一直有效。
DECORATIVE_SEASONS = {
    2: [{
        "publisher_episode_from": 1, "episode_span": None,
        "tmdb_season": 1, "episode_offset": 0,
    }],
    3: [{
        "publisher_episode_from": 1, "episode_span": None,
        "tmdb_season": 1, "episode_offset": 0,
    }],
}


def test_a_decorative_season_label_does_not_move_the_episode_number():
    """不封顶的段没有末集号，第 49 集和第 490 集一样翻得动。

    偏移是 0，所以 ``S02E49``、``S03E49`` 和 ``第 49 集`` 说的是同一集。
    """

    rows = build_preview(
        [video("吞噬星空 S03E490.mp4")], wanted(490), TITLES, DECORATIVE_SEASONS,
    )
    assert rows[0]["status"] == "matched"
    assert rows[0]["fileName"] == "吞噬星空 S03E490.mp4"


def test_the_same_file_reaching_one_episode_twice_is_still_one_version():
    """一个文件挂在两个键上，行上不能写成「2 个版本」。

    偏移是 0 的对照会让原坐标和翻过去的坐标落到同一处。数的是版本，不是键。
    """

    rows = build_preview(
        [video("吞噬星空 S02E49.mp4")], wanted(49), TITLES, DECORATIVE_SEASONS,
    )
    assert rows[0]["status"] == "matched"
    assert rows[0]["note"] is None


def test_a_publisher_coordinate_keeps_its_own_reading_too():
    """``S03E49`` 翻过去是第 155 集，可它也可能就是本剧的 S03E49。

    一部 TMDB 真有第 3 季的剧，两读都得提——只翻不留，本来对得上的那一集
    就没人认领了。
    """

    rows = build_preview(
        [video("吞噬星空 S03E49.mp4"), video("吞噬星空 S03E50.mp4")],
        [*wanted(155), *wanted(49, season=3)],
        TITLES,
        PUBLISHER_S3,
    )
    assert [row["status"] for row in rows] == ["matched", "matched"]
    # 同一个文件，两套编号各认一次。
    assert rows[0]["fileName"] == rows[1]["fileName"] == "吞噬星空 S03E49.mp4"


def test_an_unnumbered_name_asks_once_per_publisher_season():
    """没写季号的文件，每一条对照都是一种读法，一种一问。

    ``第 49 集`` 在两条装饰性对照下都还是第 49 集，加上「就是本剧第 49 集」
    那一读，三种读法指向同一集——问一次就够，不是三次。
    """

    rows = build_preview(
        [video("吞噬星空 第49集.mp4")], wanted(49), TITLES, DECORATIVE_SEASONS,
    )
    assert [row["status"] for row in rows] == ["season_unknown"]
    assert rows[0]["note"] == "文件名没写季号，请确认是否属于这一季"


def test_a_whole_publisher_season_in_one_file_is_still_unsplittable():
    """整季合并包也要翻译过再判——否则它连「拆不开」都说不出来。"""

    rows = build_preview(
        [video("吞噬星空 S03E01-E59 合集.mkv")], wanted(155), TITLES, PUBLISHER_S3,
    )
    assert rows[0]["status"] == "merged"
    assert "无法拆分" in rows[0]["note"]


def test_an_episode_the_pack_does_not_carry_is_still_a_row():
    rows = build_preview([video("吞噬星空 第85集.mp4")], wanted(85, 86), TITLES)
    assert [row["episode"] for row in rows] == [85, 86]
    assert rows[1]["status"] == "missing"
    assert rows[1]["note"] == "这个包里没有这一集"


def test_a_non_video_file_is_never_matched():
    rows = build_preview(
        [video("吞噬星空 第85集.ass"), video("吞噬星空 第85集.nfo")],
        wanted(85),
        TITLES,
    )
    assert rows[0]["status"] == "missing"


def test_walk_reads_every_page_and_only_descends_folders_that_name_the_work(monkeypatch):
    client = Pan115Client("drive-walk", "115", {"cookie": "UID=test"})
    seen = []

    async def request(method, url, **kwargs):
        params = kwargs.get("params") or {}
        cid, offset = params.get("cid"), int(params.get("offset") or 0)
        seen.append((cid, offset))
        if cid == "0":
            return reply({"state": True, "data": [
                {"cid": "kept", "n": "吞噬星空 4K"},
                {"cid": "other", "n": "斗破苍穹"},
            ]})
        if cid == "kept" and offset == 0:
            # 满页要继续翻，不能只读第一页。
            return reply({"state": True, "data": [
                {"fid": f"f{index}", "n": f"吞噬星空 第{index}集.mp4", "s": index}
                for index in range(100)
            ]})
        if cid == "kept":
            return reply({"state": True, "data": [
                {"fid": "f100", "n": "吞噬星空 第100集.mp4", "s": 100},
            ]})
        return reply({"state": True, "data": []})

    monkeypatch.setattr(client, "_request", request)
    result = asyncio.run(client.walk_share(
        "https://115.com/s/pack?password=1234",
        names_work=lambda name: names_work(name, TITLES),
    ))
    assert result["truncated"] is None
    assert len(result["files"]) == 101
    assert result["files"][0]["parents"] == ["吞噬星空 4K"]
    # 前两层无条件读，所以 other 也被打开了；再深就只有对上剧名的才继续。
    assert ("kept", 100) in seen
    assert result["directoriesVisited"] == 3


def test_walk_stops_at_its_budget_and_says_the_result_may_be_partial(monkeypatch):
    client = Pan115Client("drive-walk-budget", "115", {"cookie": "UID=test"})

    async def request(method, url, **kwargs):
        params = kwargs.get("params") or {}
        return reply({"state": True, "data": [
            {"cid": f"{params.get('cid')}-{index}", "n": "吞噬星空"}
            for index in range(3)
        ]})

    monkeypatch.setattr(client, "_request", request)
    result = asyncio.run(client.walk_share(
        "https://115.com/s/pack?password=1234",
        names_work=lambda name: names_work(name, TITLES),
        max_directories=5,
    ))
    assert result["truncated"] == "directory_limit"
    assert result["directoriesVisited"] == 5


def engine_for(tmp_path):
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
    engine = PipelineEngine(
        conn, SubscriptionRepo(conn), CloudDriveRepo(conn), config, None, SimpleNamespace(send=AsyncMock()),
    )
    # 确认这一步不碰 115，云盘只需要有个身份。
    engine._drive = lambda drive_id: ({"id": "drive", "name": "115"}, None)
    from current_pipeline import configure_delivery
    configure_delivery(engine, tmp_path)
    return conn, engine


def commit_scanned_pack(engine, subscription_id, url, selections):
    from app.job_center.store import JobStore
    from app.services.episode_identity.manual_preview import save_preview
    subscription = next(sub for sub in engine.subscription_repo.fetch_all() if sub['id'] == subscription_id)
    jobs = JobStore(engine.conn)
    job = jobs.enqueue(module='resources',kind='share_cherry_pick',title='scan',source='manual',
        target_type='subscription',target_id=subscription_id,mode='share',metadata={'url':url})['job']
    files = [{'fileId': 'fid-' + str(n), 'parents': ['吞噬星空'], 'name': f'吞噬星空.S01E{n}.mkv','size':900}
             for n in (85,86,87)]
    with engine.conn:
        engine.conn.execute('BEGIN IMMEDIATE')
        save_preview(engine.conn, subscription, job['id'],url,'drive',files,True,lambda:None)
    jobs.finish(job['id'],'succeeded','done')
    return engine.commit_manual_pack(subscription_id,url,selections)


def waiting_subscription(engine, episodes=(85, 86, 87)):
    subscription = {
        "id": "sub-pack", "title": "吞噬星空", "original_title": "Swallowed Star",
        "tmdb_id": 12345, "season": 1, "kind": "tv", "enabled": True,
        "start_episode": 1, "category": "动漫", "aliases": "",
        "first_air_date": "2020-12-26",
    }
    subscription["id"] = SubscriptionRepo(engine.conn).add(subscription)["id"]
    tasks = []
    for episode in episodes:
        task, _ = engine.store.create_task(subscription, 1, episode)
        engine.store.transition(task["id"], TaskState.SEARCHING, "search", "开始检索")
        tasks.append(engine.store.transition(
            task["id"], TaskState.WAITING_RESOURCE, "search", "没有找到资源",
        ))
    return subscription, tasks


def test_only_waiting_episodes_can_be_filled_from_a_pack(tmp_path):
    _, engine = engine_for(tmp_path)
    subscription, tasks = waiting_subscription(engine)
    engine.store.transition(
        tasks[0]["id"], TaskState.CANCELLED, "search", "手动取消",
    )
    gaps = engine.manual_pack_gaps(subscription["id"])
    assert [gap["episode"] for gap in gaps] == [86, 87]


def test_confirming_a_pack_queues_one_receive_for_the_chosen_files_only(tmp_path):
    _, engine = engine_for(tmp_path)
    subscription, tasks = waiting_subscription(engine)
    result = commit_scanned_pack(engine,
        subscription["id"], "https://115.com/s/pack?password=1234",
        [
            {"taskId": tasks[0]["id"], "fileId": "fid-85", "fileName": "第85集.mp4"},
            {"taskId": tasks[1]["id"], "fileId": "fid-86", "fileName": "第86集.mp4"},
        ],
    )
    assert result["episodeCount"] == 2
    # 每部作品收进自己的目录，跟检索流程走的是同一套命名。
    assert result["targetDir"] == "/incoming/吞噬星空 (2020) {tmdb-12345}"

    transfer = engine.store.get_transfer(result["transferId"])
    # 还没有人向 115 发过请求：引擎自己的转存步骤才是唯一的发起者。
    assert transfer["state"] == "pending"
    assert transfer["selected_file_ids"] == ["fid-85", "fid-86"]

    for task in tasks[:2]:
        current = engine.store.get_task(task["id"])
        assert current["state"] == TaskState.PENDING_TRANSFER.value
        # 人看过内容才点的确认，链接健康度没有什么可再决定的。
        assert current["forced_candidate_id"] == current["selected_candidate_id"]
        assert current["transfer_job_id"] == result["transferId"]
    assert engine.store.get_task(tasks[2]["id"])["state"] == (
        TaskState.WAITING_RESOURCE.value
    )
    scoped = engine.conn.execute("SELECT task_id FROM episode_manual_source_scope").fetchall()
    assert {row[0] for row in scoped} == {task["id"] for task in tasks[:2]}



def test_the_pasted_access_code_reaches_the_transfer(tmp_path):
    _, engine = engine_for(tmp_path)
    subscription, tasks = waiting_subscription(engine)
    commit_scanned_pack(engine,
        subscription["id"], "https://115.com/s/pack?password=1234",
        [{"taskId": tasks[0]["id"], "fileId": "fid-85", "fileName": "第85集.mp4"}],
    )
    # 检索出来的候选把访问码存在来源上，人工粘的这条没有来源——访问码只写在
    # 链接自己身上。转存链路只读 transfer_url，丢了这一段，115 会拿「请输入
    # 访问码」把整次补集挡回来，而且看不出是访问码的问题。
    candidate = engine.store.selected_candidate(tasks[0]["id"])
    assert candidate["access_code"] == "1234"
    assert "1234" in candidate["transfer_url"]


def test_a_sibling_episode_is_told_what_115_actually_refused(tmp_path):
    _, engine = engine_for(tmp_path)
    subscription, tasks = waiting_subscription(engine)
    result = commit_scanned_pack(engine,
        subscription["id"], "https://115.com/s/pack?password=1234",
        [
            {"taskId": tasks[0]["id"], "fileId": "fid-85", "fileName": "第85集.mp4"},
            {"taskId": tasks[1]["id"], "fileId": "fid-86", "fileName": "第86集.mp4"},
        ],
    )
    engine.store.update_transfer(
        result["transferId"], state="failed", failure_code="share_receive_rejected",
    )
    # 一个分享由一条转存记录承载，所以同批的其余几集都会走到这里读它的结果。
    # 以前四种失败共用「115 已提示存在原转存」一句——只有 duplicate_unresolved
    # 真是那个意思，其余三种是替兄弟任务转述了一句 115 从没说过的话。
    asyncio.run(engine._submit_transfer(engine.store.get_task(tasks[1]["id"])))
    sibling = engine.store.get_task(tasks[1]["id"])
    assert sibling["failure_code"] == "share_receive_rejected"
    assert "拒绝了同一分享的转存请求" in sibling["failure_detail"]
    assert "原转存" not in sibling["failure_detail"]


def test_replacing_a_failed_receive_keeps_the_episodes_that_were_picked(tmp_path):
    _, engine = engine_for(tmp_path)
    subscription, tasks = waiting_subscription(engine)
    url = "https://115.com/s/pack?password=1234"
    first = commit_scanned_pack(engine,
        subscription["id"], url,
        [
            {"taskId": tasks[0]["id"], "fileId": "fid-85", "fileName": "第85集.mp4"},
            {"taskId": tasks[1]["id"], "fileId": "fid-86", "fileName": "第86集.mp4"},
        ],
    )
    engine.store.update_transfer(
        first["transferId"], state="failed", failure_code="access_code_invalid",
    )
    target_dir = engine._transfer_target_dir(tasks[0])
    replacement = engine.store.find_or_create_transfer(
        tasks[0]["id"], url, "drive", target_dir,
    )
    # 换一条转存记录重来，人挑的那两集要跟着走。名单丢了，重试就悄悄放大成
    # 整包转存——用户挑的那一下白挑了。
    assert replacement["id"] != first["transferId"]
    assert replacement["selected_file_ids"] == ["fid-85", "fid-86"]


def test_the_same_pack_can_fill_more_episodes_until_it_is_submitted(tmp_path):
    _, engine = engine_for(tmp_path)
    subscription, tasks = waiting_subscription(engine)
    url = "https://115.com/s/pack?password=1234"
    first = commit_scanned_pack(engine,
        subscription["id"], url,
        [{"taskId": tasks[0]["id"], "fileId": "fid-85", "fileName": "第85集.mp4"}],
    )
    second = commit_scanned_pack(engine,
        subscription["id"], url,
        [{"taskId": tasks[1]["id"], "fileId": "fid-86", "fileName": "第86集.mp4"}],
    )
    assert second["transferId"] == first["transferId"]
    transfer = engine.store.get_transfer(first["transferId"])
    assert transfer["selected_file_ids"] == ["fid-85", "fid-86"]

    engine.store.update_transfer(first["transferId"], state="transferring")
    with pytest.raises(TransferAlreadySubmittedError):
        commit_scanned_pack(engine,
            subscription["id"], url,
            [{"taskId": tasks[2]["id"], "fileId": "fid-87", "fileName": "第87集.mp4"}],
        )
    assert engine.store.get_task(tasks[2]["id"])["state"] == (
        TaskState.WAITING_RESOURCE.value
    )


def test_a_whole_pack_receive_in_flight_is_not_narrowed_by_a_manual_pick(tmp_path):
    _, engine = engine_for(tmp_path)
    subscription, tasks = waiting_subscription(engine)
    url = "https://115.com/s/pack?password=1234"
    # 检索流程排下的整包转存：没有选中文件，意味着整包都要。
    engine.store.find_or_create_transfer(
        tasks[0]["id"], url, "drive", engine._transfer_target_dir(tasks[0]),
    )
    with pytest.raises(TransferAlreadySubmittedError):
        commit_scanned_pack(engine,
            subscription["id"], url,
            [{"taskId": tasks[1]["id"], "fileId": "fid-86", "fileName": "第86集.mp4"}],
        )


def test_an_episode_that_moved_on_cannot_be_committed(tmp_path):
    _, engine = engine_for(tmp_path)
    subscription, tasks = waiting_subscription(engine)
    engine.store.transition(
        tasks[0]["id"], TaskState.CANCELLED, "search", "手动取消",
    )
    with pytest.raises(ValueError):
        commit_scanned_pack(engine,
            subscription["id"], "https://115.com/s/pack?password=1234",
            [{"taskId": tasks[0]["id"], "fileId": "fid-85", "fileName": "第85集.mp4"}],
        )


def test_retrying_one_episode_brings_the_whole_hand_picked_group_back(tmp_path):
    _, engine = engine_for(tmp_path)
    subscription, tasks = waiting_subscription(engine)
    result = commit_scanned_pack(engine,
        subscription["id"], "https://115.com/s/pack?password=1234",
        [
            {"taskId": tasks[0]["id"], "fileId": "fid-85", "fileName": "第85集.mp4"},
            {"taskId": tasks[1]["id"], "fileId": "fid-86", "fileName": "第86集.mp4"},
            {"taskId": tasks[2]["id"], "fileId": "fid-87", "fileName": "第87集.mp4"},
        ],
    )
    engine.store.update_transfer(
        result["transferId"], state="failed", failure_code="share_receive_rejected",
    )
    for task in tasks:
        engine.store.fail(
            task["id"], "transfer", "share_receive_rejected",
            "115 拒绝了转存请求", True, TaskState.PENDING_TRANSFER,
        )

    engine.store.retry(tasks[1]["id"])

    # 一次补集是一条链接、一次转存，重试当然要整组一起回来。以前只有被点的
    # 那一集回到待转存，其余各集被放去 waiting_resource 等资源库把它们接回
    # 去——可人工粘的链接从不进资源库，没有人会来接，那几集就永远留在了外面。
    states = [engine.store.get_task(task["id"])["state"] for task in tasks]
    assert states == [TaskState.PENDING_TRANSFER.value] * 3

    leader = engine.store.get_task(tasks[1]["id"])
    siblings = [engine.store.get_task(tasks[index]["id"]) for index in (0, 2)]
    # 只有被点的那一集去核验旧转存并向 115 提交；其余各集晚一步醒来，挂上它
    # 建出来的那条转存，115 仍然只被请求一次。
    assert leader["retry_transfer_id"] == result["transferId"]
    assert all(sibling["retry_transfer_id"] is None for sibling in siblings)
    assert all(sibling["next_run_at"] > leader["next_run_at"] for sibling in siblings)
    assert all(not task["failure_code"] for task in [leader, *siblings])


def test_a_sibling_woken_after_the_retry_joins_the_same_transfer(tmp_path):
    _, engine = engine_for(tmp_path)
    subscription, tasks = waiting_subscription(engine)
    url = "https://115.com/s/pack?password=1234"
    result = commit_scanned_pack(engine,
        subscription["id"], url,
        [
            {"taskId": tasks[0]["id"], "fileId": "fid-85", "fileName": "第85集.mp4"},
            {"taskId": tasks[1]["id"], "fileId": "fid-86", "fileName": "第86集.mp4"},
        ],
    )
    engine.store.update_transfer(
        result["transferId"], state="failed", failure_code="share_receive_rejected",
    )
    for task in tasks[:2]:
        engine.store.fail(
            task["id"], "transfer", "share_receive_rejected",
            "115 拒绝了转存请求", True, TaskState.PENDING_TRANSFER,
        )
    engine.store.retry(tasks[0]["id"])

    # 领头的那一集先跑，旧记录作废、替换的转存建出来并被 115 接受。
    engine.store.update_transfer(
        result["transferId"], state="cancelled", receive_phase="superseded",
        failure_code="superseded_by_manual_retry",
    )
    target_dir = engine._transfer_target_dir(tasks[0])
    replacement = engine.store.find_or_create_transfer(
        tasks[0]["id"], url, "drive", target_dir,
    )
    engine.store.update_transfer(replacement["id"], state="transferring")

    # 兄弟集这时才醒来。它不该再向 115 提交一次，也不该被挡回失败——挂上同一
    # 条转存，等它出结果就是了。
    asyncio.run(engine._submit_transfer(engine.store.get_task(tasks[1]["id"])))
    sibling = engine.store.get_task(tasks[1]["id"])
    assert sibling["state"] == TaskState.TRANSFERRING.value
    assert sibling["transfer_job_id"] == replacement["id"]
    assert engine.store.get_transfer(replacement["id"])["selected_file_ids"] == [
        "fid-85", "fid-86",
    ]


def test_a_finished_receive_wins_over_the_failure_that_came_before_it(tmp_path):
    _, engine = engine_for(tmp_path)
    subscription, tasks = waiting_subscription(engine)
    url = "https://115.com/s/pack?password=1234"
    first = commit_scanned_pack(engine,
        subscription["id"], url,
        [{"taskId": tasks[0]["id"], "fileId": "fid-85", "fileName": "第85集.mp4"}],
    )
    # 同一条链接先失败过一次，后来又转存成功了——文件已经在目标目录里。
    engine.store.update_transfer(
        first["transferId"], state="failed",
        failure_code="share_unavailable_uncertain",
    )
    target_dir = engine._transfer_target_dir(tasks[0])
    done = engine.store.find_or_create_transfer(
        tasks[0]["id"], url, "drive", target_dir,
        reuse_unconfirmed_failure=False,
    )
    engine.store.update_transfer(
        done["id"], state="completed",
        discovered_files=[{"id": "fid-86", "name": "第86集.mp4", "size": 100}],
    )

    picked = engine.store.find_or_create_transfer(
        tasks[1]["id"], url, "drive", target_dir,
    )
    # 未确认的失败可以被重试接手，但旁边已经有一条成功的记录时它就只是履历。
    # 选中它，后来的每一集都会读到一句「没有确认成功」，而现成的结果就在隔壁。
    assert picked["id"] == done["id"]
    assert picked["state"] == "completed"


def test_a_selection_made_for_someone_else_is_not_carried_over(tmp_path):
    """替换转存时，不继承一份显然不是这一组人挑的文件名单。

    人挑的名单要跟着重试走（见上一个用例），可名单是一集一集攒起来的：先为
    85 挑了一个文件，86、87 后来才并进同一条转存。这时候名单比挂在上面的任务
    还短，它说的是别人。带着它去替换，115 照单只收那一个文件，86、87 再在结果
    里找不到自己的一集——白发一次请求，还得到一个「未找到匹配文件」。
    """

    _, engine = engine_for(tmp_path)
    subscription, tasks = waiting_subscription(engine)
    url = "https://115.com/s/pack?password=1234"
    narrow = commit_scanned_pack(engine,
        subscription["id"], url,
        [{"taskId": tasks[0]["id"], "fileId": "fid-85", "fileName": "第85集.mp4"}],
    )
    target_dir = engine._transfer_target_dir(tasks[0])
    for task in tasks[1:]:
        engine.store.find_or_create_transfer(task["id"], url, "drive", target_dir)
    assert engine.store.get_transfer(narrow["transferId"])["selected_file_ids"] == [
        "fid-85",
    ]

    engine.store.update_transfer(
        narrow["transferId"], state="cancelled",
        failure_code="superseded_by_manual_retry",
    )
    replacement = engine.store.find_or_create_transfer(
        tasks[2]["id"], url, "drive", target_dir,
    )
    assert replacement["id"] != narrow["transferId"]
    # 宁可整包收下，也好过照着别人的名单收。
    assert not replacement["selected_file_ids"]


def test_a_hand_picked_file_gets_compared_not_rubber_stamped(tmp_path):
    """人工链接的四个匹配标志从前是硬写的 1，现在照实比对。

    标志描述的是「自动比对得出了什么」。硬写 1 等于替一次没发生的比对签字，
    界面上一排勾——八仙那次正是这么一路绿灯，转存回来一部《遮天》。
    """

    _, engine = engine_for(tmp_path)
    subscription, tasks = waiting_subscription(engine)
    commit_scanned_pack(engine,
        subscription["id"], "https://115.com/s/pack?password=1234",
        [
            {"taskId": tasks[0]["id"], "fileId": "fid-85",
             "fileName": "吞噬星空.S01E85.2160p.mp4"},
            {"taskId": tasks[1]["id"], "fileId": "fid-86",
             "fileName": "遮天.2023.S01E179.mp4"},
        ],
    )

    named = engine.store.selected_candidate(tasks[0]["id"])
    assert (named["title_matched"], named["episode_matched"]) == (1, 1)
    assert named["high_confidence"] == 1

    # 名字明说是另一部剧的第 179 集：剧名和集号都对不上，高可信自然也没有。
    # 季号那一栏照实记 1——文件名确实写着 S01，标志说的是比对结果，不是结论。
    stranger = engine.store.selected_candidate(tasks[1]["id"])
    assert (stranger["title_matched"], stranger["episode_matched"]) == (1, 1)
    assert "吞噬星空" in stranger["title"]  # The server observed this name regardless of browser input.


def test_a_whole_share_with_no_file_names_claims_no_match(tmp_path):
    """整条链接补集时手上没有任何文件名，没有证据就四个都记 0。"""

    _, engine = engine_for(tmp_path)
    subscription, tasks = waiting_subscription(engine)
    with pytest.raises(ValueError, match="原始目录扫描"):
        engine.store.attach_manual_candidate(
            tasks[0]["id"], "https://115.com/s/whole?password=1234",
            subscription["title"], work_title=subscription["title"],
        )
    assert engine.store.selected_candidate(tasks[0]["id"]) is None


def test_a_pack_that_writes_its_season_answers_before_the_transfer():
    """包里的文件名写着 S03E09——转存前就问得出「这是第几季」。

    生产上那 759 MB 就是这么白转的：标题只有「一念永恒（第9集）」，季号是系
    统填的第 1 季，而包里的文件名一直写着 S03E09，转存前读得到。
    """

    coverage, why = coverage_from_names(
        ["一念永恒.Yi.Nian.Yong.Heng.S03E09.2024.2160p.WEB-DL.H265.DDP2.0-ZeroTV.mkv"],
        ["一念永恒"],
    )
    assert coverage == {"season": 3, "episodes": [9]}
    assert "第 3 季" in why


def test_a_name_without_a_season_stays_unknown():
    """名字给了集号却没给季号——那就还是不知道，一个字都不补。

    标题解析当初就是在这一步编出第 1 季的，实测三次全错。``episode_span``
    返回 ``None`` 而不是 1，这里原样保留那个「不知道」。
    """

    coverage, why = coverage_from_names(["一念永恒 第9集.mkv"], ["一念永恒"])
    assert coverage is None
    assert "没写季号" in why


def test_a_pack_whose_files_disagree_answers_nothing():
    """一个包里的文件各说各的季——这种答案不能用，交给人。"""

    coverage, why = coverage_from_names(
        ["一念永恒 S01E09.mkv", "一念永恒 S03E09.mkv"], ["一念永恒"],
    )
    assert coverage is None
    assert "各说各的" in why


def test_another_show_in_the_same_pack_does_not_answer_for_this_one():
    """一个分享装两部剧时，别人的季号不能替这部剧作证。"""

    coverage, _ = coverage_from_names(
        ["遮天 S02E119.mkv", "一念永恒 S03E09.mkv"], ["一念永恒"],
    )
    assert coverage == {"season": 3, "episodes": [9]}


def test_a_traditional_spelling_is_the_same_show():
    """分享里写繁体、订阅写简体，差一个字也是同一部剧。

    生产上 2026-09-08：包里是 ``一念永恆 S03E59.mp4``，订阅叫「一念永恒」。
    ``episode_span`` 把 S03E59 读得一点不差，标题这一关却判它「不是这部剧」，
    于是整个包被当成读不出季集，任务停在了转存前。
    """

    assert names_work("一念永恆 S03E59.mp4", ["一念永恒"])
    assert names_work("一念永恒 S03E59.mp4", ["一念永恒"])
    # 简体订阅名折过之后还是自己，别的剧照旧不认。
    assert not names_work("遮天 EP119.mp4", ["一念永恒"])
    assert names_work("swallowed.star.s01e85.mkv", ["swallowed star"])


def test_a_pack_holding_only_another_show_says_so():
    """「包里的视频都不是这部剧」和「名字里读不出季集」是两回事。

    停下来问人的时候，人要看的正是这个区别：前者说明选错了源，后者说明这个包
    的名字不够写。
    """

    coverage, why = coverage_from_names(["遮天 EP119.mp4"], ["一念永恒"])
    assert coverage is None
    assert why == "包里 1 个视频文件，名字都不是这部剧"

    # 混装时，本剧那个文件仍旧作数——繁体也一样。
    assert coverage_from_names(
        ["一念永恆 S03E59.mp4", "遮天 EP119.mp4"], ["一念永恒"],
    )[0] == {"season": 3, "episodes": [59]}


def test_share_file_span_uses_leaf_claim_and_conservative_bracket_coordinates():
    assert episode_span('/VisionQuest.S01E03-04/VisionQuest.S01E03.mp4') == (1, 3, 3)
    assert episode_span('[GM-Team][一念永恒 第4季][2026][12][1080P].mp4') == (4, 12, 12)
    assert episode_span('[GM-Team][遮天][2023][186][HEVC].mkv') == (None, 186, 186)
    assert episode_span('[GM-Team][剧集][03-04 Fin].mkv') == (None, 3, 4)
    for name in ['[2023]', '[720]', '[4K]', '[10bit]', '[1-2季]', '[03][04]']:
        assert episode_span(name + '.mkv') is None
