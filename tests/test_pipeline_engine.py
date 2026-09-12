import asyncio
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

import pytest

from app.config import AppConfig, AppPaths
from app.db import CloudDriveRepo, Database, MediaServerRepo, SubscriptionRepo
from app.domain import (
    STATE_LABELS,
    TaskState,
    observed_season_from_files,
    resource_url_hash,
)
from app.job_center import JobCenter
from app.profiling import TIMINGS
from app.services.season_alias import AliasCandidate
from app.pipeline_store import iso, utcnow
from app.services.pan115 import (
    CloudFile,
    Pan115AccessCodeError,
    Pan115DirectoryError,
    Pan115DirectoryResponseError,
    Pan115ShareInvalidError,
    Pan115ShareNotReceivableError,
    Pan115ShareReceiveRejectedError,
    Pan115ShareUncertainError,
)
from app.services.pan115_guard import (
    Pan115CircuitOpenError,
    Pan115CredentialError,
    Pan115PermanentError,
    Pan115TransientError,
)
from app.services.pansou import PansouSearchEngine, PansouSearchError, ResourceHit
import app.services.pipeline as pipeline_module
from app.services.pipeline import PipelineEngine, next_local_cron, parse_iso
from app.services.strm import parse_redirect_url, verify_signature


def test_next_local_cron_uses_local_wall_clock():
    local = ZoneInfo("Asia/Shanghai")
    current = datetime(2026, 8, 5, 11, 0, tzinfo=timezone.utc).astimezone(local)
    assert next_local_cron("15 */12 * * *", current) == datetime(
        2026, 8, 6, 0, 15, tzinfo=local
    )


def engine_for(tmp_path):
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
    config = AppConfig(
        tempDir="/incoming",
        targetDir="/Media",
        localMediaRoot=str(tmp_path / "media"),
        redirectBaseURL="https://media.example.com",
        pansouAPIAddress="http://pansou.invalid",
    )
    engine = PipelineEngine(
        conn,
        SubscriptionRepo(conn),
        CloudDriveRepo(conn),
        MediaServerRepo(conn),
        config,
        None,
        SimpleNamespace(send=AsyncMock()),
    )
    return conn, engine


def movie_subscription(identifier="movie-sub"):
    return {
        "id": identifier,
        "title": "测试电影",
        "original_title": "Test Movie",
        "tmdb_id": 901,
        "season": None,
        "kind": "movie",
        "enabled": True,
        "start_episode": 1,
        "category": "电影",
        "aliases": "",
    }


def park_at_manual_selection(engine, task, subscription):
    """把任务摆到待人工选源，带着一份完整的候选快照。

    ``_search`` 现在一律自动选排序第一名，不再有停在这里的路径。人工选源这个
    状态本身还在——候选全被自动排除时检索会停在这里，人也可以自己点刷新——所以
    要测它就得自己把状态摆好，而不是指望检索停下来。
    """

    engine.store.replace_candidates(
        task["id"], engine._local_catalog_candidates(task, subscription)
    )
    engine.store.transition(task["id"], TaskState.SEARCHING, "search", "开始检索")
    return engine.store.transition(
        task["id"], TaskState.AWAITING_SELECTION, "search", "等待人工确认",
    )


def test_selected_event_uses_current_cdn_share_url_with_access_code(tmp_path):
    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("canonical-event")
    engine.subscription_repo.add(subscription)
    resource_id, origin_id = engine.resources.ingest(
        "pansou", "测试电影 2026 1080p https://115.com/s/old-share",
        "https://115cdn.com/s/old-share", source_key="canonical:event",
        source_name="PanSou", access_code="8888",
    )
    task, _ = engine.store.create_task(subscription, 0, 0)
    engine.store.replace_candidates(task["id"], [{
        "title": "测试电影 2026",
        "url": "https://115.com/s/old-share",
        "resource_id": resource_id,
        "origin_id": origin_id,
        "share_hash": engine.resources.conn.execute(
            "SELECT share_hash FROM resource_item WHERE id = ?", (resource_id,)
        ).fetchone()["share_hash"],
        "high_confidence": True,
        "title_matched": True,
    }])
    engine.store.transition(task["id"], TaskState.SEARCHING, "search", "开始检索")
    candidate = engine.store.candidates(task["id"])[0]
    assert candidate["access_code"] == "8888"
    assert candidate["shareURL"] == "https://115cdn.com/s/old-share?password=8888"
    engine.store.select_candidate(task["id"], candidate["id"])
    event = engine.store.events(task["id"])[-1]
    assert event["shareUrl"] == "https://115cdn.com/s/old-share?password=8888"
    assert event["accessCode"] == "8888"
    assert "115.com/s/old-share" not in (event["detail"] or "")
    conn.close()


def test_waiting_for_a_resource_says_so_once_however_long_it_waits(tmp_path):
    """一直没资源，时间线上就只有一句「资源库暂无」。

    唤醒—重查—还是没有，这一圈状态确实动了，但对着时间线的人来说什么都没发
    生。原来每圈记 3 条，等一部周更番的下一集能等几十天：正式库里这三句话占
    了 pipeline_event 全表的 99.5%（43.5 万行里的 43.4 万行），单个任务最多的
    有 16713 行，光索引就吃掉 200 MB。
    """

    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("patient")
    subscription.update({"kind": "tv", "tmdb_id": 904, "category": "剧集"})
    engine.subscription_repo.add(subscription)
    task, _ = engine.store.create_task(subscription, 1, 7)

    for _ in range(6):
        asyncio.run(engine._search(engine.store.get_task(task["id"])))
        assert engine.store.get_task(task["id"])["state"] == \
            TaskState.WAITING_RESOURCE.value
        # 资源库进了新东西，把等着的任务都叫起来再看一眼。
        engine.store.wake_waiting_resources(904, "tv", 1)

    details = [event["detail"] for event in engine.store.events(task["id"])]
    assert details.count(engine._NO_LOCAL_RESOURCE) == 1
    assert "开始检索本地统一资源库" not in details
    assert "资源库已新增或完成分类，重新匹配本地资源" not in details
    conn.close()


def _guessed_season_setup(tmp_path):
    """一部有「翻不动的发布组季号」的剧，外加一条季号靠兜底猜出来的候选。"""

    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("gate")
    subscription.update({
        "kind": "tv", "tmdb_id": 107371, "title": "一念永恒",
        "original_title": None, "season": 1, "category": "剧集",
    })
    engine.subscription_repo.add(subscription)
    # 「更新至59集」——标题里一个季号都没写，第 1 季是解析凭空造的。生产上这
    # 一份包里装的是第 3 季，8.5 GB 转回来一集也对不上。
    engine.resources.ingest(
        "pansou", "一念永恒 更新至59集",
        "https://115cdn.com/s/gate-guessed?password=1234",
        source_key="pipeline:gate", access_code="1234",
    )
    engine.resources.classify_for_subscription(
        dict(engine.subscription_repo.fetch_all(True)[0])
    )
    return conn, engine, subscription


def test_a_guessed_season_is_no_longer_stopped_at_search(tmp_path):
    """季号是系统填的，选源阶段不再拦——判据挪到了转存前。

    这里曾经拦过一道，判据是「这部剧还有没跟 TMDB 对上号的季」。那个条件挂错
    了地方：一部剧的季号刚全部对上号的那一刻，恰恰证明它两套编号不是一回事，
    最不该在这时候放行——生产上正是这么塌的，一次迁移让四段对照同时生效，五
    分钟后就转错了一个包；而八部一条对照都没有的剧反倒一路畅通。

    现在选源照常选，真正的判据在转存前：那时候读一眼包里的文件名就有答案，用
    不着在这里猜。
    """

    conn, engine, subscription = _guessed_season_setup(tmp_path)
    with conn:
        for episode in range(1, 53):
            conn.execute(
                """INSERT INTO tmdb_episode_cache
                   (tmdb_id, season, episode, air_date, aired, fetched_at)
                   VALUES (?, ?, ?, ?, 1, ?)""",
                (107371, 1, episode, "2020-08-12", iso(utcnow())),
            )
    stored = dict(engine.subscription_repo.fetch_all(True)[0])
    # 这部剧确实还有对不上号的季——曾经就是这个信号在拦人。
    assert engine.resources.pending_publisher_seasons(stored) == [1]

    task, _ = engine.store.create_task(stored, 1, 7)
    asyncio.run(engine._search(engine.store.get_task(task["id"])))

    task = engine.store.get_task(task["id"])
    assert task["state"] == TaskState.PENDING_TRANSFER.value
    assert engine.store.selected_candidate(task["id"]) is not None
    conn.close()


def _guessed_candidate(conn):
    """一条季号靠系统填出来的候选，share_hash 取库里那份真的。"""

    row = conn.execute("SELECT share_hash FROM resource_item").fetchone()
    url = "https://115cdn.com/s/gate-guessed?password=1234"
    return {
        "url": url, "transfer_url": url,
        "share_hash": str(row["share_hash"]), "season_guessed": 1,
    }


def _reads_right(engine, conn, task, names, error=None):
    """真实路径上这一步发生在「待转存」，测试也从那一格出发。"""

    engine.store.transition(task["id"], TaskState.SEARCHING, "search", "", quiet=True)
    engine.store.transition(
        task["id"], TaskState.PENDING_TRANSFER, "search", "", quiet=True,
    )
    client = SimpleNamespace(share_root_names=AsyncMock(
        side_effect=error, return_value=list(names or []),
    ))
    return asyncio.run(engine._season_reads_right(
        engine.store.get_task(task["id"]), _guessed_candidate(conn), client,
    ))


def test_the_pack_names_its_own_season_before_a_byte_is_spent(tmp_path):
    """转存前读一眼文件名：包里写着第 3 季，这一集就不该由它来填。

    生产上这一幕演过一遍——标题只写「一念永恒（第9集）」，系统当成第 1 季第 9
    集转了 759 MB 回来，包里是 S03E09，任务失败，文件留在 115 上没人认领。而
    那个 S03E09 就写在文件名里，转存**前**读得到：``share/snap`` 读回来的行既
    带 id 也带名字，转存那条路只要了 id。
    """

    conn, engine, _ = _guessed_season_setup(tmp_path)
    stored = dict(engine.subscription_repo.fetch_all(True)[0])
    task, _ = engine.store.create_task(stored, 1, 7)

    assert _reads_right(engine, conn, task, [
        "一念永恒.Yi.Nian.Yong.Heng.S03E07.2024.2160p.WEB-DL.H265.mkv",
    ]) is False

    task = engine.store.get_task(task["id"])
    assert task["state"] == TaskState.PENDING_SEARCH.value
    assert "转存前读到包里是第 3 季" in engine.store.events(task["id"])[-1]["detail"]
    # 真实季号记回了资源库，下一轮分类会把这条资源送去它真正该去的那几集——
    # 而不是等下一个任务再撞一次。
    origin = conn.execute(
        "SELECT observed_source, observed_coverage_json FROM resource_origin"
    ).fetchone()
    assert origin["observed_source"] == "share_names"
    assert '"season": 3' in origin["observed_coverage_json"]
    conn.close()


def test_a_season_the_alias_explains_is_not_a_mismatch(tmp_path):
    """包里第 3 季第 7 集、任务要第 1 季第 113 集——对照说这是同一集，照转。

    这道检查拦的是对不上的季号，不是「不一样」的季号。发布组的第 3 季就是
    TMDB 第 1 季的第 107 集起，两个坐标说的是同一集片子。
    """

    conn, engine, _ = _guessed_season_setup(tmp_path)
    now = iso(utcnow())
    with conn:
        conn.execute(
            """INSERT INTO season_alias
               (id, tmdb_id, media_kind, publisher_season, publisher_episode_from,
                tmdb_season, episode_offset, episode_span, state, source,
                applied_at, applied_by, created_at, updated_at)
               VALUES ('alias', 107371, 'tv', 3, 1, 1, 106, 59, 'active',
                       'tmdb_group', ?, 'auto', ?, ?)""",
            (now, now, now),
        )
    stored = dict(engine.subscription_repo.fetch_all(True)[0])
    task, _ = engine.store.create_task(stored, 1, 113)

    assert _reads_right(engine, conn, task, [
        "一念永恒.Yi.Nian.Yong.Heng.S03E07.2024.2160p.WEB-DL.H265.mkv",
    ]) is True
    conn.close()


def test_a_mismatch_under_an_alias_says_which_episodes_the_pack_really_holds(tmp_path):
    """对照说得通、可包里就是没有这一集——那句话得写成人看得懂的编号。

    发布组第 3 季第 20 集是本剧第 126 集，任务要第 113 集。只写「包里是第 3 季」
    等于让人自己去算偏移；把翻过来的编号也写上，一眼就知道差在哪儿。
    """

    conn, engine, _ = _guessed_season_setup(tmp_path)
    now = iso(utcnow())
    with conn:
        conn.execute(
            """INSERT INTO season_alias
               (id, tmdb_id, media_kind, publisher_season, publisher_episode_from,
                tmdb_season, episode_offset, episode_span, state, source,
                applied_at, applied_by, created_at, updated_at)
               VALUES ('alias', 107371, 'tv', 3, 1, 1, 106, 59, 'active',
                       'tmdb_group', ?, 'auto', ?, ?)""",
            (now, now, now),
        )
    stored = dict(engine.subscription_repo.fetch_all(True)[0])
    task, _ = engine.store.create_task(stored, 1, 113)

    assert _reads_right(engine, conn, task, [
        "一念永恒.Yi.Nian.Yong.Heng.S03E20.2024.2160p.WEB-DL.H265.mkv",
    ]) is False

    detail = engine.store.events(task["id"])[-1]["detail"]
    assert "转存前读到包里是第 3 季（S03E20）" in detail
    assert "按已生效的对照相当于 S01E126" in detail


def test_without_an_alias_the_line_stays_as_short_as_it_was(tmp_path):
    """没有对照就没什么可翻的，那半句话不该凭空长出来。"""

    conn, engine, _ = _guessed_season_setup(tmp_path)
    stored = dict(engine.subscription_repo.fetch_all(True)[0])
    task, _ = engine.store.create_task(stored, 1, 7)

    assert _reads_right(engine, conn, task, [
        "一念永恒.Yi.Nian.Yong.Heng.S03E07.2024.2160p.WEB-DL.H265.mkv",
    ]) is False

    detail = engine.store.events(task["id"])[-1]["detail"]
    assert "按已生效的对照" not in detail


def test_a_pack_that_never_says_its_season_goes_to_a_person(tmp_path):
    """文件名也没写季号——那就还是不知道，交给人，别接着猜。

    ``episode_span`` 在名字没写季号时返回 ``None`` 而不是 1，这里原样保留那个
    「不知道」。标题解析当初就是在这一步编出第 1 季的，实测三次全错。
    """

    conn, engine, _ = _guessed_season_setup(tmp_path)
    stored = dict(engine.subscription_repo.fetch_all(True)[0])
    task, _ = engine.store.create_task(stored, 1, 7)

    assert _reads_right(engine, conn, task, ["一念永恒 第7集.mkv"]) is False

    task = engine.store.get_task(task["id"])
    assert task["state"] == TaskState.FAILED.value
    assert task["failure_code"] == "season_unknown"
    # 人一点重试，落在重新检索那一格——「待选源」从失败到不了，写进去只会让
    # 重试当场抛错。真要换一条源是另一条路：在这一集里指定，直奔待转存。
    assert task["resume_state"] == TaskState.PENDING_SEARCH.value
    detail = engine.store.events(task["id"])[-1]["detail"]
    assert "没写季号" in detail and "剧集映射" in detail
    conn.close()


def test_a_share_that_cannot_be_read_is_not_a_licence_to_transfer(tmp_path):
    """读不出分享内容，不等于「可以转」。

    这条资源的坐标本来就是系统填的，唯一能推翻它的证据又读不到，那就没有任何
    理由接着往下走。
    """

    conn, engine, _ = _guessed_season_setup(tmp_path)
    stored = dict(engine.subscription_repo.fetch_all(True)[0])
    task, _ = engine.store.create_task(stored, 1, 7)

    assert _reads_right(
        engine, conn, task, None,
        error=Pan115ShareUncertainError("115 未明确确认分享内容"),
    ) is False
    assert engine.store.get_task(task["id"])["state"] == TaskState.FAILED.value
    conn.close()


def test_a_title_that_states_its_season_is_never_read_twice(monkeypatch, tmp_path):
    """标题自己写了季号的资源，转存前不读分享——那笔请求没有理由花。

    这道检查只对「季号是系统填的」那一类生效。全库 1726 条 tv 资源里 136 条属
    于这一类，其余的坐标是资源自己写的，零回归。
    """

    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("stated")
    subscription.update({
        "kind": "tv", "tmdb_id": 229192, "title": "沧元图",
        "original_title": None, "season": 1, "category": "剧集",
    })
    engine.subscription_repo.add(subscription)
    engine.resources.ingest(
        "pansou", "沧元图 S01E07",
        "https://115cdn.com/s/stated-season?password=1234",
        source_key="pipeline:stated", access_code="1234",
    )
    stored = dict(engine.subscription_repo.fetch_all(True)[0])
    engine.resources.classify_for_subscription(stored)
    task, _ = engine.store.create_task(stored, 1, 7)
    asyncio.run(engine._search(engine.store.get_task(task["id"])))
    candidate = engine.store.selected_candidate(task["id"])
    assert not candidate["season_guessed"]

    monkeypatch.setattr(engine, "_pansou_check", AsyncMock(return_value={
        candidate["url_hash"]: {
            "state": "ok", "expires_at": iso(utcnow() + timedelta(hours=1)),
        }
    }))
    client = SimpleNamespace(
        share_root_names=AsyncMock(return_value=[]),
        ensure_dir_id=AsyncMock(return_value="incoming"),
        list=AsyncMock(return_value=[]),
        offload=AsyncMock(return_value={"accepted": True}),
    )
    monkeypatch.setattr(
        engine, "_default_drive", lambda: ({"id": "drive", "name": "115"}, client),
    )
    monkeypatch.setattr(
        engine, "_drive", lambda _id: ({"id": "drive", "name": "115"}, client),
    )
    asyncio.run(engine._submit_transfer(engine.store.get_task(task["id"])))
    client.share_root_names.assert_not_awaited()
    conn.close()


def test_waiting_says_the_resources_are_there_but_unmapped(tmp_path):
    """库里明明有，只是编号对不上——这时候还说「资源库暂无」，是在撒谎。

    《沧元图》那 10 条标着第 2 季的资源就躺在库里，``structured_search`` 按
    ``coverage.season = task.season`` 找，永远找不到它们。页面上一个字不提，人
    看不出该去点哪里。
    """

    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("unmapped")
    subscription.update({
        "kind": "tv", "tmdb_id": 202020, "title": "沧元图",
        "original_title": None, "season": 1, "category": "剧集",
    })
    engine.subscription_repo.add(subscription)
    engine.resources.ingest(
        "pansou", "沧元图 S02E01-E10",
        "https://115cdn.com/s/unmapped-season?password=1234",
        source_key="pipeline:unmapped", access_code="1234",
    )
    stored = dict(engine.subscription_repo.fetch_all(True)[0])
    engine.resources.classify_for_subscription(stored)
    assert engine.resources.pending_publisher_seasons(stored) == [2]

    task, _ = engine.store.create_task(stored, 1, 7)
    asyncio.run(engine._search(engine.store.get_task(task["id"])))

    assert engine.store.get_task(task["id"])["state"] == \
        TaskState.WAITING_RESOURCE.value
    detail = engine.store.events(task["id"])[-1]["detail"]
    assert detail != engine._NO_LOCAL_RESOURCE
    assert "1 条标着第 2 季的资源" in detail
    assert "剧集映射" in detail

    # 这句仍走原来那条去重：一条任务只说一次，不重演 pipeline_event 被复读撑到
    # 99.5% 那件事。
    engine.store.wake_waiting_resources(202020, "tv", 1)
    asyncio.run(engine._search(engine.store.get_task(task["id"])))
    assert [event["detail"] for event in engine.store.events(task["id"])].count(detail) == 1
    conn.close()


def test_confirmation_speeds_up_once_the_file_is_actually_there(monkeypatch, tmp_path):
    """文件没出现时 120 秒一轮，出现之后 30 秒一轮。

    这两轮问的不是同一件事。文件还没出现时问的是「115 认不认这单」，那要分钟
    级才看得出来——把这一档缩短过一次，三次检查落在十秒内，十分钟的窗口根本
    没打开，同一个季包上的每一集都跟着失败了。文件出现之后问的只是「大小还变
    不变」，那是本地目录快照的比对，而这几轮直接压在「这一集什么时候能看」
    上：正式环境上量过，发现文件之后还固定等了 4 分钟。
    """

    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("cadence")
    engine.subscription_repo.add(subscription)
    engine.resources.ingest(
        "pansou", "测试电影 Test Movie 2026 1080p",
        "https://115.com/s/cadence-share",
        source_key="pipeline:cadence", source_name="PanSou",
    )
    task, _ = engine.store.create_task(subscription, 0, 0)
    asyncio.run(engine._search(task))
    task = engine.store.get_task(task["id"])
    candidate = engine.store.selected_candidate(task["id"])
    monkeypatch.setattr(engine, "_pansou_check", AsyncMock(return_value={
        candidate["url_hash"]: {
            "state": "ok", "expires_at": iso(utcnow() + timedelta(hours=1)),
        }
    }))
    found = CloudFile(
        "cloud-file", "测试电影 2026.mkv", "/incoming/测试电影 2026.mkv",
        1024, False, pickcode="pick",
    )
    drive_client = SimpleNamespace(
        ensure_dir_id=AsyncMock(return_value="incoming"),
        list=AsyncMock(side_effect=[[], [], [found], [found], [found]]),
        offload=AsyncMock(return_value={"accepted": True}),
    )
    monkeypatch.setattr(
        engine, "_default_drive",
        lambda: ({"id": "drive", "name": "115"}, drive_client),
    )
    monkeypatch.setattr(
        engine, "_drive",
        lambda _drive_id: ({"id": "drive", "name": "115"}, drive_client),
    )
    asyncio.run(engine._submit_transfer(task))
    transfer_id = engine.store.get_task(task["id"])["transfer_job_id"]

    def poll(back_off_seconds):
        engine.store.update_transfer(
            transfer_id,
            last_checked_at=iso(utcnow() - timedelta(seconds=back_off_seconds)),
        )
        before = utcnow()
        asyncio.run(engine._confirm_transfer(engine.store.get_task(task["id"])))
        due = parse_iso(engine.store.get_task(task["id"])["next_run_at"])
        return round((due - before).total_seconds())

    # 目录还是空的：慢档。
    assert poll(121) == pytest.approx(120, abs=2)
    assert engine.store.get_transfer(transfer_id)["receive_phase"] != "discovered"

    # 这一轮看见文件了，下一轮就该 30 秒后。
    assert poll(121) == pytest.approx(30, abs=2)
    assert engine.store.get_transfer(transfer_id)["receive_phase"] == "discovered"

    # 只隔了 31 秒也照跑——下限跟着阶段降下来了，没有被顶回去。
    assert poll(31) == pytest.approx(30, abs=2)
    assert engine.store.get_transfer(transfer_id)["stable_observations"] == 1

    # 第三轮凑满两次一致，转存收尾。
    poll(31)
    assert engine.store.get_task(task["id"])["state"] == TaskState.PENDING_ORGANIZE.value
    conn.close()


def test_pipeline_movie_full_stage_workflow(monkeypatch, tmp_path):
    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription()
    engine.subscription_repo.add(subscription)
    engine.resources.ingest(
        "pansou",
        "测试电影 Test Movie 2026 1080p",
        "https://115.com/s/movie-share",
        source_key="pipeline:movie",
        source_name="PanSou",
    )
    task, _ = engine.store.create_task(subscription, 0, 0)
    asyncio.run(engine._search(task))
    task = engine.store.get_task(task["id"])
    assert task["state"] == TaskState.PENDING_TRANSFER.value

    candidate = engine.store.selected_candidate(task["id"])
    monkeypatch.setattr(
        engine,
        "_pansou_check",
        AsyncMock(return_value={
            candidate["url_hash"]: {
                "state": "ok",
                "expires_at": iso(utcnow() + timedelta(hours=1)),
            }
        }),
    )
    discovered = CloudFile(
        "cloud-file",
        "测试电影 2026.mkv",
        "/incoming/测试电影 2026.mkv",
        1024,
        False,
        pickcode="pick",
    )
    drive_client = SimpleNamespace(
        ensure_dir_id=AsyncMock(return_value="incoming"),
        list=AsyncMock(side_effect=[[], [discovered], [discovered], [discovered]]),
        offload=AsyncMock(return_value={"accepted": True}),
    )
    monkeypatch.setattr(
        engine,
        "_default_drive",
        lambda: ({"id": "drive", "name": "115"}, drive_client),
    )
    monkeypatch.setattr(
        engine,
        "_drive",
        lambda _drive_id: ({"id": "drive", "name": "115"}, drive_client),
    )
    asyncio.run(engine._submit_transfer(task))
    task = engine.store.get_task(task["id"])
    assert task["state"] == TaskState.TRANSFERRING.value

    for _ in range(3):
        transfer = engine.store.get_transfer(task["transfer_job_id"])
        engine.store.update_transfer(
            transfer["id"],
            last_checked_at=iso(utcnow() - timedelta(minutes=3)),
        )
        asyncio.run(engine._confirm_transfer(engine.store.get_task(task["id"])))
    task = engine.store.get_task(task["id"])
    assert task["state"] == TaskState.PENDING_ORGANIZE.value

    engine.organizer.organize_task_file = AsyncMock(return_value={
        "cloudPath": "/Media/电影/测试电影/测试电影.mkv"
    })
    asyncio.run(engine._organize(task))
    task = engine.store.get_task(task["id"])
    asyncio.run(engine._generate_strm(task))
    task = engine.store.get_task(task["id"])
    strm_path = tmp_path / "media" / "电影" / "测试电影" / "测试电影.strm"
    content = strm_path.read_text()
    assert strm_path.exists() and "driveId=drive" in content
    # .strm 是长期落盘的公开链接，必须自带签名，否则 /redirect 会拒绝它。
    parsed = parse_redirect_url(content)
    assert parsed == ("/Media/电影/测试电影/测试电影.mkv", task["pickcode"], "drive")
    assert verify_signature(*parsed, parse_qs(urlsplit(content).query)["sig"][0])

    engine.snapshots.upsert_mapping({
        "server_id": "server",
        "category": "电影",
        "library_id": "library",
        "library_name": "电影",
        "local_root": str(tmp_path / "media"),
    })
    engine.library_sync.refresh = AsyncMock()
    asyncio.run(engine._request_emby(task))
    task = engine.store.get_task(task["id"])
    engine.snapshots.replace_emby_snapshot(
        "server",
        [{
            "server_id": "server", "library_id": "library",
            "library_name": "电影", "emby_item_id": "emby-movie",
            "tmdb_id": 901, "title": "测试电影", "kind": "movie",
            "category": "电影", "synced_at": iso(),
        }],
        [],
    )
    monkeypatch.setattr(
        engine, "sync_library_and_prewarm", AsyncMock(return_value={"ok": True})
    )
    asyncio.run(engine._confirm_emby(task))
    assert engine.store.get_task(task["id"])["state"] == TaskState.COMPLETED.value
    conn.close()


def test_empty_share_receive_is_reconciled_and_does_not_wait_90_minutes(monkeypatch, tmp_path):
    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("share-history-missing")
    engine.subscription_repo.add(subscription)
    engine.resources.ingest(
        "pansou",
        "测试电影 Test Movie 2026 1080p",
        "https://115.com/s/share-history?password=1234",
        source_key="pipeline:share-history",
        source_name="PanSou", access_code="1234",
    )
    task, _ = engine.store.create_task(subscription, 0, 0)
    asyncio.run(engine._search(task))
    candidate = engine.store.selected_candidate(task["id"])
    link_check = AsyncMock(return_value={
        resource_url_hash(candidate["transfer_url"]): {
            "state": "ok",
            "expires_at": iso(utcnow() + timedelta(hours=1)),
        }
    })
    monkeypatch.setattr(
        engine,
        "_pansou_check",
        link_check,
    )
    drive_client = SimpleNamespace(
        ensure_dir_id=AsyncMock(return_value="incoming"),
        list=AsyncMock(return_value=[]),
        offload=AsyncMock(return_value={
            "type": "share", "share_code": "share-history", "target_cid": "incoming",
        }),
        share_receive_status=AsyncMock(return_value={"found": False, "state": "not_found"}),
    )
    monkeypatch.setattr(
        engine,
        "_default_drive",
        lambda: ({"id": "drive", "name": "115"}, drive_client),
    )
    monkeypatch.setattr(
        engine,
        "_drive",
        lambda _drive_id: ({"id": "drive", "name": "115"}, drive_client),
    )
    asyncio.run(engine._submit_transfer(task))
    checked_candidate = link_check.await_args.args[0][0]
    assert checked_candidate["_access_code"] == "1234"
    transfer_id = engine.store.get_task(task["id"])["transfer_job_id"]
    transfer = engine.store.get_transfer(transfer_id)
    engine.store.update_transfer(
        transfer["id"],
        submitted_at=iso(utcnow() - timedelta(minutes=16)),
        last_checked_at=iso(utcnow() - timedelta(minutes=3)),
    )
    asyncio.run(engine._confirm_transfer(engine.store.get_task(task["id"])))
    waiting = engine.store.get_task(task["id"])
    assert waiting["state"] == TaskState.TRANSFERRING.value
    transfer = engine.store.get_transfer(transfer_id)
    assert transfer["receive_phase"] == "reconciling"
    assert transfer["provider_unconfirmed_checks"] == 1

    engine.store.update_transfer(
        transfer_id,
        deadline_at=iso(utcnow() - timedelta(seconds=1)),
        last_checked_at=iso(utcnow() - timedelta(minutes=3)),
    )
    asyncio.run(engine._confirm_transfer(engine.store.get_task(task["id"])))
    failed = engine.store.get_task(task["id"])
    assert failed["state"] == TaskState.FAILED.value
    assert failed["failure_code"] == "provider_unconfirmed"
    assert "已提示存在原转存" in failed["failure_detail"]
    assert drive_client.share_receive_status.await_count == 2
    retried = engine.store.retry(failed["id"])
    assert retried["retry_transfer_id"] == transfer_id
    asyncio.run(engine._submit_transfer(engine.store.get_task(failed["id"])))
    replacement = engine.store.get_task(failed["id"])["transfer_job_id"]
    assert replacement != transfer_id
    assert engine.store.get_transfer(transfer_id)["state"] == "cancelled"
    conn.close()


# ``_rearm_retry_transfer`` 只在手工重试时才会被 ``_submit_transfer`` 调用一次，
# 是只读检查：确认 115 那边旧的接收请求是否还有救，救得回来就续用，救不回来就
# 打上「已作废」等下一次提交建新的一条。下面这组直接调它本身，绕开
# ``_submit_transfer`` 前面一整段候选/链接检测，把焦点摆在这一步自己的分支上。

def _rearmable_transfer(engine, task, url: str, **fields):
    """建一条待重试复用检查的旧转存记录，默认置于 ``failed`` 态。"""
    transfer = engine.store.find_or_create_transfer(
        task["id"], url, "drive", engine._transfer_target_dir(task),
    )
    fields.setdefault("state", "failed")
    return engine.store.update_transfer(transfer["id"], **fields)


def test_rearm_retry_transfer_is_a_no_op_when_the_record_is_already_gone(tmp_path):
    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("rearm-missing")
    engine.subscription_repo.add(subscription)
    task, _ = engine.store.create_task(subscription, 0, 0)
    client = SimpleNamespace(share_receive_status=AsyncMock(), list=AsyncMock())
    asyncio.run(engine._rearm_retry_transfer(
        engine.store.get_task(task["id"]), client, "no-such-transfer",
    ))
    client.share_receive_status.assert_not_awaited()
    client.list.assert_not_awaited()
    assert engine.store.get_task(task["id"])["transfer_job_id"] is None
    conn.close()


@pytest.mark.parametrize("state", ["pending", "completed", "cancelled"])
def test_rearm_retry_transfer_only_touches_its_three_reusable_states(tmp_path, state):
    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription(f"rearm-state-{state}")
    engine.subscription_repo.add(subscription)
    task, _ = engine.store.create_task(subscription, 0, 0)
    task = engine.store.get_task(task["id"])
    transfer = _rearmable_transfer(
        engine, task, f"https://115.com/s/rearm-{state}?password=1", state=state,
    )
    client = SimpleNamespace(share_receive_status=AsyncMock(), list=AsyncMock())
    asyncio.run(engine._rearm_retry_transfer(task, client, transfer["id"]))
    client.share_receive_status.assert_not_awaited()
    assert engine.store.get_transfer(transfer["id"])["state"] == state
    conn.close()


def test_rearm_retry_transfer_retires_a_stale_deadline_instead_of_reusing_it(tmp_path):
    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("rearm-deadline")
    engine.subscription_repo.add(subscription)
    task, _ = engine.store.create_task(subscription, 0, 0)
    task = engine.store.get_task(task["id"])
    transfer = _rearmable_transfer(
        engine, task, "https://115.com/s/rearm-deadline?password=1",
        deadline_at=iso(utcnow() - timedelta(seconds=1)),
    )
    client = SimpleNamespace(share_receive_status=AsyncMock(), list=AsyncMock())
    asyncio.run(engine._rearm_retry_transfer(task, client, transfer["id"]))
    after = engine.store.get_transfer(transfer["id"])
    assert after["state"] == "cancelled"
    assert after["receive_phase"] == "superseded"
    assert after["failure_code"] == "superseded_by_manual_retry"
    # 判定已经过期就不必再去问 115 一遍——这条记录本身就够了。
    client.share_receive_status.assert_not_awaited()
    conn.close()


def test_rearm_retry_transfer_ignores_a_non_share_receipt(tmp_path):
    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("rearm-not-share")
    engine.subscription_repo.add(subscription)
    task, _ = engine.store.create_task(subscription, 0, 0)
    task = engine.store.get_task(task["id"])
    transfer = _rearmable_transfer(
        engine, task, "ed2k://|file|x.mkv|1|AB|/",
        submit_result={"result": {"type": "offline", "task_id": "t1"}},
    )
    client = SimpleNamespace(share_receive_status=AsyncMock(), list=AsyncMock())
    asyncio.run(engine._rearm_retry_transfer(task, client, transfer["id"]))
    assert engine.store.get_transfer(transfer["id"])["state"] == "failed"
    client.share_receive_status.assert_not_awaited()
    conn.close()


def test_rearm_retry_transfer_ignores_a_share_receipt_missing_its_ids(tmp_path):
    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("rearm-missing-ids")
    engine.subscription_repo.add(subscription)
    task, _ = engine.store.create_task(subscription, 0, 0)
    task = engine.store.get_task(task["id"])
    transfer = _rearmable_transfer(
        engine, task, "https://115.com/s/rearm-missing-ids?password=1",
        submit_result={
            "result": {"type": "share", "share_code": "", "target_cid": "incoming"},
        },
    )
    client = SimpleNamespace(share_receive_status=AsyncMock(), list=AsyncMock())
    asyncio.run(engine._rearm_retry_transfer(task, client, transfer["id"]))
    assert engine.store.get_transfer(transfer["id"])["state"] == "failed"
    client.share_receive_status.assert_not_awaited()
    conn.close()


def test_rearm_retry_transfer_bails_out_when_no_target_dir_is_known(tmp_path):
    """分享的两个 id 都在，但目标目录既没记在转存记录里也没配置——不敢问 115。"""

    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("rearm-no-target-dir")
    engine.subscription_repo.add(subscription)
    task, _ = engine.store.create_task(subscription, 0, 0)
    task = engine.store.get_task(task["id"])
    transfer = _rearmable_transfer(
        engine, task, "https://115.com/s/rearm-no-target-dir?password=1",
        submit_result={
            "result": {"type": "share", "share_code": "sc", "target_cid": "incoming"},
        },
        target_dir="",
    )
    engine.config.tempDir = ""
    client = SimpleNamespace(share_receive_status=AsyncMock(), list=AsyncMock())
    asyncio.run(engine._rearm_retry_transfer(task, client, transfer["id"]))
    client.share_receive_status.assert_not_awaited()
    client.list.assert_not_awaited()
    assert engine.store.get_transfer(transfer["id"])["state"] == "failed"
    conn.close()


def test_rearm_retry_transfer_reuses_a_still_pending_receive_without_resubmitting(tmp_path):
    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("rearm-pending")
    engine.subscription_repo.add(subscription)
    task, _ = engine.store.create_task(subscription, 0, 0)
    task = engine.store.get_task(task["id"])
    target_dir = engine._transfer_target_dir(task)
    transfer = _rearmable_transfer(
        engine, task, "https://115.com/s/rearm-pending?password=1",
        submit_result={
            "result": {
                "type": "share", "share_code": "rearm-pending", "target_cid": "incoming",
            },
        },
        submitted_at=iso(utcnow() - timedelta(minutes=5)),
    )
    call_order: list = []

    async def _status(*args, **kwargs):
        call_order.append(("status", args, kwargs))
        return {"state": "pending", "providerReceiveId": "recv-9"}

    async def _list(path):
        call_order.append(("list", path))
        return []

    client = SimpleNamespace(
        share_receive_status=AsyncMock(side_effect=_status),
        list=AsyncMock(side_effect=_list),
    )
    asyncio.run(engine._rearm_retry_transfer(task, client, transfer["id"]))
    # 先问接收状态、再去临时目录快照——顺序反过来就可能把「还没收」的旧目录
    # 误判成已经有新文件进来。
    assert [item[0] for item in call_order] == ["status", "list"]
    _, args, kwargs = call_order[0]
    assert args == ("rearm-pending", "incoming")
    assert kwargs["provider_receive_id"] is None
    assert call_order[1][1] == target_dir
    after = engine.store.get_transfer(transfer["id"])
    assert after["state"] == "transferring"
    assert after["receive_phase"] == "waiting_confirmation"
    assert after["provider_receive_state"] == "pending"
    assert after["provider_receive_id"] == "recv-9"
    assert after["discovered_files"] == []
    assert after["receive_check_count"] == 1
    # 续用旧记录，不建新的——任务链接照旧指回同一条 transfer。
    assert engine.store.get_task(task["id"])["transfer_job_id"] == transfer["id"]
    conn.close()



def _rearm_with_baseline(tmp_path, slug, listed_ids):
    """旧转存记下了基线 ``old-1``，115 查不到接收记录，临时目录里列出 ``listed_ids``。"""
    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription(slug)
    engine.subscription_repo.add(subscription)
    task, _ = engine.store.create_task(subscription, 0, 0)
    task = engine.store.get_task(task["id"])
    target_dir = engine._transfer_target_dir(task)
    transfer = _rearmable_transfer(
        engine, task, f"https://115.com/s/{slug}?password=1",
        submit_result={
            "result": {"type": "share", "share_code": slug, "target_cid": "incoming"},
            "baselineIds": ["old-1"],
        },
        submitted_at=iso(utcnow() - timedelta(minutes=5)),
    )
    listing = [
        SimpleNamespace(
            is_directory=False, id=file_id, name=f"{file_id}.mkv",
            path=f"{target_dir}/{file_id}.mkv", size=1024, pickcode=f"pc-{file_id}",
        )
        for file_id in listed_ids
    ]
    client = SimpleNamespace(
        share_receive_status=AsyncMock(return_value={"state": "not_found"}),
        list=AsyncMock(return_value=listing),
    )
    asyncio.run(engine._rearm_retry_transfer(task, client, transfer["id"]))
    return conn, engine.store.get_transfer(transfer["id"])


def test_rearm_retry_transfer_does_not_mistake_baseline_files_for_new_arrivals(tmp_path):
    # 目录里只有提交前就在的文件：115 也查不到记录，这条旧转存该退役，
    # 让重试另建一条，而不是把旧文件当成这次收到的续用下去。
    conn, after = _rearm_with_baseline(tmp_path, "rearm-baseline-only", ["old-1"])
    assert after["state"] == "cancelled"
    assert after["receive_phase"] == "superseded"
    assert after["failure_code"] == "superseded_by_manual_retry"
    conn.close()


def test_rearm_retry_transfer_counts_only_files_outside_the_baseline(tmp_path):
    conn, after = _rearm_with_baseline(tmp_path, "rearm-baseline-mixed", ["old-1", "new-1"])
    assert after["state"] == "transferring"
    assert after["receive_phase"] == "discovered"
    assert [item["id"] for item in after["discovered_files"]] == ["new-1"]
    conn.close()


def test_rearm_retry_transfer_treats_a_duplicate_receipt_with_an_id_as_pending(tmp_path):
    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("rearm-duplicate")
    engine.subscription_repo.add(subscription)
    task, _ = engine.store.create_task(subscription, 0, 0)
    task = engine.store.get_task(task["id"])
    target_dir = engine._transfer_target_dir(task)
    # 注意：不在这里放一个「基线里已有、这次不该算新」的文件——
    # ``_rearm_retry_transfer``（pipeline.py:1665/1681）算 baseline 时读的是
    # ``submit_result["result"]["baselineIds"]``，但写入时 baselineIds 其实是
    # 挂在 submit_result 顶层、跟 "result" 平级的（同文件 1594 行、以及
    # ``_confirm_transfer`` 2002 行的读法）。这条路径下 baseline 永远读到空
    # 集合，疑似真 bug；不在此假装它生效。
    transfer = _rearmable_transfer(
        engine, task, "https://115.com/s/rearm-duplicate?password=1",
        state="transferring",
        submit_result={
            "result": {
                "type": "share", "share_code": "rearm-duplicate", "target_cid": "incoming",
            },
        },
    )
    client = SimpleNamespace(
        share_receive_status=AsyncMock(
            return_value={"state": "duplicate", "providerReceiveId": "recv-dup"},
        ),
        list=AsyncMock(return_value=[
            CloudFile("new-1", "测试电影.mkv", f"{target_dir}/测试电影.mkv", 10, False),
        ]),
    )
    asyncio.run(engine._rearm_retry_transfer(task, client, transfer["id"]))
    after = engine.store.get_transfer(transfer["id"])
    # 115 的历史接口把这次当成「重复提交」，但带着 providerReceiveId——说明
    # 那次提交本身还在排队,不是真的白提交一次，等同 pending。
    assert after["provider_receive_state"] == "pending"
    assert after["provider_receive_id"] == "recv-dup"
    assert after["receive_phase"] == "discovered"
    assert [item["id"] for item in after["discovered_files"]] == ["new-1"]
    conn.close()


def test_rearm_retry_transfer_leaves_a_genuine_network_error_alone(tmp_path):
    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("rearm-network-error")
    engine.subscription_repo.add(subscription)
    task, _ = engine.store.create_task(subscription, 0, 0)
    task = engine.store.get_task(task["id"])
    transfer = _rearmable_transfer(
        engine, task, "https://115.com/s/rearm-network-error?password=1",
        submit_result={
            "result": {
                "type": "share", "share_code": "rearm-network-error",
                "target_cid": "incoming",
            },
        },
    )
    client = SimpleNamespace(
        share_receive_status=AsyncMock(return_value={"state": "error"}),
        list=AsyncMock(return_value=[]),
    )
    asyncio.run(engine._rearm_retry_transfer(task, client, transfer["id"]))
    # 既不是能确认复用的状态，也不在「可以判它作废」的名单里——问不出结果时
    # 宁可什么都不改，让下一轮重新问，而不是武断地把旧记录判死。
    assert engine.store.get_transfer(transfer["id"])["state"] == "failed"
    conn.close()


@pytest.mark.parametrize("status_payload", [
    pytest.param({"state": "not_found"}, id="not_found"),
    pytest.param({"state": "failed"}, id="provider_failed"),
    pytest.param({"state": "already_received"}, id="already_received"),
    pytest.param({"state": "duplicate"}, id="duplicate_without_an_id"),
    pytest.param({"state": "pending"}, id="pending_without_an_id_or_files"),
    pytest.param(
        {"state": "completed", "providerReceiveId": "recv-c"},
        id="completed_without_files",
    ),
])
def test_rearm_retry_transfer_retires_a_receipt_with_no_evidence_left_to_reuse(
    tmp_path, status_payload,
):
    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription(f"rearm-retire-{status_payload['state']}")
    engine.subscription_repo.add(subscription)
    task, _ = engine.store.create_task(subscription, 0, 0)
    task = engine.store.get_task(task["id"])
    transfer = _rearmable_transfer(
        engine, task, f"https://115.com/s/rearm-retire-{status_payload['state']}?password=1",
        submit_result={
            "result": {
                "type": "share", "share_code": "rearm-retire", "target_cid": "incoming",
            },
        },
    )
    client = SimpleNamespace(
        share_receive_status=AsyncMock(return_value=status_payload),
        list=AsyncMock(return_value=[]),
    )
    asyncio.run(engine._rearm_retry_transfer(task, client, transfer["id"]))
    after = engine.store.get_transfer(transfer["id"])
    assert after["state"] == "cancelled"
    assert after["receive_phase"] == "superseded"
    assert after["failure_code"] == "superseded_by_manual_retry"
    conn.close()


def _share_health(url: str, state: str) -> dict:
    return {
        resource_url_hash(url): {
            "state": state,
            "summary": "链接失效" if state == "bad" else "链接可用",
            "expires_at": iso(utcnow() + timedelta(hours=1)),
        }
    }


def _share_refused_by_115(monkeypatch, tmp_path, slug, second_opinion, error=None):
    """Submit one share that 115 refuses, and let PanSou answer for itself."""
    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription(slug)
    engine.subscription_repo.add(subscription)
    engine.resources.ingest(
        "pansou",
        "测试电影 Test Movie 2026 1080p",
        f"https://115.com/s/{slug}?password=1234",
        source_key=f"pipeline:{slug}",
        source_name="PanSou", access_code="1234",
    )
    task, _ = engine.store.create_task(subscription, 0, 0)
    asyncio.run(engine._search(task))
    candidate = engine.store.selected_candidate(task["id"])
    url = candidate["transfer_url"]
    # The gate before the submit sees a healthy link; the corroborating check
    # after 115 refuses is the one that carries the second opinion.
    monkeypatch.setattr(engine, "_pansou_check", AsyncMock(side_effect=[
        _share_health(url, "ok"), _share_health(url, second_opinion),
    ]))
    drive_client = SimpleNamespace(
        ensure_dir_id=AsyncMock(return_value="incoming"),
        list=AsyncMock(return_value=[]),
        offload=AsyncMock(side_effect=error or Pan115ShareInvalidError(
            "115 分享链接已明确失效或取消", "share_expired",
        )),
    )
    monkeypatch.setattr(
        engine, "_default_drive", lambda: ({"id": "drive", "name": "115"}, drive_client),
    )
    asyncio.run(engine._submit_transfer(task))
    row = conn.execute(
        "SELECT permanent_state, suspected_state FROM resource_item WHERE share_hash = ?",
        (candidate["share_hash"],),
    ).fetchone()
    return row, engine.store.get_task(task["id"])


def test_115_alone_cannot_retire_a_share(monkeypatch, tmp_path):
    """One provider's refusal is not enough to delete a share from every search.

    115 answers about this account's ability to receive the share, so it says
    "expired" for 风控, a wrong target directory, and a duplicate receive alike.
    While that single answer was authoritative, a share the index still served
    happily could be struck from the candidate pool for good.
    """
    row, _ = _share_refused_by_115(monkeypatch, tmp_path, "share-115-only", "ok")
    assert row["permanent_state"] is None
    assert row["suspected_state"] == "share_expired"


def test_a_share_both_providers_call_dead_is_retired(monkeypatch, tmp_path):
    row, _ = _share_refused_by_115(monkeypatch, tmp_path, "share-both-agree", "bad")
    assert row["permanent_state"] == "share_expired"
    assert row["suspected_state"] is None


def test_a_refused_receive_retires_the_share_only_with_pansou(monkeypatch, tmp_path):
    """A refused receive is an error about this account, not about the link.

    115 answering 4200045 left the share in the pool no matter how often it
    refused, so every retry picked the same dead season pack again.  It is
    retired now -- but only once the index independently calls it dead.
    """
    row, task = _share_refused_by_115(
        monkeypatch, tmp_path, "share-rejected-agree", "bad",
        Pan115ShareReceiveRejectedError("115 拒绝接收", "4200045"),
    )
    assert row["permanent_state"] == "share_unavailable_confirmed"
    assert task["state"] == TaskState.PENDING_SEARCH.value


def test_a_refused_receive_alone_leaves_the_share_in_the_pool(monkeypatch, tmp_path):
    row, task = _share_refused_by_115(
        monkeypatch, tmp_path, "share-rejected-alone", "ok",
        Pan115ShareReceiveRejectedError("115 拒绝接收", "4200045"),
    )
    assert row["permanent_state"] is None
    assert task["failure_code"] == "share_receive_rejected"


def test_a_browsable_share_115_will_not_receive_is_named_and_demoted(monkeypatch, tmp_path):
    """PanSou and 115 both say the link is fine; only the transfer knows better.

    115 serves the whole tree for these shares and refuses every receive with
    4100018, so the corroborating check would answer "ok" forever and the
    failure was filed as "未明确确认失效" -- a message that reads as "we could
    not tell" for a state we can tell perfectly well.  Naming it is what lets
    the catalog put the share behind the sources nobody has tried.
    """
    row, task = _share_refused_by_115(
        monkeypatch, tmp_path, "share-browse-only", "ok",
        Pan115ShareNotReceivableError(
            "115 拒绝转存这个分享里的文件（错误码 4100018，115 自称「链接已过期」）"
            "；但同一时刻它仍能列出分享内容，所以链接并没有失效",
            "4100018",
        ),
    )
    assert row["permanent_state"] is None, "115 从没说过它失效，不能永久退休"
    assert row["suspected_state"] == "share_not_receivable"
    assert task["failure_code"] == "share_not_receivable"
    assert task["state"] == TaskState.FAILED.value
    assert task["resume_state"] == TaskState.PENDING_SEARCH.value
    # 卡片上读到的那句话不能把 115 的说法当成我们的结论：分享还列得出来。
    assert "115 自称「链接已过期」" in task["failure_detail"]
    assert "链接并没有失效" in task["failure_detail"]


def test_one_refused_share_answers_for_the_whole_batch(tmp_path, monkeypatch):
    """十集选中同一个包，115 只该被问一次。

    2026-08-28 线上：完美世界 E275–E284 十集各自发了一次转存，各自收回同一句
    4100018。每次转存都是一次写请求——3 秒间隔、算进风控预算、还会在暂存目录
    里留下东西。同一个分享、同一个目标目录，第一集问出来的拒绝就是整批的答案。
    """
    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("refused-season")
    subscription.update({"kind": "tv", "season": 1, "tmdb_id": 905, "title": "测试剧集"})
    engine.subscription_repo.add(subscription)
    first, _ = engine.store.create_task(subscription, 1, 1)
    second, _ = engine.store.create_task(subscription, 1, 2)
    url = "https://115cdn.com/s/refused-pack?password=1234"
    for task in (first, second):
        engine.store.replace_candidates(task["id"], [{
            "title": "测试剧集 S01E01-E12",
            "url": url,
            "high_confidence": True,
            "season_matched": True,
            "episode_matched": True,
        }])
        engine.store.transition(task["id"], TaskState.SEARCHING, "search", "测试")
        engine.store.select_candidate(task["id"], engine.store.candidates(task["id"])[0]["id"])

    monkeypatch.setattr(engine, "_pansou_check", AsyncMock(return_value={}))
    drive_client = SimpleNamespace(
        ensure_dir_id=AsyncMock(return_value="incoming"),
        list=AsyncMock(return_value=[]),
        offload=AsyncMock(side_effect=Pan115ShareNotReceivableError(
            "115 拒绝转存这个分享里的文件（错误码 4100018）", "4100018",
        )),
    )
    monkeypatch.setattr(
        engine, "_default_drive", lambda: ({"id": "drive", "name": "115"}, drive_client),
    )
    asyncio.run(engine._submit_transfer(engine.store.get_task(first["id"])))
    asyncio.run(engine._submit_transfer(engine.store.get_task(second["id"])))

    assert drive_client.offload.await_count == 1, "第二集不该再问一次 115"
    first_after = engine.store.get_task(first["id"])
    second_after = engine.store.get_task(second["id"])
    assert first_after["transfer_job_id"] == second_after["transfer_job_id"]
    assert second_after["failure_code"] == "share_not_receivable"
    assert second_after["failure_detail"] == PipelineEngine.SHARED_TRANSFER_NOTES[
        "share_not_receivable"
    ]
    # 结论是「换源」，转述它的这一集也该停在换源那一步，不是停在原地重试。
    assert second_after["resume_state"] == TaskState.PENDING_SEARCH.value
    conn.close()


def _ready_for_submit(monkeypatch, engine, slug):
    """检索到候选、链接检测判「可用」，就等着调 ``offload`` 了。"""

    subscription = movie_subscription(slug)
    engine.subscription_repo.add(subscription)
    engine.resources.ingest(
        "pansou", "测试电影 Test Movie 2026 1080p",
        f"https://115.com/s/{slug}?password=1234",
        source_key=f"pipeline:{slug}", source_name="PanSou", access_code="1234",
    )
    task, _ = engine.store.create_task(subscription, 0, 0)
    asyncio.run(engine._search(task))
    candidate = engine.store.selected_candidate(task["id"])
    monkeypatch.setattr(engine, "_pansou_check", AsyncMock(
        return_value=_share_health(candidate["transfer_url"], "ok"),
    ))
    return task, candidate


def test_submit_transfer_fails_fast_with_no_candidate_selected(tmp_path):
    """待转存却没有候选，是数据不该出现的状态，不能去敲 115。"""

    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("no-candidate")
    engine.subscription_repo.add(subscription)
    task, _ = engine.store.create_task(subscription, 0, 0)
    engine.store.transition(task["id"], TaskState.SEARCHING, "search", "测试")
    engine.store.transition(task["id"], TaskState.PENDING_TRANSFER, "search", "测试")
    asyncio.run(engine._submit_transfer(engine.store.get_task(task["id"])))
    failed = engine.store.get_task(task["id"])
    assert failed["state"] == TaskState.FAILED.value
    assert failed["failure_code"] == "candidate_missing"
    assert failed["resume_state"] == TaskState.PENDING_SEARCH.value
    conn.close()


def test_link_check_outage_delays_without_ever_reaching_115(monkeypatch, tmp_path):
    """PanSou 查不动，那一步之后压根没资格问 115。"""

    conn, engine = engine_for(tmp_path)
    task, candidate = _ready_for_submit(monkeypatch, engine, "link-check-down")
    monkeypatch.setattr(
        engine, "_pansou_check", AsyncMock(side_effect=PansouSearchError("盘搜连不上")),
    )
    drive_client = SimpleNamespace(
        ensure_dir_id=AsyncMock(), list=AsyncMock(), offload=AsyncMock(),
    )
    monkeypatch.setattr(engine, "_default_drive", lambda: ({"id": "drive", "name": "115"}, drive_client))
    asyncio.run(engine._submit_transfer(engine.store.get_task(task["id"])))
    drive_client.offload.assert_not_awaited()
    waiting = engine.store.get_task(task["id"])
    assert waiting["state"] == TaskState.PENDING_TRANSFER.value
    assert "PanSou 链接检测暂时不可用" in engine.store.events(task["id"])[-1]["detail"]
    conn.close()


def test_a_guessed_season_that_reads_wrong_never_reaches_offload(monkeypatch, tmp_path):
    """转存前读出来的季号对不上，``_submit_transfer`` 自己也不该再往下走一步。

    ``_season_reads_right`` 本身已经单测过；这里补的是调用方那半句
    ``return``——没有它，判定失败之后代码会接着往下跑到 ``_default_drive``
    选出来的 client 上敲 ``offload``。
    """

    conn, engine, subscription = _guessed_season_setup(tmp_path)
    with conn:
        for episode in range(1, 53):
            conn.execute(
                """INSERT INTO tmdb_episode_cache
                   (tmdb_id, season, episode, air_date, aired, fetched_at)
                   VALUES (?, ?, ?, ?, 1, ?)""",
                (107371, 1, episode, "2020-08-12", iso(utcnow())),
            )
    stored = dict(engine.subscription_repo.fetch_all(True)[0])
    task, _ = engine.store.create_task(stored, 1, 7)
    asyncio.run(engine._search(engine.store.get_task(task["id"])))
    assert engine.store.get_task(task["id"])["state"] == TaskState.PENDING_TRANSFER.value
    candidate = engine.store.selected_candidate(task["id"])
    assert candidate["season_guessed"]
    monkeypatch.setattr(engine, "_pansou_check", AsyncMock(
        return_value=_share_health(candidate["transfer_url"], "ok"),
    ))
    drive_client = SimpleNamespace(
        share_root_names=AsyncMock(return_value=[
            "一念永恒.Yi.Nian.Yong.Heng.S03E07.2024.2160p.WEB-DL.H265.mkv",
        ]),
        ensure_dir_id=AsyncMock(), list=AsyncMock(), offload=AsyncMock(),
    )
    monkeypatch.setattr(engine, "_default_drive", lambda: ({"id": "drive", "name": "115"}, drive_client))
    monkeypatch.setattr(engine, "_drive", lambda _id: ({"id": "drive", "name": "115"}, drive_client))
    asyncio.run(engine._submit_transfer(engine.store.get_task(task["id"])))
    drive_client.offload.assert_not_awaited()
    # 真实季号写回了资源库，任务直接回待搜索——不是失败，是省了一次错转存。
    assert engine.store.get_task(task["id"])["state"] == TaskState.PENDING_SEARCH.value
    conn.close()


def test_a_bad_access_code_disables_the_origin_and_requeues_search(monkeypatch, tmp_path):
    conn, engine = engine_for(tmp_path)
    task, candidate = _ready_for_submit(monkeypatch, engine, "bad-access-code")
    assert candidate.get("origin_id")
    drive_client = SimpleNamespace(
        ensure_dir_id=AsyncMock(return_value="incoming"),
        list=AsyncMock(return_value=[]),
        offload=AsyncMock(side_effect=Pan115AccessCodeError("提取码错误")),
    )
    monkeypatch.setattr(engine, "_default_drive", lambda: ({"id": "drive", "name": "115"}, drive_client))
    asyncio.run(engine._submit_transfer(engine.store.get_task(task["id"])))
    transfer_id = engine.store.get_task(task["id"])["transfer_job_id"]
    assert engine.store.get_transfer(transfer_id)["failure_code"] == "access_code_invalid"
    origin = conn.execute(
        "SELECT enabled, failure_code FROM resource_origin WHERE id = ?",
        (candidate["origin_id"],),
    ).fetchone()
    assert origin["enabled"] == 0
    assert origin["failure_code"] == "access_code_invalid"
    after = engine.store.get_task(task["id"])
    assert after["state"] == TaskState.PENDING_SEARCH.value
    assert "访问码无效" in engine.store.events(task["id"])[-1]["detail"]
    conn.close()


def test_an_ambiguous_share_refusal_is_suspected_not_invalidated(monkeypatch, tmp_path):
    """115 说不清楚就是说不清楚——不能替它写成「分享已失效」。"""

    conn, engine = engine_for(tmp_path)
    task, candidate = _ready_for_submit(monkeypatch, engine, "ambiguous-refusal")
    drive_client = SimpleNamespace(
        ensure_dir_id=AsyncMock(return_value="incoming"),
        list=AsyncMock(return_value=[]),
        offload=AsyncMock(side_effect=Pan115ShareUncertainError("115 未明确确认分享内容")),
    )
    monkeypatch.setattr(engine, "_default_drive", lambda: ({"id": "drive", "name": "115"}, drive_client))
    asyncio.run(engine._submit_transfer(engine.store.get_task(task["id"])))
    transfer_id = engine.store.get_task(task["id"])["transfer_job_id"]
    assert engine.store.get_transfer(transfer_id)["failure_code"] == "share_unavailable_uncertain"
    row = conn.execute(
        "SELECT permanent_state, suspected_state FROM resource_item WHERE share_hash = ?",
        (candidate["share_hash"],),
    ).fetchone()
    assert row["permanent_state"] is None, "模糊错误不得判定分享永久失效"
    assert row["suspected_state"] == "share_unavailable_uncertain"
    after = engine.store.get_task(task["id"])
    assert after["state"] == TaskState.FAILED.value
    assert after["resume_state"] == TaskState.PENDING_SEARCH.value
    conn.close()


def test_an_ambiguous_offline_receive_is_left_retryable(monkeypatch, tmp_path):
    """离线链接同样问不清楚，但它没有分享可疑可标，只留一个能重试的失败。"""

    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("ambiguous-offline")
    engine.subscription_repo.add(subscription)
    task, _ = engine.store.create_task(subscription, 0, 0)
    engine.store.replace_candidates(task["id"], [{
        "title": "测试电影 2026",
        "url": "ed2k://|file|测试电影.mkv|1|AB|/",
        "high_confidence": True,
    }])
    engine.store.transition(task["id"], TaskState.SEARCHING, "search", "测试")
    engine.store.select_candidate(task["id"], engine.store.candidates(task["id"])[0]["id"])
    drive_client = SimpleNamespace(
        ensure_dir_id=AsyncMock(return_value="incoming"),
        list=AsyncMock(return_value=[]),
        offload=AsyncMock(side_effect=Pan115ShareUncertainError("115 未明确确认离线任务")),
    )
    monkeypatch.setattr(engine, "_default_drive", lambda: ({"id": "drive", "name": "115"}, drive_client))
    asyncio.run(engine._submit_transfer(engine.store.get_task(task["id"])))
    transfer_id = engine.store.get_task(task["id"])["transfer_job_id"]
    assert engine.store.get_transfer(transfer_id)["failure_code"] == "offline_unconfirmed"
    after = engine.store.get_task(task["id"])
    assert after["state"] == TaskState.FAILED.value
    assert after["resume_state"] == TaskState.PENDING_SEARCH.value
    assert "可重新提交" in after["failure_detail"]
    conn.close()


# ``_submit_transfer`` 提交时的 provider_target_mismatch 分支
# （app/services/pipeline.py:1544-1550）本该把「115 认下的目录对不上」记成一次
# 可重试的失败，但它同时把 ``provider_message=detail`` 和
# ``**self._provider_transfer_fields(...)``（也带一份 ``provider_message``）
# 传给同一次 ``update_transfer`` 调用，必现 ``TypeError: got multiple values for
# keyword argument 'provider_message'``——这条分支从未被走到过一次（覆盖率报告
# 里整段是空的），疑似真 bug，未在此补测试断言这个崩溃当作预期行为。


def test_offload_explicit_failure_is_reported_with_115s_own_message(monkeypatch, tmp_path):
    conn, engine = engine_for(tmp_path)
    task, _candidate = _ready_for_submit(monkeypatch, engine, "offload-explicit-failure")
    drive_client = SimpleNamespace(
        ensure_dir_id=AsyncMock(return_value="incoming"),
        list=AsyncMock(return_value=[]),
        offload=AsyncMock(return_value={
            "target_cid": "incoming", "provider_state": "failed",
            "provider_message": "分享已过期", "provider_code": "999",
        }),
    )
    monkeypatch.setattr(engine, "_default_drive", lambda: ({"id": "drive", "name": "115"}, drive_client))
    asyncio.run(engine._submit_transfer(engine.store.get_task(task["id"])))
    transfer_id = engine.store.get_task(task["id"])["transfer_job_id"]
    assert engine.store.get_transfer(transfer_id)["failure_code"] == "provider_receive_failed"
    detail = engine.store.get_task(task["id"])["failure_detail"]
    assert "分享已过期" in detail and "999" in detail
    conn.close()



def test_offload_landing_in_another_folder_fails_the_transfer_with_our_own_verdict(monkeypatch, tmp_path):
    conn, engine = engine_for(tmp_path)
    task, _candidate = _ready_for_submit(monkeypatch, engine, "offload-target-mismatch")
    drive_client = SimpleNamespace(
        ensure_dir_id=AsyncMock(return_value="incoming"),
        list=AsyncMock(return_value=[]),
        offload=AsyncMock(return_value={
            "target_cid": "incoming", "provider_target_cid": "elsewhere",
            "provider_state": "completed", "provider_message": "ok",
        }),
    )
    monkeypatch.setattr(engine, "_default_drive", lambda: ({"id": "drive", "name": "115"}, drive_client))
    asyncio.run(engine._submit_transfer(engine.store.get_task(task["id"])))
    drive_client.offload.assert_awaited_once()
    transfer = engine.store.get_transfer(engine.store.get_task(task["id"])["transfer_job_id"])
    assert transfer["state"] == "failed"
    assert transfer["failure_code"] == "provider_target_mismatch"
    assert transfer["provider_target_cid"] == "elsewhere"
    assert transfer["provider_message"] == "115 返回的目标目录与本次选择不一致"
    after = engine.store.get_task(task["id"])
    assert after["state"] == TaskState.FAILED.value
    assert after["failure_code"] == "provider_target_mismatch"
    assert after["resume_state"] == TaskState.PENDING_TRANSFER.value
    conn.close()


def test_offload_completed_without_files_waits_on_the_provider_answer(monkeypatch, tmp_path):
    """115 说完成了但没带文件引用，也不能当空手而归——要立刻回去核验目录。"""

    conn, engine = engine_for(tmp_path)
    task, _candidate = _ready_for_submit(monkeypatch, engine, "completed-no-refs")
    drive_client = SimpleNamespace(
        ensure_dir_id=AsyncMock(return_value="incoming"),
        list=AsyncMock(return_value=[]),
        offload=AsyncMock(return_value={
            "target_cid": "incoming", "provider_state": "completed",
        }),
    )
    monkeypatch.setattr(engine, "_default_drive", lambda: ({"id": "drive", "name": "115"}, drive_client))
    asyncio.run(engine._submit_transfer(engine.store.get_task(task["id"])))
    transfer_id = engine.store.get_task(task["id"])["transfer_job_id"]
    transfer = engine.store.get_transfer(transfer_id)
    assert transfer["receive_phase"] == "provider_completed"
    assert engine.store.get_task(task["id"])["state"] == TaskState.TRANSFERRING.value
    assert "正在核验目标目录" in engine.store.events(task["id"])[-1]["detail"]
    conn.close()


def test_offload_completed_with_refs_is_discovered_immediately(monkeypatch, tmp_path):
    """带着文件引用回来的「完成」不必再等一轮才发现文件。"""

    conn, engine = engine_for(tmp_path)
    task, _candidate = _ready_for_submit(monkeypatch, engine, "completed-with-refs")
    # 转存目录是按订阅拼出来的一个子目录，不是 tempDir 本身——引用的路径必须
    # 落在这个子目录下，否则会被 ``_provider_file_refs_to_files`` 当成别处的文件滤掉。
    target_dir = engine._transfer_target_dir(engine.store.get_task(task["id"]))
    drive_client = SimpleNamespace(
        ensure_dir_id=AsyncMock(return_value="incoming"),
        list=AsyncMock(return_value=[]),
        offload=AsyncMock(return_value={
            "target_cid": "incoming", "provider_state": "completed",
            "provider_file_refs": [{
                "id": "f1", "name": "测试电影 2026.mkv",
                "path": f"{target_dir}/测试电影 2026.mkv", "size": 1024,
            }],
        }),
    )
    monkeypatch.setattr(engine, "_default_drive", lambda: ({"id": "drive", "name": "115"}, drive_client))
    asyncio.run(engine._submit_transfer(engine.store.get_task(task["id"])))
    transfer_id = engine.store.get_task(task["id"])["transfer_job_id"]
    transfer = engine.store.get_transfer(transfer_id)
    assert transfer["receive_phase"] == "discovered"
    assert [item["id"] for item in transfer["discovered_files"]] == ["f1"]
    conn.close()


def test_offload_duplicate_without_a_provider_id_waits_to_reconcile(monkeypatch, tmp_path):
    """「重复」但没给接收编号，还不到能确认的地步，先记成待核对。"""

    conn, engine = engine_for(tmp_path)
    task, _candidate = _ready_for_submit(monkeypatch, engine, "duplicate-no-id")
    drive_client = SimpleNamespace(
        ensure_dir_id=AsyncMock(return_value="incoming"),
        list=AsyncMock(return_value=[]),
        offload=AsyncMock(return_value={
            "target_cid": "incoming", "provider_state": "duplicate",
        }),
    )
    monkeypatch.setattr(engine, "_default_drive", lambda: ({"id": "drive", "name": "115"}, drive_client))
    before = utcnow()
    asyncio.run(engine._submit_transfer(engine.store.get_task(task["id"])))
    transfer_id = engine.store.get_task(task["id"])["transfer_job_id"]
    transfer = engine.store.get_transfer(transfer_id)
    assert transfer["receive_phase"] == "reconciling"
    # 没有接收编号可核对，deadline 用的是「未确认」这道更短的窗口，不是 90 分钟。
    deadline = parse_iso(transfer["deadline_at"])
    assert deadline is not None
    assert deadline - before < timedelta(minutes=15)
    conn.close()


def test_a_share_that_transfers_again_stops_being_suspect(monkeypatch, tmp_path):
    """Nothing else clears the demotion, so a recovered share must clear it here."""
    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("share-recovers")
    engine.subscription_repo.add(subscription)
    engine.resources.ingest(
        "pansou", "测试电影 Test Movie 2026 1080p",
        "https://115.com/s/share-recovers?password=1234",
        source_key="pipeline:share-recovers", source_name="PanSou",
        access_code="1234",
    )
    task, _ = engine.store.create_task(subscription, 0, 0)
    asyncio.run(engine._search(task))
    candidate = engine.store.selected_candidate(task["id"])
    engine.resources.mark_share_suspected(
        candidate["share_hash"], "share_not_receivable", "上一次 115 拒绝转存",
    )
    monkeypatch.setattr(engine, "_pansou_check", AsyncMock(
        return_value=_share_health(candidate["transfer_url"], "ok"),
    ))
    drive_client = SimpleNamespace(
        ensure_dir_id=AsyncMock(return_value="incoming"),
        list=AsyncMock(return_value=[]),
        offload=AsyncMock(return_value={
            "provider_state": "pending", "provider_receive_id": "receive-1",
            "target_cid": "incoming", "provider_target_cid": "incoming",
        }),
    )
    monkeypatch.setattr(
        engine, "_default_drive", lambda: ({"id": "drive", "name": "115"}, drive_client),
    )
    asyncio.run(engine._submit_transfer(task))
    assert conn.execute(
        "SELECT suspected_state FROM resource_item WHERE share_hash = ?",
        (candidate["share_hash"],),
    ).fetchone()["suspected_state"] is None


def test_unconfirmed_checks_are_spent_over_minutes_not_seconds(monkeypatch, tmp_path):
    """The three-check budget must last the ten-minute window it was given.

    A duplicate receive that 115 cannot yet confirm puts the transfer into
    "reconciling".  When that phase also skipped the 120-second spacing, the
    budget paid for its own bypass: three checks burned inside one worker
    pass, so a season pack failed a dozen episodes about ten seconds after it
    was submitted -- long before 115 had any chance to make the receive
    visible.
    """

    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("share-history-paced")
    engine.subscription_repo.add(subscription)
    engine.resources.ingest(
        "pansou",
        "测试电影 Test Movie 2026 1080p",
        "https://115.com/s/share-paced?password=1234",
        source_key="pipeline:share-paced",
        source_name="PanSou", access_code="1234",
    )
    task, _ = engine.store.create_task(subscription, 0, 0)
    asyncio.run(engine._search(task))
    candidate = engine.store.selected_candidate(task["id"])
    monkeypatch.setattr(engine, "_pansou_check", AsyncMock(return_value={
        resource_url_hash(candidate["transfer_url"]): {
            "state": "ok",
            "expires_at": iso(utcnow() + timedelta(hours=1)),
        }
    }))
    drive_client = SimpleNamespace(
        ensure_dir_id=AsyncMock(return_value="incoming"),
        list=AsyncMock(return_value=[]),
        offload=AsyncMock(return_value={
            "type": "share", "share_code": "share-paced", "target_cid": "incoming",
        }),
        share_receive_status=AsyncMock(return_value={"found": False, "state": "not_found"}),
    )
    monkeypatch.setattr(
        engine, "_default_drive", lambda: ({"id": "drive", "name": "115"}, drive_client),
    )
    monkeypatch.setattr(
        engine, "_drive", lambda _drive_id: ({"id": "drive", "name": "115"}, drive_client),
    )
    asyncio.run(engine._submit_transfer(task))
    transfer_id = engine.store.get_task(task["id"])["transfer_job_id"]
    engine.store.update_transfer(
        transfer_id,
        submitted_at=iso(utcnow() - timedelta(minutes=16)),
        last_checked_at=iso(utcnow() - timedelta(minutes=3)),
    )
    asyncio.run(engine._confirm_transfer(engine.store.get_task(task["id"])))
    transfer = engine.store.get_transfer(transfer_id)
    assert transfer["receive_phase"] == "reconciling"
    assert transfer["provider_unconfirmed_checks"] == 1

    # Three more passes with no time on the clock: 115 is asked nothing and
    # the budget does not move.
    for _ in range(3):
        asyncio.run(engine._confirm_transfer(engine.store.get_task(task["id"])))
    assert drive_client.share_receive_status.await_count == 1
    transfer = engine.store.get_transfer(transfer_id)
    assert transfer["provider_unconfirmed_checks"] == 1
    assert engine.store.get_task(task["id"])["state"] == TaskState.TRANSFERRING.value

    # Once 120 seconds really have passed, the next check is spent.
    engine.store.update_transfer(
        transfer_id, last_checked_at=iso(utcnow() - timedelta(minutes=3)),
    )
    asyncio.run(engine._confirm_transfer(engine.store.get_task(task["id"])))
    assert drive_client.share_receive_status.await_count == 2
    assert engine.store.get_transfer(transfer_id)["provider_unconfirmed_checks"] == 2
    conn.close()


def test_pansou_check_reuses_access_code_specific_cache(monkeypatch, tmp_path):
    conn, engine = engine_for(tmp_path)
    full_url = "https://115cdn.com/s/cache-code?password=8888"
    engine.store.cache_link_health([{
        "url": full_url,
        "state": "ok",
        "summary": "可用",
        "checked_at": iso(),
        "expires_at": iso(utcnow() + timedelta(hours=1)),
    }])
    monkeypatch.setattr(
        engine,
        "_pansou",
        Mock(side_effect=AssertionError("有效缓存不应再次请求 PanSou")),
    )

    result = asyncio.run(engine._pansou_check([{
        "url": "https://115cdn.com/s/cache-code",
        "_access_code": "8888",
        "url_hash": resource_url_hash("https://115cdn.com/s/cache-code"),
    }]))

    assert result[resource_url_hash(full_url)]["state"] == "ok"
    conn.close()


def test_locked_pansou_result_with_access_code_is_verified_by_115(monkeypatch, tmp_path):
    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("locked-with-code")
    engine.subscription_repo.add(subscription)
    engine.resources.ingest(
        "pansou",
        "测试电影 Test Movie 2026 1080p",
        "https://115cdn.com/s/locked-with-code",
        source_key="pipeline:locked-with-code",
        source_name="PanSou",
        access_code="8888",
    )
    task, _ = engine.store.create_task(subscription, 0, 0)
    asyncio.run(engine._search(task))
    candidate = engine.store.selected_candidate(task["id"])
    full_hash = resource_url_hash(candidate["transfer_url"])
    link_check = AsyncMock(return_value={
        full_hash: {
            "state": "locked",
            "summary": "115 需要提取码",
            "expires_at": iso(utcnow() + timedelta(hours=12)),
        }
    })
    monkeypatch.setattr(engine, "_pansou_check", link_check)
    drive_client = SimpleNamespace(
        ensure_dir_id=AsyncMock(return_value="incoming"),
        list=AsyncMock(return_value=[]),
        offload=AsyncMock(return_value={
            "type": "share",
            "share_code": "locked-with-code",
            "target_cid": "incoming",
            "accepted": True,
            "provider_state": "pending",
        }),
    )
    monkeypatch.setattr(
        engine,
        "_default_drive",
        lambda: ({"id": "drive", "name": "115"}, drive_client),
    )

    asyncio.run(engine._submit_transfer(task))

    assert link_check.await_args.args[0][0]["_access_code"] == "8888"
    drive_client.offload.assert_awaited_once_with(
        "https://115cdn.com/s/locked-with-code?password=8888",
        "/incoming/测试电影 {tmdb-901}",
        # 检索排下来的转存整包收下，只有人工挑集才会给出文件清单。
        file_ids=None,
    )
    assert engine.store.get_task(task["id"])["state"] == TaskState.TRANSFERRING.value
    assert engine.store.events(task["id"])[-1]["detail"] == "115 已接受，正在核验目标目录"
    conn.close()


def test_locked_pansou_result_without_access_code_still_waits(monkeypatch, tmp_path):
    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("locked-without-code")
    engine.subscription_repo.add(subscription)
    engine.resources.ingest(
        "pansou",
        "测试电影 Test Movie 2026 1080p",
        "https://115cdn.com/s/locked-without-code",
        source_key="pipeline:locked-without-code",
        source_name="PanSou",
    )
    task, _ = engine.store.create_task(subscription, 0, 0)
    asyncio.run(engine._search(task))
    candidate = engine.store.selected_candidate(task["id"])
    monkeypatch.setattr(
        engine,
        "_pansou_check",
        AsyncMock(return_value={
            resource_url_hash(candidate["transfer_url"]): {
                "state": "locked",
                "summary": "115 需要提取码",
                "expires_at": iso(utcnow() + timedelta(hours=12)),
            }
        }),
    )
    monkeypatch.setattr(
        engine,
        "_default_drive",
        Mock(side_effect=AssertionError("无访问码时不得请求 115")),
    )

    asyncio.run(engine._submit_transfer(task))

    waiting = engine.store.get_task(task["id"])
    assert waiting["state"] == TaskState.PENDING_TRANSFER.value
    assert parse_iso(waiting["next_run_at"]) > utcnow()
    conn.close()


def test_rejected_season_share_is_submitted_once_and_reused(tmp_path, monkeypatch):
    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("rejected-season")
    subscription.update({"kind": "tv", "season": 1, "tmdb_id": 902, "title": "测试剧集"})
    engine.subscription_repo.add(subscription)
    first, _ = engine.store.create_task(subscription, 1, 1)
    second, _ = engine.store.create_task(subscription, 1, 2)
    url = "https://115cdn.com/s/season-pack?password=1234"
    for task in (first, second):
        engine.store.replace_candidates(task["id"], [{
            "title": "测试剧集 S01E01-E12",
            "url": url,
            "high_confidence": True,
            "season_matched": True,
            "episode_matched": True,
        }])
        engine.store.transition(task["id"], TaskState.SEARCHING, "search", "测试")
        engine.store.select_candidate(task["id"], engine.store.candidates(task["id"])[0]["id"])

    monkeypatch.setattr(
        engine,
        "_pansou_check",
        AsyncMock(return_value={}),
    )
    drive_client = SimpleNamespace(
        ensure_dir_id=AsyncMock(return_value="incoming"),
        list=AsyncMock(return_value=[]),
        offload=AsyncMock(
            side_effect=Pan115ShareReceiveRejectedError("115 拒绝接收", "4200045")
        ),
    )
    monkeypatch.setattr(
        engine,
        "_default_drive",
        lambda: ({"id": "drive", "name": "115"}, drive_client),
    )
    asyncio.run(engine._submit_transfer(engine.store.get_task(first["id"])))
    asyncio.run(engine._submit_transfer(engine.store.get_task(second["id"])))
    first_after = engine.store.get_task(first["id"])
    second_after = engine.store.get_task(second["id"])
    assert first_after["failure_code"] == "share_receive_rejected"
    assert second_after["failure_code"] == "share_receive_rejected"
    assert first_after["transfer_job_id"] == second_after["transfer_job_id"]
    assert drive_client.offload.await_count == 1
    conn.close()


def test_a_season_pack_that_grew_gets_its_own_receive_for_the_new_episode(
    tmp_path, monkeypatch,
):
    """A finished pack answers the episodes it holds; the rest reach 115 again.

    Production, 2026-08-24: S01E185 was selected, told 「转存分享资源进行中」and
    failed with「未找到与本任务季集明确匹配的视频文件」in the same second.  The
    finished receive of an earlier, shorter version of the same share had been
    handed over without a single request being made, and every retry landed on
    it again.
    """
    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("growing-season")
    subscription.update({"kind": "tv", "season": 1, "tmdb_id": 903, "title": "测试剧集"})
    engine.subscription_repo.add(subscription)
    received, _ = engine.store.create_task(subscription, 1, 2)
    sibling, _ = engine.store.create_task(subscription, 1, 3)
    latecomer, _ = engine.store.create_task(subscription, 1, 9)
    url = "https://115cdn.com/s/growing-pack?password=1234"
    for task in (received, sibling, latecomer):
        engine.store.replace_candidates(task["id"], [{
            "title": "测试剧集 S01E01-",
            "url": url,
            "high_confidence": True,
            "season_matched": True,
            "episode_matched": True,
        }])
        engine.store.transition(task["id"], TaskState.SEARCHING, "search", "测试")
        engine.store.select_candidate(task["id"], engine.store.candidates(task["id"])[0]["id"])

    # The pack as it was received: E02 and E03, nothing beyond.
    done = engine.store.find_or_create_transfer(
        received["id"], url, "drive", engine._transfer_target_dir(received),
    )
    engine.store.update_transfer(done["id"], state="completed", discovered_files=[
        {"id": "f2", "name": "测试剧集.S01E02.mkv",
         "path": "/incoming/测试剧集.S01E02.mkv", "size": 10},
        {"id": "f3", "name": "测试剧集.S01E03.mkv",
         "path": "/incoming/测试剧集.S01E03.mkv", "size": 10},
    ])

    monkeypatch.setattr(engine, "_pansou_check", AsyncMock(return_value={}))
    drive_client = SimpleNamespace(
        ensure_dir_id=AsyncMock(return_value="incoming"),
        list=AsyncMock(return_value=[]),
        offload=AsyncMock(return_value={
            "type": "share", "provider_state": "pending",
            "provider_receive_id": "receive-1", "target_cid": "incoming",
            "provider_target_cid": "incoming", "provider_file_refs": [],
        }),
    )
    monkeypatch.setattr(
        engine, "_default_drive", lambda: ({"id": "drive", "name": "115"}, drive_client),
    )
    asyncio.run(engine._submit_transfer(engine.store.get_task(sibling["id"])))
    asyncio.run(engine._submit_transfer(engine.store.get_task(latecomer["id"])))

    # E03 is in the pack, so it rides it and nothing is sent to 115 for it.
    sibling_after = engine.store.get_task(sibling["id"])
    assert sibling_after["transfer_job_id"] == done["id"]
    assert sibling_after["state"] == TaskState.TRANSFERRING.value
    assert "已复用整季转存结果" in engine.store.events(sibling["id"])[-1]["detail"]

    # E09 is not, so it gets its own receive that really reaches 115 -- rather
    # than being told a request is in flight and failing on someone else's files.
    late_after = engine.store.get_task(latecomer["id"])
    assert late_after["transfer_job_id"] not in (None, done["id"])
    assert late_after["failure_code"] is None
    assert drive_client.offload.await_count == 1
    assert "growing-pack" in drive_client.offload.await_args[0][0]
    conn.close()


def test_a_finished_pack_is_only_consulted_when_one_exists(tmp_path):
    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("pack-lookup")
    subscription.update({"kind": "tv", "season": 1, "tmdb_id": 904, "title": "测试剧集"})
    engine.subscription_repo.add(subscription)
    task, _ = engine.store.create_task(subscription, 1, 2)
    # No finished receive at all: the reuse gate must not stand in the way.
    assert engine._completed_transfer_answers(
        engine.store.get_task(task["id"]), "https://115.com/s/never-seen", "drive",
    ) == (True, None)
    conn.close()


def test_the_pack_that_holds_this_episode_wins_over_the_newer_narrow_one(tmp_path):
    """同一个分享收了两次，得挑手里真有这一集的那一条。

    人挑着补一集时收的是窄的一次，只有那一个文件；整包那次收得更早。只问最
    新的，整包就白收了——任务听到「没有现成的」，转头又去敲一次 115。
    """

    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("two-receives")
    subscription.update({"kind": "tv", "season": 1, "tmdb_id": 908, "title": "遮天"})
    engine.subscription_repo.add(subscription)
    task, _ = engine.store.create_task(subscription, 1, 173)
    task = engine.store.get_task(task["id"])
    url = "https://115.com/s/pack"
    target = engine._transfer_target_dir(task)

    whole = engine.store.find_or_create_transfer(task["id"], url, "drive", target)
    engine.store.update_transfer(
        whole["id"], state="completed", discovered_files=[
            {"id": f"fid-{episode}", "name": f"遮天.2023.S01E{episode}.mp4",
             "path": f"{target}/遮天.2023.S01E{episode}.mp4"}
            for episode in (173, 177)
        ],
    )
    narrow = engine.store.create_manual_transfer(
        url, "drive", target, [task["id"]], ["fid-177"],
    )
    engine.store.update_transfer(
        narrow["id"], state="completed", discovered_files=[
            {"id": "fid-177", "name": "遮天.2023.S01E177.mp4",
             "path": f"{target}/遮天.2023.S01E177.mp4"},
        ],
    )

    assert engine._completed_transfer_answers(task, url, "drive") == (True, whole["id"])
    conn.close()


def test_directory_failure_manual_retry_resumes_only_organize(monkeypatch, tmp_path):
    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("movie-directory-retry")
    engine.subscription_repo.add(subscription)
    task, _ = engine.store.create_task(subscription, 0, 0)
    engine.store.transition(task["id"], TaskState.SEARCHING, "search", "测试")
    engine.store.transition(task["id"], TaskState.PENDING_TRANSFER, "search", "测试")
    engine.store.transition(task["id"], TaskState.TRANSFERRING, "transfer", "测试")
    engine.store.transition(
        task["id"], TaskState.PENDING_ORGANIZE, "transfer", "测试",
        {"cloud_file_id": "file-1", "cloud_path": "/incoming/raw.mkv"},
    )
    engine.store.fail(
        task["id"], "organize", "directory_response_invalid_retry_exhausted",
        "自动重试已用尽：[directory_response_invalid] 115 目录响应格式异常",
        True, TaskState.PENDING_ORGANIZE,
    )
    retried = engine.store.retry(task["id"])
    assert retried["state"] == TaskState.PENDING_ORGANIZE.value

    engine.organizer.organize_task_file = AsyncMock(return_value={
        "cloudPath": "/Media/电影/测试电影/测试电影.mkv",
    })
    engine._search = AsyncMock()
    engine._submit_transfer = AsyncMock()
    monkeypatch.setattr(
        engine, "_drive", lambda _drive_id: ({"id": "drive"}, SimpleNamespace()),
    )
    asyncio.run(engine.process(retried))
    assert engine.organizer.organize_task_file.await_count == 1
    engine._search.assert_not_awaited()
    engine._submit_transfer.assert_not_awaited()
    assert engine.store.get_task(task["id"])["state"] == TaskState.PENDING_STRM.value

    failure = Pan115DirectoryResponseError()
    assert failure.code == "directory_response_invalid"
    assert "响应格式异常" in str(failure)
    conn.close()


def test_organize_follows_the_surviving_copy_and_clears_its_predecessor_strm(monkeypatch, tmp_path):
    """整理去重换掉的那个文件，本地 .strm 必须跟着走。

    留下来的话 Emby 里会多出一集，指向一个已经被删掉的 115 文件——正是
    体积比较想要避免的重复。刮削写的 .nfo 按 .strm 命名，不跟着走就留下一份
    描述已删文件的元数据。转存目录下的路径从来没有 .strm，不该被当成媒体库
    路径去推算。
    """
    conn, engine = engine_for(tmp_path)
    monkeypatch.setattr(
        engine, "_drive", lambda _drive_id: ({"id": "drive"}, SimpleNamespace()),
    )

    def ready_to_organize(identifier, tmdb_id):
        subscription = movie_subscription(identifier) | {"tmdb_id": tmdb_id}
        engine.subscription_repo.add(subscription)
        created, _ = engine.store.create_task(subscription, 0, 0)
        engine.store.transition(created["id"], TaskState.SEARCHING, "search", "测试")
        engine.store.transition(created["id"], TaskState.PENDING_TRANSFER, "search", "测试")
        engine.store.transition(created["id"], TaskState.TRANSFERRING, "transfer", "测试")
        engine.store.transition(
            created["id"], TaskState.PENDING_ORGANIZE, "transfer", "测试",
            {"cloud_file_id": "file-new", "pickcode": "pc-new",
             "cloud_path": "/incoming/raw.mkv"},
        )
        return created

    task = ready_to_organize("movie-organize-replaced", 9011)

    stale = tmp_path / "media" / "电影" / "测试电影" / "旧版.strm"
    stale.parent.mkdir(parents=True)
    stale.write_text("https://media.example.com/redirect?x=1", encoding="utf-8")
    stale_nfo = stale.with_suffix(".nfo")
    stale_nfo.write_text("<movie/>", encoding="utf-8")

    engine.organizer.organize_task_file = AsyncMock(return_value={
        "cloudPath": "/Media/电影/测试电影/测试电影.mkv",
        "removed": ["/Media/电影/测试电影/旧版.mkv", "/incoming/raw.mkv"],
    })
    asyncio.run(engine._organize(engine.store.get_task(task["id"])))
    assert not stale.exists() and not stale_nfo.exists()
    moved = engine.store.get_task(task["id"])
    assert moved["state"] == TaskState.PENDING_STRM.value
    assert "画质更好" in engine.store.events(task["id"])[-1]["detail"]

    # 反过来：库里的版本胜出时，后续阶段要改用它的 id 与 pickcode。
    task = ready_to_organize("movie-organize-kept", 9012)
    engine.organizer.organize_task_file = AsyncMock(return_value={
        "cloudPath": "/Media/电影/测试电影/留下的.mkv",
        "cloudFileId": "file-old",
        "pickcode": "pc-old",
        "keptExisting": True,
        "removed": ["/incoming/raw.mkv"],
    })
    asyncio.run(engine._organize(engine.store.get_task(task["id"])))
    kept = engine.store.get_task(task["id"])
    assert (kept["cloud_file_id"], kept["pickcode"], kept["cloud_path"]) == (
        "file-old", "pc-old", "/Media/电影/测试电影/留下的.mkv",
    )
    assert "保留原文件" in engine.store.events(task["id"])[-1]["detail"]
    conn.close()


def test_the_organize_event_spells_out_what_was_deleted_and_why(monkeypatch, tmp_path):
    """等人读到这条事件，删除已经发生了。

    「本次文件画质更好，已替换媒体库中的同集文件」是一句没法核对的话：赢的和
    输的分别是哪个文件、多大、凭哪一条判的，全都不在里面，而输的那份已经进了
    回收站，再也问不出来。
    """
    conn, engine = engine_for(tmp_path)
    monkeypatch.setattr(
        engine, "_drive", lambda _drive_id: ({"id": "drive"}, SimpleNamespace()),
    )
    subscription = movie_subscription("movie-organize-audit") | {"tmdb_id": 9013}
    engine.subscription_repo.add(subscription)
    task, _ = engine.store.create_task(subscription, 0, 0)
    engine.store.transition(task["id"], TaskState.SEARCHING, "search", "测试")
    engine.store.transition(task["id"], TaskState.PENDING_TRANSFER, "search", "测试")
    engine.store.transition(task["id"], TaskState.TRANSFERRING, "transfer", "测试")
    engine.store.transition(
        task["id"], TaskState.PENDING_ORGANIZE, "transfer", "测试",
        {"cloud_file_id": "file-new", "pickcode": "pc-new",
         "cloud_path": "/incoming/raw.mkv"},
    )

    engine.organizer.organize_task_file = AsyncMock(return_value={
        "cloudPath": "/Media/电影/测试电影/测试电影.2160p.mkv",
        "removed": ["/Media/电影/测试电影/旧版.mkv"],
        "decision": {
            "rule": "quality",
            "axis": "分辨率",
            "kept": {"name": "raw.2160p.HDR.mkv", "size": 5_600_000_000,
                     "origin": "incoming"},
            "removed": [{"name": "旧版.1080p.mkv", "size": 1_500_000_000,
                         "origin": "library"}],
        },
    })
    asyncio.run(engine._organize(engine.store.get_task(task["id"])))

    assert engine.store.events(task["id"])[-1]["detail"].splitlines() == [
        "本次文件画质更好，已替换媒体库中的同集文件（1 个）",
        "留下 raw.2160p.HDR.mkv（本次）：2160p · HDR · 5.2 GB",
        "删除 旧版.1080p.mkv（媒体库）：1080p · 1.4 GB",
        "判定依据 分辨率",
    ]
    conn.close()


def test_duplicate_receive_reconciliation_recovers_only_target_files(tmp_path):
    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("duplicate-reconcile")
    engine.subscription_repo.add(subscription)
    task, _ = engine.store.create_task(subscription, 0, 0)
    transfer = engine.store.find_or_create_transfer(
        task["id"], "https://115.com/s/duplicate", "drive", "/incoming",
    )
    engine.store.update_transfer(
        transfer["id"],
        submit_result={
            "result": {"type": "share", "duplicate": True},
            "duplicateSearchAt": None,
        },
    )
    client = SimpleNamespace(search=AsyncMock(return_value=[
        CloudFile("inside", "测试电影.mkv", "/incoming/测试电影.mkv", 10, False, pickcode="pc"),
        CloudFile("outside", "测试电影 S01E02.mkv", "/Media/测试电影 S01E02.mkv", 20, False),
        CloudFile("folder", "测试电影", "/incoming/测试电影", 0, True),
    ]))

    recovered = asyncio.run(
        engine._recover_duplicate_received_files(
            engine.store.get_task(task["id"]), client,
            engine.store.get_transfer(transfer["id"]), "/incoming",
        )
    )
    assert [item["id"] for item in recovered] == ["inside"]
    assert client.search.await_count == 1
    assert engine.store.get_transfer(transfer["id"])["submit_result"]["duplicateSearchAt"]
    conn.close()


def test_shared_transfer_retry_resets_group_once(tmp_path):
    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("shared-retry")
    subscription.update({"kind": "tv", "season": 1, "tmdb_id": 902, "title": "测试剧集"})
    engine.subscription_repo.add(subscription)
    first, _ = engine.store.create_task(subscription, 1, 1)
    second, _ = engine.store.create_task(subscription, 1, 2)
    for task in (first, second):
        engine.store.transition(task["id"], TaskState.SEARCHING, "search", "测试")
        engine.store.transition(task["id"], TaskState.PENDING_TRANSFER, "search", "测试")
        engine.store.transition(task["id"], TaskState.TRANSFERRING, "transfer", "测试")
        engine.store.fail(
            task["id"], "transfer", "transfer_failed", "115 未确认", True,
            TaskState.PENDING_TRANSFER,
        )
    transfer_id = "shared-transfer"
    now = iso()
    conn.execute(
        """INSERT INTO transfer_job
           (id, url, url_hash, drive_id, target_dir, state, created_at, updated_at,
            failure_code, receive_phase)
           VALUES (?, ?, ?, ?, ?, 'failed', ?, ?, ?, 'failed')""",
        (transfer_id, "https://115.com/s/shared", "shared-url", "drive", "/incoming", now, now, "transfer_failed"),
    )
    conn.execute(
        """INSERT INTO transfer_job_task(transfer_job_id, task_id) VALUES (?, ?), (?, ?)""",
        (transfer_id, first["id"], transfer_id, second["id"]),
    )
    conn.execute(
        """UPDATE pipeline_task SET transfer_job_id = ?, cloud_drive_id = ?
           WHERE id IN (?, ?)""",
        (transfer_id, "drive", first["id"], second["id"]),
    )
    conn.commit()

    retried = engine.store.retry(first["id"])
    sibling = engine.store.get_task(second["id"])
    # 一条转存承载几集，重试要把这几集一起带回来。
    assert retried["state"] == TaskState.PENDING_TRANSFER.value
    assert sibling["state"] == TaskState.PENDING_TRANSFER.value
    # 「一起回来」不等于「一起去敲 115」：只有被点的那一集带着旧转存的编号，
    # 由它去核验、作废、建出替换的那一条；兄弟集晚一步醒来挂上去就行。
    assert engine.store.get_task(first["id"])["retry_transfer_id"] == transfer_id
    assert sibling["retry_transfer_id"] is None
    assert sibling["next_run_at"] > retried["next_run_at"]
    conn.close()


def test_missing_cloud_paths_fail_before_any_115_request(monkeypatch, tmp_path):
    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("cloud-path-required")
    engine.subscription_repo.add(subscription)
    task, _ = engine.store.create_task(subscription, 0, 0)
    engine.store.transition(task["id"], TaskState.SEARCHING, "search", "测试")
    engine.store.transition(task["id"], TaskState.PENDING_TRANSFER, "search", "测试")

    def unexpected_115_request():
        raise AssertionError("未配置目录时不得请求 115")

    engine.config.tempDir = ""
    monkeypatch.setattr(engine, "_default_drive", unexpected_115_request)
    asyncio.run(engine._submit_transfer(task))
    failed = engine.store.get_task(task["id"])
    assert failed["state"] == TaskState.FAILED.value
    assert failed["failure_code"] == "tempDir_not_configured"
    assert "未选择 115 临时目录" in failed["failure_detail"]
    assert engine.store.retry(task["id"])["state"] == TaskState.PENDING_TRANSFER.value

    task = engine.store.get_task(task["id"])
    engine.store.transition(task["id"], TaskState.TRANSFERRING, "transfer", "测试")
    asyncio.run(engine._confirm_transfer(engine.store.get_task(task["id"])))
    assert engine.store.get_task(task["id"])["failure_code"] == "tempDir_not_configured"

    retry = engine.store.retry(task["id"])
    engine.store.transition(
        retry["id"], TaskState.PENDING_ORGANIZE, "transfer", "测试",
        {"cloud_file_id": "file", "cloud_path": "/raw.mkv", "cloud_drive_id": "drive"},
    )
    engine.config.targetDir = ""
    monkeypatch.setattr(engine, "_drive", unexpected_115_request)
    asyncio.run(engine._organize(engine.store.get_task(task["id"])))
    failed = engine.store.get_task(task["id"])
    assert failed["failure_code"] == "targetDir_not_configured"
    assert "未选择 115 媒体目录" in failed["failure_detail"]
    assert engine.store.retry(task["id"])["state"] == TaskState.PENDING_ORGANIZE.value
    conn.close()


def _tv_for_adoption(engine, slug, episodes):
    """A two-episode show whose TMDB answers are fixed."""
    tv = {
        **movie_subscription(slug), "title": "测试剧", "tmdb_id": 902,
        "kind": "tv", "season": 1, "category": "剧集",
    }
    engine.subscription_repo.add(tv)
    engine.tmdb = SimpleNamespace(
        tv_show_details=AsyncMock(return_value=SimpleNamespace(
            expected_episodes={1: len(episodes)}, first_air_date="2024-03-08", poster_path=None,
        )),
        season_episodes=AsyncMock(return_value=episodes),
    )
    return tv


def test_an_episode_that_arrived_elsewhere_stops_being_chased(tmp_path):
    """整季包把这一集铺进库里之后，逐集任务不该还在队列里等它。"""

    conn, engine = engine_for(tmp_path)
    tv = _tv_for_adoption(engine, "tv-adopt", [
        {"season": 1, "episode": 1, "title": "第一集", "air_date": "2026-01-01", "aired": True},
        {"season": 1, "episode": 2, "title": "第二集", "air_date": "2026-01-02", "aired": True},
    ])
    assert asyncio.run(engine.reconcile_subscription(tv))["created"] == 2
    # E1 到货了——由别的来源，不是这条任务自己转存的。
    engine.snapshots.replace_emby_snapshot("server", [], [
        _episode_snapshot_row(emby_item_id="ep-1", season=1, episode=1),
    ])

    result = asyncio.run(engine.reconcile_subscription(tv))

    assert result["adopted"] == 1
    assert result["created"] == 0
    states = {
        (row["season"], row["episode"]): row["state"]
        for row in conn.execute(
            "SELECT season, episode, state FROM pipeline_task WHERE subscription_id = ?",
            (tv["id"],),
        )
    }
    assert states == {(1, 1): "adopted", (1, 2): "pending_search"}
    settled = conn.execute(
        "SELECT completed_at FROM pipeline_task WHERE season = 1 AND episode = 1"
    ).fetchone()[0]
    assert settled, "被收编的任务要留下落定时间，清理水位靠它排序"
    conn.close()


def test_a_failure_whose_episode_turned_up_is_no_longer_a_failure(tmp_path):
    """失败任务也要收编：它要的东西已经在库里，没人还能对它做什么。"""

    conn, engine = engine_for(tmp_path)
    tv = _tv_for_adoption(engine, "tv-adopt-failed", [
        {"season": 1, "episode": 1, "title": "第一集", "air_date": "2026-01-01", "aired": True},
    ])
    asyncio.run(engine.reconcile_subscription(tv))
    task = conn.execute(
        "SELECT id FROM pipeline_task WHERE subscription_id = ?", (tv["id"],)
    ).fetchone()[0]
    engine.store.transition(task, TaskState.SEARCHING, "search", "开始检索")
    engine.store.fail(
        task, "search", "non_retryable_error", "已确认失效的分享链接不能转存",
        False, TaskState.PENDING_SEARCH,
    )
    assert engine.store.get_task(task)["state"] == "failed"
    engine.snapshots.replace_emby_snapshot("server", [], [
        _episode_snapshot_row(emby_item_id="ep-1", season=1, episode=1),
    ])

    assert asyncio.run(engine.reconcile_subscription(tv))["adopted"] == 1

    assert engine.store.get_task(task)["state"] == "adopted"
    conn.close()


def test_being_adopted_reads_the_same_as_finishing():
    """收编和自己跑完，状态名一样：看的人只关心这一集在不在库里。"""

    assert STATE_LABELS[TaskState.ADOPTED] == STATE_LABELS[TaskState.COMPLETED]


def test_an_adopted_task_stops_reserving_its_episode(tmp_path):
    """被收编不等于永久占位：这一集要是又没了，还能重新排任务。"""

    conn, engine = engine_for(tmp_path)
    tv = _tv_for_adoption(engine, "tv-adopt-slot", [
        {"season": 1, "episode": 1, "title": "第一集", "air_date": "2026-01-01", "aired": True},
    ])
    asyncio.run(engine.reconcile_subscription(tv))
    engine.snapshots.replace_emby_snapshot("server", [], [
        _episode_snapshot_row(emby_item_id="ep-1", season=1, episode=1),
    ])
    asyncio.run(engine.reconcile_subscription(tv))
    # 文件从库里消失了，快照跟着空掉。
    engine.snapshots.replace_emby_snapshot("server", [], [])

    assert asyncio.run(engine.reconcile_subscription(tv))["created"] == 1

    states = sorted(
        row[0] for row in conn.execute(
            "SELECT state FROM pipeline_task WHERE subscription_id = ?", (tv["id"],)
        )
    )
    assert states == ["adopted", "pending_search"]
    conn.close()


def _settled_show(engine, slug):
    """A show that has stopped airing and whose only episode is on the shelf."""
    tv = _tv_for_adoption(engine, slug, [
        {"season": 1, "episode": 1, "title": "第一集", "air_date": "2026-01-01", "aired": True},
    ])
    engine.snapshots.replace_emby_snapshot("server", [], [
        _episode_snapshot_row(emby_item_id="ep-1", season=1, episode=1),
    ])
    asyncio.run(engine.reconcile_subscription(tv))
    engine.snapshots.record_series_status(902, "Ended")
    engine.tmdb.tv_show_details.reset_mock()
    return tv


def test_a_finished_show_that_is_all_here_stops_being_chased(tmp_path):
    """完结又收齐的订阅没有下文了，每半小时再问 TMDB 一遍只会得到同一个答案。"""

    conn, engine = engine_for(tmp_path)
    tv = _settled_show(engine, "tv-settled")

    result = asyncio.run(engine.reconcile_subscription(tv))

    assert result["settled"] is True
    assert result["created"] == 0
    engine.tmdb.tv_show_details.assert_not_awaited()
    conn.close()


def test_a_finished_show_still_missing_an_episode_keeps_working(tmp_path):
    """完结不等于收齐。缺着的那一集才是这条订阅存在的理由。"""

    conn, engine = engine_for(tmp_path)
    tv = _tv_for_adoption(engine, "tv-ended-gap", [
        {"season": 1, "episode": 1, "title": "第一集", "air_date": "2026-01-01", "aired": True},
        {"season": 1, "episode": 2, "title": "第二集", "air_date": "2026-01-02", "aired": True},
    ])
    engine.snapshots.replace_emby_snapshot("server", [], [
        _episode_snapshot_row(emby_item_id="ep-1", season=1, episode=1),
    ])
    engine.snapshots.record_series_status(902, "Ended")

    result = asyncio.run(engine.reconcile_subscription(tv))

    assert result["settled"] is False
    assert result["created"] == 1, "E1 已经在库里，只有缺着的 E2 该排任务"
    conn.close()


def test_a_show_that_is_still_airing_is_never_settled(tmp_path):
    """追平只是暂时的：这部剧还会更新，下一集得有人去接。"""

    conn, engine = engine_for(tmp_path)
    tv = _settled_show(engine, "tv-airing")
    engine.snapshots.record_series_status(902, "Returning Series")

    result = asyncio.run(engine.reconcile_subscription(tv))

    assert result["settled"] is False
    engine.tmdb.tv_show_details.assert_awaited()
    conn.close()


def test_losing_an_episode_puts_a_settled_subscription_back_to_work(tmp_path):
    """收工是节流不是终态：Emby 少了一集，它自己就该回来接着干。"""

    conn, engine = engine_for(tmp_path)
    tv = _settled_show(engine, "tv-settled-loss")
    assert asyncio.run(engine.reconcile_subscription(tv))["settled"] is True
    engine.snapshots.replace_emby_snapshot("server", [], [])

    assert asyncio.run(engine.reconcile_subscription(tv))["created"] == 1
    conn.close()


def test_a_settled_subscription_still_re_checks_once_the_cache_goes_stale(tmp_path):
    """收工靠的是本地已播集表。表旧了，结论就不作数——一周后必须重新算一次。"""

    conn, engine = engine_for(tmp_path)
    tv = _settled_show(engine, "tv-settled-stale")
    assert engine.subscription_settled(tv) is True
    stale = iso(utcnow() - timedelta(days=8))
    with conn:
        conn.execute("UPDATE tmdb_episode_cache SET fetched_at = ?", (stale,))

    assert engine.subscription_settled(tv) is False

    assert asyncio.run(engine.reconcile_subscription(tv))["settled"] is False
    engine.tmdb.tv_show_details.assert_awaited()
    conn.close()


def test_a_hand_pressed_restart_reconciles_a_settled_subscription_anyway(tmp_path):
    """「重新开始」是用户亲手按的，比这层节流大。"""

    conn, engine = engine_for(tmp_path)
    tv = _settled_show(engine, "tv-settled-force")

    result = asyncio.run(engine.reconcile_subscription(tv, force=True))

    assert result["settled"] is False
    engine.tmdb.tv_show_details.assert_awaited()
    conn.close()


def test_a_movie_already_in_the_library_settles_its_task(tmp_path):
    """电影任务用 (0, 0) 记座位，收编走的是同一条路。"""

    conn, engine = engine_for(tmp_path)
    movie = movie_subscription("movie-adopt")
    engine.subscription_repo.add(movie)
    assert asyncio.run(engine.reconcile_subscription(movie))["created"] == 1
    engine.snapshots.replace_emby_snapshot("server", [{
        "library_id": "library", "emby_item_id": "movie-1",
        "tmdb_id": movie["tmdb_id"], "title": "测试电影", "kind": "movie",
    }], [])

    assert asyncio.run(engine.reconcile_subscription(movie))["adopted"] == 1

    assert conn.execute(
        "SELECT state FROM pipeline_task WHERE subscription_id = ?", (movie["id"],)
    ).fetchone()[0] == "adopted"
    conn.close()


def test_pipeline_reconcile_dispatch_helpers_and_retry(monkeypatch, tmp_path):
    conn, engine = engine_for(tmp_path)
    movie = movie_subscription("movie-reconcile")
    engine.subscription_repo.add(movie)
    result = asyncio.run(engine.reconcile_subscription(movie))
    assert result["created"] == 1
    # The frequent reconcile path may calculate missing work, but it must not
    # silently turn into a frequent PanSou request.
    assert conn.execute("SELECT COUNT(*) FROM resource_fetch_job").fetchone()[0] == 0

    tv = {
        **movie_subscription("tv-reconcile"),
        "title": "测试剧",
        "tmdb_id": 902,
        "kind": "tv",
        "season": 1,
        "category": "剧集",
    }
    engine.subscription_repo.add(tv)
    engine.tmdb = SimpleNamespace(
        tv_show_details=AsyncMock(return_value=SimpleNamespace(
            expected_episodes={1: 2}, first_air_date="2024-03-08", poster_path=None,
        )),
        season_episodes=AsyncMock(return_value=[
            {"season": 1, "episode": 1, "title": "第一集", "air_date": "2026-01-01", "aired": True},
            {"season": 1, "episode": 2, "title": "第二集", "air_date": "2026-01-02", "aired": True},
        ]),
    )
    result = asyncio.run(engine.reconcile_subscription(tv))
    assert result["created"] == 2
    all_result = asyncio.run(engine.reconcile_all())
    assert all_result["subscriptions"] == 2

    methods = [
        (TaskState.PENDING_SEARCH, "_search"),
        (TaskState.PENDING_TRANSFER, "_submit_transfer"),
        (TaskState.TRANSFERRING, "_confirm_transfer"),
        (TaskState.PENDING_ORGANIZE, "_organize"),
        (TaskState.PENDING_STRM, "_generate_strm"),
        (TaskState.PENDING_EMBY, "_request_emby"),
        (TaskState.AWAITING_EMBY, "_confirm_emby"),
    ]
    for index, (state, name) in enumerate(methods):
        mocked = AsyncMock()
        monkeypatch.setattr(engine, name, mocked)
        asyncio.run(engine.process({"id": f"dispatch-{index}", "state": state.value}))
        mocked.assert_awaited_once()

    retry_task = engine.store.list_tasks(subscription_id=movie["id"])[0]
    engine._schedule_search_retry(retry_task, "无资源", network_error=True)
    updated = engine.store.get_task(retry_task["id"])
    assert updated["attempt_count"] == 1
    transition = Mock()
    monkeypatch.setattr(engine.store, "transition", transition)
    engine._schedule_business_retry(
        {**updated, "state": TaskState.PENDING_TRANSFER.value},
        "临时错误",
    )
    transition.assert_called_once()
    assert engine._stage(TaskState.ORGANIZING.value) == "organize"
    assert engine._resume_state(TaskState.GENERATING_STRM.value) == TaskState.PENDING_STRM
    assert engine._titles(tv) == ["测试剧", "Test Movie"]
    assert engine._category({"kind": "tv"}) == "剧集"
    assert parse_iso("bad") is None and parse_iso(None) is None
    assert parse_iso("2026-01-01T00:00:00") is not None


def test_automatic_prewarm_only_queries_when_structured_catalog_has_a_gap(tmp_path):
    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("conditional-prewarm")
    engine.subscription_repo.add(subscription)
    asyncio.run(engine.reconcile_subscription(subscription))

    queued = engine.prewarm_subscription(
        subscription, priority=80, reason="subscription_initial", force=False,
    )
    assert queued == 2  # title + original title, each one real provider request
    before = conn.execute("SELECT COUNT(*) FROM resource_fetch_job").fetchone()[0]

    engine.resources.ingest(
        "telegram", "测试电影 Test Movie 2026 1080p",
        "https://115.com/s/conditional-resource",
        source_key="conditional-resource", source_name="频道",
    )
    assert engine.resources.classify_for_subscription(subscription) == 1
    assert engine.prewarm_subscription(
        subscription, priority=80, reason="subscription_initial", force=False,
    ) == 0
    assert conn.execute("SELECT COUNT(*) FROM resource_fetch_job").fetchone()[0] == before
    conn.close()


def test_prewarm_scope_gates_automatic_work_but_never_the_manual_button(tmp_path):
    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("scoped-prewarm")
    engine.subscription_repo.add(subscription)
    asyncio.run(engine.reconcile_subscription(subscription))

    def matrix():
        return [
            engine.prewarm_allowed(reason)
            for reason in ("emby_new_missing", "subscription_initial", "manual")
        ]

    assert engine.config.resourcePrewarmScope == "subscriptions"
    assert matrix() == [True, True, True]

    # 仅新缺集：新建订阅那一次不再自动检索。
    engine.config.resourcePrewarmScope = "missing"
    assert matrix() == [True, False, True]

    # 设置管的是 MediaAuto 自己的行为，不该把人手动点的按钮也一起关掉。
    engine.config.resourcePrewarmScope = "disabled"
    assert matrix() == [False, False, True]

    before = conn.execute("SELECT COUNT(*) FROM resource_fetch_job").fetchone()[0]
    assert engine.prewarm_subscription(
        subscription, priority=80, reason="emby_new_missing", force=False,
    ) == 0
    assert conn.execute("SELECT COUNT(*) FROM resource_fetch_job").fetchone()[0] == before
    assert engine.prewarm_subscription(
        subscription, priority=20, reason="manual", force=True,
    ) == 2

    conn.close()


def test_new_structured_resource_refreshes_stale_manual_candidates_locally(tmp_path):
    conn, engine = engine_for(tmp_path)
    subscription = {
        "id": "manual-candidate-refresh", "title": "将夜", "original_title": "将夜",
        "tmdb_id": 282136, "season": 1, "kind": "tv", "enabled": True,
        "start_episode": 1, "category": "剧集", "aliases": "",
    }
    engine.subscription_repo.add(subscription)
    for suffix in ("old-a", "old-b"):
        engine.resources.ingest(
            "telegram", f"将夜 S01E06 {suffix}", f"https://115.com/s/{suffix}",
            source_key=f"tg:{suffix}", source_name="旧候选",
        )
    engine.resources.classify_for_subscription(subscription)
    task, _ = engine.store.create_task(subscription, 1, 6)
    park_at_manual_selection(engine, task, subscription)
    assert engine.store.get_task(task["id"])["state"] == TaskState.AWAITING_SELECTION.value
    assert len(engine.store.candidates(task["id"])) == 2

    resource_id, _ = engine.resources.ingest(
        "pansou", "电视剧：将夜 (2026) - S01E06", "https://115.com/s/new-candidate",
        source_key="pansou:new-candidate", source_name="tg:gimy115",
    )
    result = engine.classify_collected_resources("将夜")
    refreshed = engine.store.candidates(task["id"])

    assert result["refreshed"] == 1
    assert {item["resource_id"] for item in refreshed} >= {resource_id}
    assert len(refreshed) == 3
    event_count = len(engine.store.events(task["id"]))
    unchanged = engine.refresh_task_candidates(task["id"])
    assert unchanged["changed"] is False
    assert len(engine.store.events(task["id"])) == event_count
    conn.close()


def test_empty_refresh_keeps_the_candidates_the_chooser_is_showing(tmp_path):
    """刷新扑空不能把人工选源的列表清成空的。

    待人工选源存在的意义就是让人从里面挑一个，而状态机没有从这里退回等待资源的
    路；真把候选清空了，这一集就只剩一个点不动的空对话框。
    """

    conn, engine = engine_for(tmp_path)
    subscription = {
        "id": "empty-refresh", "title": "将夜", "original_title": "将夜",
        "tmdb_id": 282136, "season": 1, "kind": "tv", "enabled": True,
        "start_episode": 1, "category": "剧集", "aliases": "",
    }
    engine.subscription_repo.add(subscription)
    for suffix in ("keep-a", "keep-b"):
        engine.resources.ingest(
            "telegram", f"将夜 S01E06 {suffix}", f"https://115.com/s/{suffix}",
            source_key=f"tg:{suffix}", source_name="旧候选",
        )
    engine.resources.classify_for_subscription(subscription)
    task, _ = engine.store.create_task(subscription, 1, 6)
    park_at_manual_selection(engine, task, subscription)
    assert engine.store.get_task(task["id"])["state"] == TaskState.AWAITING_SELECTION.value
    assert len(engine.store.candidates(task["id"])) == 2

    engine._local_catalog_candidates = lambda *args, **kwargs: []
    result = engine.refresh_task_candidates(task["id"])

    assert result["changed"] is False
    assert result["catalogMatchCount"] == 0
    assert result["candidateCount"] == 2
    assert len(engine.store.candidates(task["id"])) == 2
    assert engine.store.get_task(task["id"])["state"] == TaskState.AWAITING_SELECTION.value
    conn.close()


def test_periodic_resource_refresh_has_twenty_outbound_query_budget(tmp_path):
    conn, engine = engine_for(tmp_path)
    for index in range(15):
        subscription = {
            **movie_subscription(f"refresh-{index}"),
            "title": f"刷新电影 {index}", "original_title": f"Refresh Movie {index}",
            "tmdb_id": 10000 + index,
        }
        engine.subscription_repo.add(subscription)
        asyncio.run(engine.reconcile_subscription(subscription))

    async def finish_one_fetch():
        pending = engine.resources.acquire_fetch()
        if pending:
            engine.resources.finish_fetch(pending, "success", 0)

    engine._process_resource_fetch = finish_one_fetch
    center = JobCenter(conn, engine, SimpleNamespace())
    job_id = center.enqueue_resource_refresh("manual")["jobId"]
    job = center.store.acquire()
    assert job and job["id"] == job_id
    asyncio.run(center._execute(job))

    assert conn.execute(
        "SELECT COUNT(*) FROM resource_fetch_job WHERE provider = 'pansou'"
    ).fetchone()[0] == 20
    skipped = conn.execute(
        "SELECT COUNT(*) FROM subscription_resource_refresh WHERE last_skip_reason = 'capacity'"
    ).fetchone()[0]
    assert skipped == 5
    assert conn.execute("SELECT COUNT(*) FROM transfer_job").fetchone()[0] == 0
    conn.close()


def test_pansou_returns_none_when_the_api_address_is_unset(tmp_path):
    conn, engine = engine_for(tmp_path)
    engine.config.pansouAPIAddress = ""
    assert engine._pansou() is None
    conn.close()


def test_pansou_builds_an_engine_pointed_at_the_configured_address(tmp_path):
    conn, engine = engine_for(tmp_path)
    result = engine._pansou()
    assert isinstance(result, PansouSearchEngine)
    assert result.base_url == "http://pansou.invalid"
    conn.close()


def test_refresh_pansou_health_skips_a_recent_check_even_when_unhealthy(monkeypatch, tmp_path):
    conn, engine = engine_for(tmp_path)
    now = utcnow()
    engine.store.save_pansou_runtime(
        healthy=0, last_checked_at=iso(now - timedelta(minutes=1)), error_code="unavailable",
    )
    monkeypatch.setattr(
        engine, "_pansou", Mock(side_effect=AssertionError("5 分钟内不该再探一次")),
    )

    asyncio.run(engine._refresh_pansou_health_if_due(now))

    assert engine.store.pansou_runtime()["error_code"] == "unavailable"
    conn.close()


def test_refresh_pansou_health_forces_a_check_past_the_recency_guard(monkeypatch, tmp_path):
    conn, engine = engine_for(tmp_path)
    now = utcnow()
    engine.store.save_pansou_runtime(
        healthy=0, last_checked_at=iso(now - timedelta(minutes=1)), error_code="unavailable",
    )
    health = AsyncMock(return_value={"status": "ok"})
    monkeypatch.setattr(engine, "_pansou", lambda: SimpleNamespace(health=health))

    asyncio.run(engine._refresh_pansou_health_if_due(now, force=True))

    health.assert_awaited_once()
    assert engine.store.pansou_runtime()["healthy"] == 1
    conn.close()


def test_refresh_pansou_health_records_not_configured_without_an_address(tmp_path):
    conn, engine = engine_for(tmp_path)
    engine.config.pansouAPIAddress = ""

    asyncio.run(engine._refresh_pansou_health_if_due(utcnow()))

    runtime = engine.store.pansou_runtime()
    assert runtime["healthy"] == 0
    assert runtime["error_code"] == "not_configured"
    conn.close()


def test_refresh_pansou_health_records_a_healthy_response(monkeypatch, tmp_path):
    conn, engine = engine_for(tmp_path)
    health = AsyncMock(return_value={
        "status": "ok", "auth_enabled": True, "channels_count": 5, "plugin_count": 2,
    })
    monkeypatch.setattr(engine, "_pansou", lambda: SimpleNamespace(health=health))

    asyncio.run(engine._refresh_pansou_health_if_due(utcnow()))

    runtime = engine.store.pansou_runtime()
    assert runtime["healthy"] == 1
    assert runtime["auth_enabled"] == 1
    assert runtime["channel_count"] == 5
    assert runtime["plugin_count"] == 2
    assert runtime["error_code"] is None
    conn.close()


def test_refresh_pansou_health_records_an_outage(monkeypatch, tmp_path):
    conn, engine = engine_for(tmp_path)
    health = AsyncMock(side_effect=PansouSearchError("盘搜连不上"))
    monkeypatch.setattr(engine, "_pansou", lambda: SimpleNamespace(health=health))

    asyncio.run(engine._refresh_pansou_health_if_due(utcnow()))

    runtime = engine.store.pansou_runtime()
    assert runtime["healthy"] == 0
    assert runtime["error_code"] == "unavailable"
    conn.close()


def test_scheduler_loop_runs_the_due_automations_directly_without_a_job_center(
    monkeypatch, tmp_path,
):
    """没有 JobCenter 时，调度循环自己把两条到期的自动化各跑一遍。"""

    conn, engine = engine_for(tmp_path)
    # 迁移会把 next_run_at 提前算到下一个真实的 cron 时刻；测试要它们立刻到期。
    conn.execute(
        "UPDATE automation_schedule SET next_run_at = NULL "
        "WHERE id IN ('subscription.reconcile', 'emby.sync')"
    )
    sync = AsyncMock()
    reconcile = AsyncMock()
    monkeypatch.setattr(engine, "sync_library_and_prewarm", sync)
    monkeypatch.setattr(engine, "reconcile_all", reconcile)
    monkeypatch.setattr(engine, "_refresh_pansou_health_if_due", AsyncMock())

    async def fake_sleep(seconds):
        if seconds == 30:
            engine.closed = True

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    asyncio.run(engine._scheduler_loop())

    sync.assert_awaited_once()
    reconcile.assert_awaited_once_with(sync_emby=True)
    rows = conn.execute(
        "SELECT id, last_run_at, next_run_at FROM automation_schedule "
        "WHERE id IN ('subscription.reconcile', 'emby.sync')"
    ).fetchall()
    assert all(row["last_run_at"] is not None for row in rows)
    assert all(row["next_run_at"] is not None for row in rows)
    conn.close()


def test_scheduler_loop_defers_to_the_job_center_when_one_is_wired_up(monkeypatch, tmp_path):
    conn, engine = engine_for(tmp_path)
    # 迁移会把 next_run_at 提前算到下一个真实的 cron 时刻；测试要它们立刻到期。
    conn.execute(
        "UPDATE automation_schedule SET next_run_at = NULL "
        "WHERE id IN ('subscription.reconcile', 'emby.sync')"
    )
    engine.job_center = Mock()
    sync = AsyncMock()
    reconcile = AsyncMock()
    monkeypatch.setattr(engine, "sync_library_and_prewarm", sync)
    monkeypatch.setattr(engine, "reconcile_all", reconcile)
    monkeypatch.setattr(engine, "_refresh_pansou_health_if_due", AsyncMock())

    async def fake_sleep(seconds):
        if seconds == 30:
            engine.closed = True

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    asyncio.run(engine._scheduler_loop())

    engine.job_center.enqueue_automation.assert_any_call("subscription.reconcile", "scheduled")
    engine.job_center.enqueue_automation.assert_any_call("emby.sync", "scheduled")
    # JobCenter 接管之后，两条内建分支不该再被直接调用。
    sync.assert_not_called()
    reconcile.assert_not_called()
    conn.close()


def test_scheduler_loop_one_automations_failure_does_not_block_the_rest(monkeypatch, tmp_path):
    conn, engine = engine_for(tmp_path)
    # 迁移会把 next_run_at 提前算到下一个真实的 cron 时刻；测试要它们立刻到期。
    conn.execute(
        "UPDATE automation_schedule SET next_run_at = NULL "
        "WHERE id IN ('subscription.reconcile', 'emby.sync')"
    )
    sync = AsyncMock()
    reconcile = AsyncMock(side_effect=RuntimeError("reconcile 挂了"))
    monkeypatch.setattr(engine, "sync_library_and_prewarm", sync)
    monkeypatch.setattr(engine, "reconcile_all", reconcile)
    monkeypatch.setattr(engine, "_refresh_pansou_health_if_due", AsyncMock())

    async def fake_sleep(seconds):
        if seconds == 30:
            engine.closed = True

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    asyncio.run(engine._scheduler_loop())

    # 报错的那一条没有拖累另一条：emby.sync 照常执行完并写回了下一次时间。
    sync.assert_awaited_once()
    row = conn.execute(
        "SELECT next_run_at FROM automation_schedule WHERE id = 'emby.sync'"
    ).fetchone()
    assert row["next_run_at"] is not None
    failed_row = conn.execute(
        "SELECT last_run_at FROM automation_schedule WHERE id = 'subscription.reconcile'"
    ).fetchone()
    assert failed_row["last_run_at"] is None
    conn.close()


def _worker_task_in_transferring(engine, subscription):
    """把一个新任务直接推到 TRANSFERRING，供 worker 循环测试复用。"""
    task, _ = engine.store.create_task(subscription, 0, 0)
    engine.store.transition(task["id"], TaskState.SEARCHING, "search", "测试")
    engine.store.transition(task["id"], TaskState.PENDING_TRANSFER, "search", "测试")
    engine.store.transition(task["id"], TaskState.TRANSFERRING, "transfer", "测试")
    return engine.store.get_task(task["id"])


def test_worker_loop_sleeps_one_second_when_theres_nothing_to_do(monkeypatch, tmp_path):
    conn, engine = engine_for(tmp_path)
    process = AsyncMock()
    monkeypatch.setattr(engine, "process", process)
    slept: list[float] = []

    async def fake_sleep(seconds):
        slept.append(seconds)
        engine.closed = True

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    asyncio.run(engine._worker_loop())

    assert slept == [1]
    process.assert_not_called()
    conn.close()


def test_worker_loop_dispatches_the_acquired_task_to_process(tmp_path):
    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("worker-dispatch")
    engine.subscription_repo.add(subscription)
    task, _ = engine.store.create_task(subscription, 0, 0)

    async def fake_process(acquired):
        assert acquired["id"] == task["id"]
        engine.closed = True

    process = AsyncMock(side_effect=fake_process)
    engine.process = process

    asyncio.run(engine._worker_loop())

    process.assert_awaited_once()
    conn.close()


def test_worker_loop_releases_a_circuit_broken_task_that_stays_in_place(tmp_path):
    """熔断发生时任务本就该待在原地：resume 状态和当前状态一样，只需释放租约。"""

    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("worker-circuit-release")
    engine.subscription_repo.add(subscription)
    task = _worker_task_in_transferring(engine, subscription)

    async def fake_process(acquired):
        engine.closed = True
        raise Pan115CircuitOpenError(90)

    engine.process = fake_process

    asyncio.run(engine._worker_loop())

    updated = engine.store.get_task(task["id"])
    assert updated["state"] == TaskState.TRANSFERRING.value
    assert updated["lease_until"] is None
    assert updated["next_run_at"] is not None
    conn.close()


def test_worker_loop_reroutes_a_circuit_broken_task_to_its_resume_state(tmp_path):
    """resume 状态和当前状态不一样时（如 awaiting_emby），要真的转移过去。"""

    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("worker-circuit-reroute")
    engine.subscription_repo.add(subscription)
    task, _ = engine.store.create_task(subscription, 0, 0)
    engine.store.set_fields(task["id"], state=TaskState.AWAITING_EMBY.value)

    async def fake_process(acquired):
        engine.closed = True
        raise Pan115CircuitOpenError(45)

    engine.process = fake_process

    asyncio.run(engine._worker_loop())

    updated = engine.store.get_task(task["id"])
    assert updated["state"] == TaskState.PENDING_EMBY.value
    row = conn.execute(
        "SELECT stage, to_state, detail FROM pipeline_event WHERE task_id = ? "
        "ORDER BY created_at DESC LIMIT 1",
        (task["id"],),
    ).fetchone()
    assert row["stage"] == "risk_control"
    assert row["to_state"] == TaskState.PENDING_EMBY.value
    assert "45 秒" in row["detail"]
    conn.close()


def test_worker_loop_fails_the_task_on_a_credential_error(tmp_path):
    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("worker-credential")
    engine.subscription_repo.add(subscription)
    task = _worker_task_in_transferring(engine, subscription)

    async def fake_process(acquired):
        engine.closed = True
        raise Pan115CredentialError("凭据已失效")

    engine.process = fake_process

    asyncio.run(engine._worker_loop())

    updated = engine.store.get_task(task["id"])
    assert updated["state"] == TaskState.FAILED.value
    assert updated["failure_code"] == "credential_invalid"
    assert updated["failure_stage"] == "transfer"
    assert updated["retryable"] == 1
    assert updated["resume_state"] == TaskState.TRANSFERRING.value
    conn.close()


def test_worker_loop_releases_the_task_and_reraises_on_cancellation(tmp_path):
    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("worker-cancel")
    engine.subscription_repo.add(subscription)
    task, _ = engine.store.create_task(subscription, 0, 0)

    async def fake_process(acquired):
        raise asyncio.CancelledError()

    engine.process = fake_process

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(engine._worker_loop())

    updated = engine.store.get_task(task["id"])
    assert updated["lease_until"] is None
    conn.close()


def test_worker_loop_records_a_non_retryable_error_against_the_current_state(tmp_path):
    """``_search`` 一进门就转到 SEARCHING；失败要记在这个当下状态上，不是
    worker 拿到手时那份 PENDING_SEARCH 的旧快照。"""

    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("worker-non-retryable")
    engine.subscription_repo.add(subscription)
    task, _ = engine.store.create_task(subscription, 0, 0)

    async def fake_process(acquired):
        engine.store.transition(acquired["id"], TaskState.SEARCHING, "search", "测试")
        engine.closed = True
        raise ValueError("解析失败")

    engine.process = fake_process

    asyncio.run(engine._worker_loop())

    updated = engine.store.get_task(task["id"])
    assert updated["state"] == TaskState.FAILED.value
    assert updated["failure_code"] == "non_retryable_error"
    assert updated["failure_stage"] == "search"
    assert updated["retryable"] == 0
    assert updated["resume_state"] == TaskState.PENDING_SEARCH.value
    conn.close()


def test_worker_loop_schedules_a_business_retry_for_a_directory_error(tmp_path):
    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("worker-directory-error")
    engine.subscription_repo.add(subscription)
    task = _worker_task_in_transferring(engine, subscription)

    async def fake_process(acquired):
        engine.closed = True
        raise Pan115DirectoryError("目标目录状态未确认")

    engine.process = fake_process

    asyncio.run(engine._worker_loop())

    updated = engine.store.get_task(task["id"])
    # 第一次失败不判死刑：Pan115DirectoryError 走的是业务重试，不是直接 fail。
    assert updated["state"] == TaskState.TRANSFERRING.value
    assert updated["attempt_count"] == 1
    row = conn.execute(
        "SELECT detail FROM pipeline_event WHERE task_id = ? ORDER BY created_at DESC LIMIT 1",
        (task["id"],),
    ).fetchone()
    assert "[directory_check_unconfirmed]" in row["detail"]
    conn.close()


def test_worker_loop_schedules_a_business_retry_for_a_generic_error(tmp_path):
    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("worker-generic-error")
    engine.subscription_repo.add(subscription)
    task = _worker_task_in_transferring(engine, subscription)

    async def fake_process(acquired):
        engine.closed = True
        raise RuntimeError("网络超时")

    engine.process = fake_process

    asyncio.run(engine._worker_loop())

    updated = engine.store.get_task(task["id"])
    assert updated["state"] == TaskState.TRANSFERRING.value
    assert updated["attempt_count"] == 1
    row = conn.execute(
        "SELECT detail FROM pipeline_event WHERE task_id = ? ORDER BY created_at DESC LIMIT 1",
        (task["id"],),
    ).fetchone()
    assert "[transient_error]" in row["detail"]
    conn.close()


def test_process_resource_fetch_is_a_no_op_without_a_pending_job(tmp_path):
    conn, engine = engine_for(tmp_path)
    monkeypatch_engine = Mock(side_effect=AssertionError("没有作业不该碰 PanSou"))
    engine._pansou = monkeypatch_engine

    asyncio.run(engine._process_resource_fetch())

    monkeypatch_engine.assert_not_called()
    conn.close()


def test_process_resource_fetch_fails_fast_when_pansou_is_not_configured(tmp_path):
    conn, engine = engine_for(tmp_path)
    engine.config.pansouAPIAddress = ""
    engine.resources.schedule_fetch(
        "pansou", "未配置查询", "movie", 0, priority=5, reason="manual",
    )

    asyncio.run(engine._process_resource_fetch())

    query = engine.resources.query("pansou", "未配置查询", "movie", 0)
    assert query["state"] == "failed"
    assert query["error_code"] == "not_configured"
    assert conn.execute(
        "SELECT state FROM resource_fetch_job WHERE query_text = '未配置查询'"
    ).fetchone()[0] == "completed"
    conn.close()


def test_process_resource_fetch_ingests_hits_and_classifies_on_success(monkeypatch, tmp_path):
    conn, engine = engine_for(tmp_path)
    engine.resources.schedule_fetch(
        "pansou", "命中查询", "movie", 0, priority=5, reason="manual",
    )
    hits = [
        ResourceHit(title="命中查询 4K", link="https://115.com/s/hit-a", source="盘搜"),
        ResourceHit(title="命中查询 1080p", link="https://115.com/s/hit-b", source="盘搜"),
    ]
    search = AsyncMock(return_value=hits)
    monkeypatch.setattr(engine, "_pansou", lambda: SimpleNamespace(search=search))
    classify = Mock(return_value={})
    monkeypatch.setattr(engine, "classify_collected_resources", classify)

    asyncio.run(engine._process_resource_fetch())

    search.assert_awaited_once_with("命中查询", None)
    classify.assert_called_once_with(query="命中查询")
    query = engine.resources.query("pansou", "命中查询", "movie", 0)
    assert query["state"] == "success"
    assert query["result_count"] == 2
    assert conn.execute(
        "SELECT COUNT(*) FROM resource_query_result WHERE query_id = ?", (query["id"],)
    ).fetchone()[0] == 2
    conn.close()


@pytest.mark.parametrize(
    "status_code, expected_code",
    [(429, "rate_limited"), (500, "unavailable"), (None, "unavailable")],
)
def test_process_resource_fetch_maps_provider_errors_to_error_codes(
    monkeypatch, tmp_path, status_code, expected_code,
):
    conn, engine = engine_for(tmp_path)
    engine.resources.schedule_fetch(
        "pansou", "出错查询", "movie", 0, priority=5, reason="manual",
    )
    search = AsyncMock(side_effect=PansouSearchError("盘搜连不上", status_code, 120))
    monkeypatch.setattr(engine, "_pansou", lambda: SimpleNamespace(search=search))

    asyncio.run(engine._process_resource_fetch())

    query = engine.resources.query("pansou", "出错查询", "movie", 0)
    assert query["state"] == "failed"
    assert query["error_code"] == expected_code
    conn.close()


def test_process_resource_fetch_throttles_back_to_back_calls(monkeypatch, tmp_path):
    """两秒自节流：上一次刚发生过，这一次要先补足剩下的等待再动手。"""

    conn, engine = engine_for(tmp_path)
    engine.resources.schedule_fetch(
        "pansou", "节流查询", "movie", 0, priority=5, reason="manual",
    )
    engine._last_pansou_fetch_at = utcnow() - timedelta(seconds=0.5)
    search = AsyncMock(return_value=[])
    monkeypatch.setattr(engine, "_pansou", lambda: SimpleNamespace(search=search))
    slept: list[float] = []

    async def fake_sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    asyncio.run(engine._process_resource_fetch())

    assert len(slept) == 1
    assert 1.0 < slept[0] <= 1.5
    search.assert_awaited_once()
    conn.close()


def test_search_takes_the_top_ranked_candidate_instead_of_asking(tmp_path):
    """同一集有好几个字幕组发布时，检索不再停下来等人点一下。

    排序已经排出了第一名：画质在前，发布时间是平局的裁判。旧的判据是「候选恰好
    只有一条」，于是资源越多越走不动——三条一模一样的 nyaa 磁力，人也只能凭卡
    片上看不出差别的信息随手挑一个。
    """

    conn, engine = engine_for(tmp_path)
    subscription = {
        "id": "auto-pick", "title": "仙逆", "original_title": "仙逆",
        "tmdb_id": 259537, "season": 1, "kind": "tv", "enabled": True,
        "start_episode": 1, "category": "剧集", "aliases": "",
    }
    engine.subscription_repo.add(subscription)
    engine.resources.ingest(
        "telegram", "仙逆 S01E151 1080p", "https://115.com/s/pick-sd",
        source_key="tg:pick-sd", source_name="频道甲",
        published_at="2026-08-20T00:00:00+00:00",
    )
    engine.resources.ingest(
        "telegram", "仙逆 S01E151 2160p", "https://115.com/s/pick-4k-old",
        source_key="tg:pick-4k-old", source_name="频道乙",
        published_at="2026-08-21T00:00:00+00:00",
    )
    engine.resources.ingest(
        "telegram", "仙逆 S01E151 2160p", "https://115.com/s/pick-4k-new",
        source_key="tg:pick-4k-new", source_name="频道丙",
        published_at="2026-08-22T00:00:00+00:00",
    )
    engine.resources.classify_for_subscription(subscription)
    task, _ = engine.store.create_task(subscription, 1, 151)

    asyncio.run(engine._search(task))

    current = engine.store.get_task(task["id"])
    assert current["state"] == TaskState.PENDING_TRANSFER.value
    assert len(engine.store.candidates(task["id"])) == 3
    selected = engine.store.selected_candidate(task["id"])
    # 4K 压过 1080p，两个 4K 之间取发布时间更新的那一版。
    assert selected["url"] == "https://115.com/s/pick-4k-new"
    # 界面上排第一的必须就是被选中的那一条，否则「为什么是它」讲不通。
    assert engine.store.candidates(task["id"])[0]["id"] == selected["id"]
    conn.close()


def test_pipeline_waits_for_structured_catalog_instead_of_live_source_search(tmp_path):
    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("catalog-only")
    engine.subscription_repo.add(subscription)
    task, _ = engine.store.create_task(subscription, 0, 0)

    asyncio.run(engine._search(task))

    current = engine.store.get_task(task["id"])
    assert current["state"] == TaskState.WAITING_RESOURCE.value
    assert conn.execute("SELECT COUNT(*) FROM resource_fetch_job").fetchone()[0] == 0
    conn.close()
    conn.close()


def test_pending_provider_cannot_extend_the_confirmation_deadline(monkeypatch, tmp_path):
    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("share-pending-forever")
    engine.subscription_repo.add(subscription)
    engine.resources.ingest(
        "pansou",
        "测试电影 Test Movie 2026 1080p",
        "https://115.com/s/share-pending?password=1234",
        source_key="pipeline:share-pending",
        source_name="PanSou", access_code="1234",
    )
    task, _ = engine.store.create_task(subscription, 0, 0)
    asyncio.run(engine._search(task))
    candidate = engine.store.selected_candidate(task["id"])
    monkeypatch.setattr(engine, "_pansou_check", AsyncMock(return_value={
        resource_url_hash(candidate["transfer_url"]): {
            "state": "ok", "expires_at": iso(utcnow() + timedelta(hours=1)),
        }
    }))
    drive_client = SimpleNamespace(
        ensure_dir_id=AsyncMock(return_value="incoming"),
        list=AsyncMock(return_value=[]),
        offload=AsyncMock(return_value={
            "type": "share", "share_code": "share-pending", "target_cid": "incoming",
        }),
        # 115 keeps reporting the receive as still running, with an id.
        share_receive_status=AsyncMock(return_value={
            "found": True, "state": "pending", "providerReceiveId": "receive-1",
        }),
    )
    monkeypatch.setattr(engine, "_default_drive", lambda: ({"id": "drive", "name": "115"}, drive_client))
    monkeypatch.setattr(engine, "_drive", lambda _id: ({"id": "drive", "name": "115"}, drive_client))
    asyncio.run(engine._submit_transfer(task))
    transfer_id = engine.store.get_task(task["id"])["transfer_job_id"]
    original_deadline = engine.store.get_transfer(transfer_id)["deadline_at"]
    assert original_deadline

    for _ in range(3):
        engine.store.update_transfer(
            transfer_id, last_checked_at=iso(utcnow() - timedelta(minutes=3))
        )
        asyncio.run(engine._confirm_transfer(engine.store.get_task(task["id"])))
        transfer = engine.store.get_transfer(transfer_id)
        assert transfer["receive_phase"] == "waiting_confirmation"
        # The deadline set at submission time must survive every poll.
        assert transfer["deadline_at"] == original_deadline
    assert engine.store.get_task(task["id"])["state"] == TaskState.TRANSFERRING.value

    # Once the original deadline passes the transfer fails instead of polling
    # 115 forever.
    engine.store.update_transfer(
        transfer_id,
        deadline_at=iso(utcnow() - timedelta(seconds=1)),
        last_checked_at=iso(utcnow() - timedelta(minutes=3)),
    )
    asyncio.run(engine._confirm_transfer(engine.store.get_task(task["id"])))
    assert engine.store.get_task(task["id"])["state"] == TaskState.FAILED.value
    assert engine.store.get_transfer(transfer_id)["receive_phase"] == "timed_out"
    conn.close()


def test_confirmation_stops_after_the_receive_check_cap(monkeypatch, tmp_path):
    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("share-check-cap")
    engine.subscription_repo.add(subscription)
    engine.resources.ingest(
        "pansou",
        "测试电影 Test Movie 2026 1080p",
        "https://115.com/s/share-cap?password=1234",
        source_key="pipeline:share-cap",
        source_name="PanSou", access_code="1234",
    )
    task, _ = engine.store.create_task(subscription, 0, 0)
    asyncio.run(engine._search(task))
    candidate = engine.store.selected_candidate(task["id"])
    monkeypatch.setattr(engine, "_pansou_check", AsyncMock(return_value={
        resource_url_hash(candidate["transfer_url"]): {
            "state": "ok", "expires_at": iso(utcnow() + timedelta(hours=1)),
        }
    }))
    drive_client = SimpleNamespace(
        ensure_dir_id=AsyncMock(return_value="incoming"),
        list=AsyncMock(return_value=[]),
        offload=AsyncMock(return_value={
            "type": "share", "share_code": "share-cap", "target_cid": "incoming",
        }),
        share_receive_status=AsyncMock(return_value={
            "found": True, "state": "pending", "providerReceiveId": "receive-1",
        }),
    )
    monkeypatch.setattr(engine, "_default_drive", lambda: ({"id": "drive", "name": "115"}, drive_client))
    monkeypatch.setattr(engine, "_drive", lambda _id: ({"id": "drive", "name": "115"}, drive_client))
    asyncio.run(engine._submit_transfer(task))
    transfer_id = engine.store.get_task(task["id"])["transfer_job_id"]

    # A clock that never reaches the deadline still must not poll forever.
    engine.store.update_transfer(
        transfer_id,
        receive_check_count=pipeline_module.TRANSFER_RECEIVE_MAX_CHECKS,
        last_checked_at=iso(utcnow() - timedelta(minutes=3)),
    )
    asyncio.run(engine._confirm_transfer(engine.store.get_task(task["id"])))
    assert engine.store.get_task(task["id"])["state"] == TaskState.FAILED.value
    assert engine.store.get_transfer(transfer_id)["receive_phase"] == "timed_out"
    conn.close()


def _share_task_awaiting_confirmation(monkeypatch, tmp_path, identifier, status):
    """Drive a share task to TRANSFERRING with a stubbed provider status."""
    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription(identifier)
    engine.subscription_repo.add(subscription)
    engine.resources.ingest(
        "pansou",
        "测试电影 Test Movie 2026 1080p",
        f"https://115.com/s/{identifier}?password=1234",
        source_key=f"pipeline:{identifier}",
        source_name="PanSou", access_code="1234",
    )
    task, _ = engine.store.create_task(subscription, 0, 0)
    asyncio.run(engine._search(task))
    candidate = engine.store.selected_candidate(task["id"])
    monkeypatch.setattr(engine, "_pansou_check", AsyncMock(return_value={
        resource_url_hash(candidate["transfer_url"]): {
            "state": "ok", "expires_at": iso(utcnow() + timedelta(hours=1)),
        }
    }))
    drive_client = SimpleNamespace(
        ensure_dir_id=AsyncMock(return_value="incoming"),
        list=AsyncMock(return_value=[]),
        offload=AsyncMock(return_value={
            "type": "share", "share_code": identifier, "target_cid": "incoming",
        }),
        share_receive_status=AsyncMock(return_value=status),
    )
    monkeypatch.setattr(engine, "_default_drive", lambda: ({"id": "drive", "name": "115"}, drive_client))
    monkeypatch.setattr(engine, "_drive", lambda _id: ({"id": "drive", "name": "115"}, drive_client))
    asyncio.run(engine._submit_transfer(task))
    transfer_id = engine.store.get_task(task["id"])["transfer_job_id"]
    engine.store.update_transfer(
        transfer_id, last_checked_at=iso(utcnow() - timedelta(minutes=3))
    )
    asyncio.run(engine._confirm_transfer(engine.store.get_task(task["id"])))
    return conn, engine, task["id"], transfer_id


def test_provider_target_mismatch_fails_instead_of_adopting_foreign_files(monkeypatch, tmp_path):
    conn, engine, task_id, transfer_id = _share_task_awaiting_confirmation(
        monkeypatch, tmp_path, "share-target-mismatch",
        {"found": True, "state": "pending", "providerReceiveId": "r-1",
         "providerTargetCid": "some-other-folder"},
    )
    # A receive record pointing at a different folder is not this transfer.
    assert engine.store.get_task(task_id)["state"] == TaskState.FAILED.value
    transfer = engine.store.get_transfer(transfer_id)
    assert transfer["failure_code"] == "provider_target_mismatch"
    assert transfer["receive_phase"] == "failed"
    conn.close()


def test_provider_reported_failure_stops_the_task(monkeypatch, tmp_path):
    conn, engine, task_id, transfer_id = _share_task_awaiting_confirmation(
        monkeypatch, tmp_path, "share-provider-failed",
        {"found": True, "state": "failed", "providerReceiveId": "r-2",
         "providerMessage": "分享已失效"},
    )
    assert engine.store.get_task(task_id)["state"] == TaskState.FAILED.value
    transfer = engine.store.get_transfer(transfer_id)
    assert transfer["failure_code"] == "provider_receive_failed"
    conn.close()


def test_provider_completed_without_files_is_not_treated_as_success(monkeypatch, tmp_path):
    conn, engine, task_id, transfer_id = _share_task_awaiting_confirmation(
        monkeypatch, tmp_path, "share-completed-empty",
        {"found": True, "state": "completed", "providerReceiveId": "r-3"},
    )
    # 115 claiming completion with an empty target directory must not advance
    # the task to organize; there is nothing to organize.
    assert engine.store.get_task(task_id)["state"] == TaskState.FAILED.value
    transfer = engine.store.get_transfer(transfer_id)
    assert transfer["failure_code"] == "provider_completed_no_files"
    conn.close()


# ``_confirm_transfer`` 自己那几道守卫、以及只有真走一遍 115 应答才碰得到的
# 分支，此前覆盖率里整段是空的。下面这组从「转存记录本身缺东西」到「稳定两
# 轮之后还是配不上文件」按顺序补齐。

def _task_in_transferring(engine, subscription):
    """把一个新任务直接推到 TRANSFERRING，跳过检索——这里只关心确认阶段本身。"""
    task, _ = engine.store.create_task(subscription, 0, 0)
    engine.store.transition(task["id"], TaskState.SEARCHING, "search", "测试")
    engine.store.transition(task["id"], TaskState.PENDING_TRANSFER, "search", "测试")
    engine.store.transition(task["id"], TaskState.TRANSFERRING, "transfer", "测试")
    return engine.store.get_task(task["id"])


def test_confirm_transfer_fails_fast_when_no_transfer_job_exists(tmp_path):
    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("confirm-no-transfer")
    engine.subscription_repo.add(subscription)
    task = _task_in_transferring(engine, subscription)
    asyncio.run(engine._confirm_transfer(task))
    after = engine.store.get_task(task["id"])
    assert after["state"] == TaskState.FAILED.value
    assert after["failure_code"] == "transfer_missing"
    assert after["resume_state"] == TaskState.PENDING_TRANSFER.value
    conn.close()


def test_confirm_transfer_fails_when_temp_dir_is_not_configured(tmp_path):
    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("confirm-no-tempdir")
    engine.subscription_repo.add(subscription)
    task = _task_in_transferring(engine, subscription)
    engine.store.find_or_create_transfer(
        task["id"], "https://115.com/s/confirm-no-tempdir", "drive", "",
    )
    engine.config.tempDir = ""
    asyncio.run(engine._confirm_transfer(engine.store.get_task(task["id"])))
    after = engine.store.get_task(task["id"])
    assert after["state"] == TaskState.FAILED.value
    assert after["failure_code"] == "tempDir_not_configured"
    assert after["resume_state"] == TaskState.PENDING_TRANSFER.value
    conn.close()


@pytest.mark.parametrize("failure_code, expects_reusable_wording", [
    pytest.param("transfer_failed", False, id="generic"),
    pytest.param("provider_unconfirmed", True, id="provider_unconfirmed"),
    pytest.param("duplicate_unresolved", True, id="duplicate_unresolved"),
])
def test_confirm_transfer_reports_a_transfer_thats_already_failed(
    monkeypatch, tmp_path, failure_code, expects_reusable_wording,
):
    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription(f"confirm-already-failed-{failure_code}")
    engine.subscription_repo.add(subscription)
    task = _task_in_transferring(engine, subscription)
    target_dir = engine._transfer_target_dir(task)
    transfer = engine.store.find_or_create_transfer(
        task["id"], "https://115.com/s/confirm-already-failed", "drive", target_dir,
    )
    engine.store.update_transfer(transfer["id"], state="failed", failure_code=failure_code)
    monkeypatch.setattr(
        engine, "_drive", lambda _id: ({"id": "drive", "name": "115"}, SimpleNamespace()),
    )
    asyncio.run(engine._confirm_transfer(engine.store.get_task(task["id"])))
    after = engine.store.get_task(task["id"])
    assert after["state"] == TaskState.FAILED.value
    assert after["failure_code"] == failure_code
    assert after["resume_state"] == TaskState.PENDING_TRANSFER.value
    if expects_reusable_wording:
        assert "可重新提交" in after["failure_detail"]
    else:
        assert "共享转存任务失败" in after["failure_detail"]
    conn.close()


def test_confirm_transfer_adopts_a_previously_recorded_provider_file_ref(monkeypatch, tmp_path):
    """上一轮 115 应答里记下的文件引用，这一轮不必再等一次应答就能用上。"""
    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("confirm-persisted-ref")
    engine.subscription_repo.add(subscription)
    task = _task_in_transferring(engine, subscription)
    target_dir = engine._transfer_target_dir(task)
    transfer = engine.store.find_or_create_transfer(
        task["id"], "https://115.com/s/confirm-persisted-ref", "drive", target_dir,
    )
    engine.store.update_transfer(
        transfer["id"],
        submit_result={"result": {"type": "share", "share_code": "x", "target_cid": "incoming"}},
        provider_file_refs=[{
            "id": "ref-old", "name": "测试电影.mkv",
            "path": f"{target_dir}/测试电影.mkv", "size": 500,
        }],
        last_checked_at=iso(utcnow() - timedelta(minutes=3)),
    )
    drive_client = SimpleNamespace(list=AsyncMock(return_value=[]))
    monkeypatch.setattr(engine, "_drive", lambda _id: ({"id": "drive", "name": "115"}, drive_client))
    asyncio.run(engine._confirm_transfer(engine.store.get_task(task["id"])))
    after = engine.store.get_transfer(transfer["id"])
    assert [item["id"] for item in after["discovered_files"]] == ["ref-old"]
    assert after["receive_phase"] == "discovered"
    conn.close()


def test_confirm_transfer_polls_an_offline_task_thats_still_pending(monkeypatch, tmp_path):
    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("confirm-offline-pending")
    engine.subscription_repo.add(subscription)
    task, _ = engine.store.create_task(subscription, 0, 0)
    engine.store.replace_candidates(task["id"], [{
        "title": "测试电影",
        "url": "ed2k://|file|confirm-offline-pending.mkv|1024|ABCDEFABCDEFABCDEFABCDEFABCDEF00|/",
        "high_confidence": True, "season_matched": True, "episode_matched": True,
    }])
    engine.store.transition(task["id"], TaskState.SEARCHING, "search", "测试")
    engine.store.select_candidate(task["id"], engine.store.candidates(task["id"])[0]["id"])
    task = engine.store.get_task(task["id"])
    drive_client = SimpleNamespace(
        ensure_dir_id=AsyncMock(return_value="incoming"),
        list=AsyncMock(return_value=[]),
        offload=AsyncMock(return_value={
            "type": "offline", "provider_state": "pending",
            "provider_receive_id": "offline-pending", "target_cid": "incoming",
        }),
        offline_task_status=AsyncMock(return_value={
            "state": "pending", "providerReceiveId": "offline-pending",
        }),
    )
    monkeypatch.setattr(engine, "_default_drive", lambda: ({"id": "drive", "name": "115"}, drive_client))
    monkeypatch.setattr(engine, "_drive", lambda _id: ({"id": "drive", "name": "115"}, drive_client))
    asyncio.run(engine._submit_transfer(engine.store.get_task(task["id"])))
    transfer_id = engine.store.get_task(task["id"])["transfer_job_id"]
    engine.store.update_transfer(transfer_id, last_checked_at=iso(utcnow() - timedelta(minutes=3)))
    asyncio.run(engine._confirm_transfer(engine.store.get_task(task["id"])))
    drive_client.offline_task_status.assert_awaited_once_with("offline-pending")
    after = engine.store.get_task(task["id"])
    assert after["state"] == TaskState.TRANSFERRING.value
    transfer = engine.store.get_transfer(transfer_id)
    assert transfer["provider_receive_state"] == "pending"
    assert transfer["receive_phase"] == "waiting_confirmation"
    conn.close()


def test_confirm_transfer_fails_when_an_offline_task_is_reported_failed(monkeypatch, tmp_path):
    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("confirm-offline-failed")
    engine.subscription_repo.add(subscription)
    task, _ = engine.store.create_task(subscription, 0, 0)
    engine.store.replace_candidates(task["id"], [{
        "title": "测试电影",
        "url": "ed2k://|file|confirm-offline-failed.mkv|1024|ABCDEFABCDEFABCDEFABCDEFABCDEF01|/",
        "high_confidence": True, "season_matched": True, "episode_matched": True,
    }])
    engine.store.transition(task["id"], TaskState.SEARCHING, "search", "测试")
    engine.store.select_candidate(task["id"], engine.store.candidates(task["id"])[0]["id"])
    task = engine.store.get_task(task["id"])
    drive_client = SimpleNamespace(
        ensure_dir_id=AsyncMock(return_value="incoming"),
        list=AsyncMock(return_value=[]),
        offload=AsyncMock(return_value={
            "type": "offline", "provider_state": "pending",
            "provider_receive_id": "offline-failed", "target_cid": "incoming",
        }),
        offline_task_status=AsyncMock(return_value={
            "state": "failed", "providerMessage": "任务已删除",
        }),
    )
    monkeypatch.setattr(engine, "_default_drive", lambda: ({"id": "drive", "name": "115"}, drive_client))
    monkeypatch.setattr(engine, "_drive", lambda _id: ({"id": "drive", "name": "115"}, drive_client))
    asyncio.run(engine._submit_transfer(engine.store.get_task(task["id"])))
    transfer_id = engine.store.get_task(task["id"])["transfer_job_id"]
    engine.store.update_transfer(transfer_id, last_checked_at=iso(utcnow() - timedelta(minutes=3)))
    asyncio.run(engine._confirm_transfer(engine.store.get_task(task["id"])))
    after = engine.store.get_task(task["id"])
    assert after["state"] == TaskState.FAILED.value
    assert after["failure_code"] == "offline_provider_failed"
    assert "任务已删除" in after["failure_detail"]
    conn.close()


def test_confirm_transfer_reconciles_a_duplicate_receive_through_the_confirm_call_site(
    monkeypatch, tmp_path,
):
    """确认阶段自己也会走到「重复接收」补救分支，不止靠直接调用那个助手函数。

    ``_recover_duplicate_received_files`` 本身另有直接测试（同文件靠前处），
    但从 ``_confirm_transfer`` 里触发它这条调用点（pipeline.py:2058-2075）
    此前从未被覆盖率报告数到过一次。
    """
    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("confirm-duplicate")
    engine.subscription_repo.add(subscription)
    engine.resources.ingest(
        "pansou", "测试电影 Test Movie 2026 1080p",
        "https://115.com/s/confirm-duplicate-share",
        source_key="pipeline:confirm-duplicate", source_name="PanSou",
    )
    task, _ = engine.store.create_task(subscription, 0, 0)
    asyncio.run(engine._search(task))
    task = engine.store.get_task(task["id"])
    candidate = engine.store.selected_candidate(task["id"])
    monkeypatch.setattr(engine, "_pansou_check", AsyncMock(return_value={
        candidate["url_hash"]: {
            "state": "ok", "expires_at": iso(utcnow() + timedelta(hours=1)),
        }
    }))
    target_dir = engine._transfer_target_dir(task)
    found = CloudFile(
        "dup-1", "测试电影.mkv", f"{target_dir}/测试电影.mkv", 1024, False, pickcode="pc",
    )
    drive_client = SimpleNamespace(
        ensure_dir_id=AsyncMock(return_value="incoming"),
        list=AsyncMock(return_value=[]),
        offload=AsyncMock(return_value={
            "type": "share", "provider_state": "duplicate", "duplicate": True,
            "share_code": "confirm-duplicate", "target_cid": "incoming",
        }),
        search=AsyncMock(return_value=[found]),
    )
    monkeypatch.setattr(engine, "_default_drive", lambda: ({"id": "drive", "name": "115"}, drive_client))
    monkeypatch.setattr(engine, "_drive", lambda _id: ({"id": "drive", "name": "115"}, drive_client))
    asyncio.run(engine._submit_transfer(task))
    transfer_id = engine.store.get_task(task["id"])["transfer_job_id"]
    assert engine.store.get_transfer(transfer_id)["receive_phase"] == "reconciling"
    engine.store.update_transfer(transfer_id, last_checked_at=iso(utcnow() - timedelta(minutes=3)))
    asyncio.run(engine._confirm_transfer(engine.store.get_task(task["id"])))
    drive_client.search.assert_awaited_once_with("测试电影")
    after = engine.store.get_transfer(transfer_id)
    assert [item["id"] for item in after["discovered_files"]] == ["dup-1"]
    assert after["receive_phase"] == "discovered"
    conn.close()


def test_confirm_transfer_treats_a_literal_duplicate_status_as_already_received(
    monkeypatch, tmp_path,
):
    conn, engine, task_id, transfer_id = _share_task_awaiting_confirmation(
        monkeypatch, tmp_path, "share-status-duplicate",
        {"found": True, "state": "duplicate", "providerReceiveId": "r-4"},
    )
    transfer = engine.store.get_transfer(transfer_id)
    assert transfer["provider_receive_state"] == "already_received"
    assert transfer["receive_phase"] == "waiting_confirmation"
    assert engine.store.get_task(task_id)["state"] == TaskState.TRANSFERRING.value
    conn.close()


def test_confirm_transfer_treats_provider_code_4100024_as_already_received(
    monkeypatch, tmp_path,
):
    conn, engine, task_id, transfer_id = _share_task_awaiting_confirmation(
        monkeypatch, tmp_path, "share-status-4100024",
        {"found": True, "state": "unknown", "providerCode": "4100024", "providerReceiveId": "r-5"},
    )
    transfer = engine.store.get_transfer(transfer_id)
    # 状态字面上没说「重复」，但 115 那个专用错误码等价于「已经收过」。
    assert transfer["provider_receive_state"] == "already_received"
    assert engine.store.get_task(task_id)["state"] == TaskState.TRANSFERRING.value
    conn.close()


def test_confirm_transfer_adopts_file_refs_from_a_fresh_receive_status(monkeypatch, tmp_path):
    conn, engine = engine_for(tmp_path)
    identifier = "share-status-refs"
    subscription = movie_subscription(identifier)
    engine.subscription_repo.add(subscription)
    engine.resources.ingest(
        "pansou", "测试电影 Test Movie 2026 1080p",
        f"https://115.com/s/{identifier}?password=1234",
        source_key=f"pipeline:{identifier}", source_name="PanSou", access_code="1234",
    )
    task, _ = engine.store.create_task(subscription, 0, 0)
    asyncio.run(engine._search(task))
    task = engine.store.get_task(task["id"])
    candidate = engine.store.selected_candidate(task["id"])
    monkeypatch.setattr(engine, "_pansou_check", AsyncMock(return_value={
        resource_url_hash(candidate["transfer_url"]): {
            "state": "ok", "expires_at": iso(utcnow() + timedelta(hours=1)),
        }
    }))
    target_dir = engine._transfer_target_dir(task)
    drive_client = SimpleNamespace(
        ensure_dir_id=AsyncMock(return_value="incoming"),
        list=AsyncMock(return_value=[]),
        offload=AsyncMock(return_value={
            "type": "share", "share_code": identifier, "target_cid": "incoming",
        }),
        share_receive_status=AsyncMock(return_value={
            "found": True, "state": "pending", "providerReceiveId": "r-6",
            "providerFileRefs": [{
                "id": "ref-1", "name": "测试电影.mkv",
                "path": f"{target_dir}/测试电影.mkv", "size": 999,
            }],
        }),
    )
    monkeypatch.setattr(engine, "_default_drive", lambda: ({"id": "drive", "name": "115"}, drive_client))
    monkeypatch.setattr(engine, "_drive", lambda _id: ({"id": "drive", "name": "115"}, drive_client))
    asyncio.run(engine._submit_transfer(task))
    transfer_id = engine.store.get_task(task["id"])["transfer_job_id"]
    engine.store.update_transfer(transfer_id, last_checked_at=iso(utcnow() - timedelta(minutes=3)))
    asyncio.run(engine._confirm_transfer(engine.store.get_task(task["id"])))
    transfer = engine.store.get_transfer(transfer_id)
    assert [item["id"] for item in transfer["discovered_files"]] == ["ref-1"]
    assert transfer["receive_phase"] == "discovered"
    conn.close()


def test_confirm_transfer_fails_the_task_when_stable_files_never_match(monkeypatch, tmp_path):
    """稳定观测两轮之后目录里的东西还是对不上——收尾走 ``_fail_unmatched_transfer``。

    这个方法本身另有直接调用的用例，但真正驱动到这条调用点（pipeline.py:
    2244-2245）此前从未被覆盖率报告数到过一次。
    """
    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("stable-but-unmatched")
    engine.subscription_repo.add(subscription)
    engine.resources.ingest(
        "pansou", "测试电影 Test Movie 2026 1080p",
        "https://115.com/s/stable-but-unmatched-share",
        source_key="pipeline:stable-but-unmatched", source_name="PanSou",
    )
    task, _ = engine.store.create_task(subscription, 0, 0)
    asyncio.run(engine._search(task))
    task = engine.store.get_task(task["id"])
    candidate = engine.store.selected_candidate(task["id"])
    monkeypatch.setattr(engine, "_pansou_check", AsyncMock(return_value={
        candidate["url_hash"]: {
            "state": "ok", "expires_at": iso(utcnow() + timedelta(hours=1)),
        }
    }))
    # 两个都不带片名的文件——单个的话会按「唯一一个视频」兜底选中，两个就只
    # 能是「分不出该选哪个」，逼着流程走到「找不到匹配」那条收尾。
    unrelated = [
        CloudFile("f1", "别的片子 A.mkv", "/incoming/别的片子 A.mkv", 1024, False),
        CloudFile("f2", "别的片子 B.mkv", "/incoming/别的片子 B.mkv", 1024, False),
    ]
    drive_client = SimpleNamespace(
        ensure_dir_id=AsyncMock(return_value="incoming"),
        list=AsyncMock(side_effect=[[], unrelated, unrelated, unrelated]),
        offload=AsyncMock(return_value={"accepted": True}),
    )
    monkeypatch.setattr(engine, "_default_drive", lambda: ({"id": "drive", "name": "115"}, drive_client))
    monkeypatch.setattr(engine, "_drive", lambda _id: ({"id": "drive", "name": "115"}, drive_client))
    asyncio.run(engine._submit_transfer(task))

    for _ in range(3):
        transfer = engine.store.get_transfer(engine.store.get_task(task["id"])["transfer_job_id"])
        engine.store.update_transfer(
            transfer["id"], last_checked_at=iso(utcnow() - timedelta(minutes=3)),
        )
        asyncio.run(engine._confirm_transfer(engine.store.get_task(task["id"])))
    after = engine.store.get_task(task["id"])
    assert after["state"] == TaskState.FAILED.value
    assert after["failure_code"] == "file_not_matched"
    assert after["resume_state"] == TaskState.PENDING_SEARCH.value
    assert "未找到与本任务季集明确匹配的视频文件" in after["failure_detail"]
    conn.close()


def test_reconcile_fills_in_the_air_date_the_library_folder_is_named_after(tmp_path):
    """整理 reads the year off the subscription and looks nothing up itself.

    A subscription created from 追更订阅 carries no date at all, and so did
    every subscription made before the column existed.  Those shows were filed
    as ``将夜 {tmdb-282136}`` with no year, which Emby then refused to match
    against the same show it already had.  Reconcile already fetches the
    detail record, so it can close the gap without a second TMDB call.
    """
    conn, engine = engine_for(tmp_path)
    tracked = {
        **movie_subscription("no-air-date"),
        "title": "将夜", "tmdb_id": 282136, "kind": "tv", "season": 1,
        "category": "剧集", "first_air_date": None,
    }
    engine.subscription_repo.add(tracked)
    engine.tmdb = SimpleNamespace(
        tv_show_details=AsyncMock(return_value=SimpleNamespace(
            expected_episodes={1: 1}, first_air_date="2026-04-23", poster_path=None,
        )),
        season_episodes=AsyncMock(return_value=[
            {"season": 1, "episode": 1, "title": "第一集",
             "air_date": "2026-04-23", "aired": True},
        ]),
    )

    asyncio.run(engine.reconcile_subscription(tracked))

    stored = conn.execute(
        "SELECT first_air_date FROM subscription WHERE id = ?", (tracked["id"],)
    ).fetchone()[0]
    assert stored == "2026-04-23"

    # A date the subscriber already supplied is theirs, not ours to overwrite.
    engine.tmdb.tv_show_details = AsyncMock(return_value=SimpleNamespace(
        expected_episodes={1: 1}, first_air_date="1999-09-09", poster_path=None,
    ))
    asyncio.run(engine.reconcile_subscription(tracked))
    assert conn.execute(
        "SELECT first_air_date FROM subscription WHERE id = ?", (tracked["id"],)
    ).fetchone()[0] == "2026-04-23"
    conn.close()


def test_strm_generation_queues_the_folder_that_holds_it(tmp_path):
    conn, engine = engine_for(tmp_path)
    queued = []
    engine.job_center = SimpleNamespace(
        enqueue_metadata_scrape=lambda **kwargs: queued.append(kwargs)
    )
    engine.tmdb = SimpleNamespace()
    root = tmp_path / "media"

    # 电影的 STRM 就落在条目目录里；剧集还隔着一层 Season N。
    engine._enqueue_metadata_scrape(
        {"tmdb_id": 438631, "media_kind": "movie"},
        root / "电影" / "沙丘 (2021) {tmdb-438631}" / "沙丘.strm",
    )
    engine._enqueue_metadata_scrape(
        {"tmdb_id": 259537, "media_kind": "tv"},
        root / "剧集" / "剑来 (2024) {tmdb-259537}" / "Season 1" / "S01E01.strm",
    )
    assert queued == [
        {"tmdb_id": 438631, "kind": "movie", "source": "pipeline",
         "media_dir": str(root / "电影" / "沙丘 (2021) {tmdb-438631}")},
        {"tmdb_id": 259537, "kind": "tv", "source": "pipeline",
         "media_dir": str(root / "剧集" / "剑来 (2024) {tmdb-259537}")},
    ]

    # 没匹配到 TMDB、没配 Key 都只是不刮，入库照常走完。
    engine._enqueue_metadata_scrape({"tmdb_id": None, "media_kind": "tv"}, root / "a.strm")
    engine.tmdb = None
    engine._enqueue_metadata_scrape({"tmdb_id": 1, "media_kind": "tv"}, root / "a.strm")
    assert len(queued) == 2

    # 派作业失败同样不能掀翻已经落盘的 STRM。
    engine.tmdb = SimpleNamespace()
    engine.job_center = SimpleNamespace(
        enqueue_metadata_scrape=Mock(side_effect=RuntimeError("作业中心不可用"))
    )
    engine._enqueue_metadata_scrape({"tmdb_id": 1, "media_kind": "movie"}, root / "a.strm")
    conn.close()


def _episode_snapshot_row(**overrides):
    row = {
        "server_id": "server", "library_id": "library",
        "series_item_id": "series-1", "season_item_id": "season-1",
        "emby_item_id": "ep-1", "tmdb_id": 902, "season": 1, "episode": 1,
        "title": "第1集", "synced_at": iso(),
    }
    row.update(overrides)
    return row


def test_unnumbered_emby_item_is_refreshed_by_file_name(tmp_path):
    """Emby reports host paths, so only the file name is comparable."""

    conn, engine = engine_for(tmp_path)
    engine.snapshots.replace_emby_snapshot("server", [], [_episode_snapshot_row()])
    engine.library_sync.season_episodes = AsyncMock(return_value=[
        SimpleNamespace(id="ep-1", sort_meta={"IndexNumber": "1"},
                        path="/vol1/1000/Media/剧集/某剧/Season 1/某剧.S01E01.strm"),
        SimpleNamespace(id="ep-stub", sort_meta={},
                        path="/vol1/1000/Media/剧集/某剧/Season 1/某剧.S01E02.strm"),
        SimpleNamespace(id="ep-other", sort_meta={},
                        path="/vol1/1000/Media/剧集/别的剧/Season 1/别的剧.S01E02.strm"),
    ])
    engine.library_sync.refresh = AsyncMock()
    asyncio.run(engine._repair_emby_stub({
        "tmdb_id": 902, "season": 1, "episode": 2,
        "media_server_id": "server",
        "local_strm_path": "/media/剧集/某剧/Season 1/某剧.S01E02.strm",
    }))
    engine.library_sync.refresh.assert_awaited_once_with(
        "server", "ep-stub", metadata_mode="FullRefresh",
    )
    conn.close()


def test_stub_repair_skips_items_that_already_have_a_number(tmp_path):
    conn, engine = engine_for(tmp_path)
    engine.snapshots.replace_emby_snapshot("server", [], [_episode_snapshot_row()])
    engine.library_sync.season_episodes = AsyncMock(return_value=[
        SimpleNamespace(id="ep-2", sort_meta={"IndexNumber": "2"},
                        path="/vol1/1000/Media/剧集/某剧/Season 1/某剧.S01E02.strm"),
    ])
    engine.library_sync.refresh = AsyncMock()
    asyncio.run(engine._repair_emby_stub({
        "tmdb_id": 902, "season": 1, "episode": 2,
        "media_server_id": "server",
        "local_strm_path": "/media/剧集/某剧/Season 1/某剧.S01E02.strm",
    }))
    engine.library_sync.refresh.assert_not_awaited()
    conn.close()


def test_stub_repair_needs_a_known_season_item(tmp_path):
    """Nothing of this season is in Emby yet, so there is no season to open."""

    conn, engine = engine_for(tmp_path)
    engine.library_sync.season_episodes = AsyncMock()
    asyncio.run(engine._repair_emby_stub({
        "tmdb_id": 902, "season": 1, "episode": 2,
        "media_server_id": "server",
        "local_strm_path": "/media/剧集/某剧/Season 1/某剧.S01E02.strm",
    }))
    engine.library_sync.season_episodes.assert_not_awaited()
    conn.close()


def test_the_sync_that_finds_the_episode_finishes_it_on_the_same_poll(tmp_path):
    """同步刚把快照写新，就当场再看一眼，不再白等 60 秒。

    确认这一步读的是本地快照，而快照只有库同步才会变。第 4 轮的顺序原来是
    「查快照（必然落空）→ 同步 → 等下一轮」，于是同步取回来的新数据要放满一
    分钟才有人读。正式环境上量过：快照 11:10:51 就写进了那一集，任务等到
    11:11:52 才确认。
    """

    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("sync-then-see")
    subscription.update({"kind": "tv", "tmdb_id": 903, "category": "剧集"})
    engine.subscription_repo.add(subscription)
    task, _ = engine.store.create_task(subscription, 1, 5)
    strm = "/media/剧集/某剧/Season 1/某剧.S01E05.strm"
    engine.store.set_fields(
        task["id"], state=TaskState.AWAITING_EMBY.value, attempt_count=3,
        media_server_id="server", media_library_id="library",
        local_strm_path=strm, strm_written_at="2026-09-04T03:06:50+00:00",
    )
    engine._repair_emby_stub = AsyncMock()

    async def sync_all():
        conn.execute(
            """INSERT INTO emby_episode_snapshot
               (id, server_id, library_id, series_item_id, emby_item_id,
                tmdb_id, season, episode, path, synced_at)
               VALUES ('s1','server','library','series','ep-5',903,1,5,?,?)""",
            (strm, "2026-09-04T03:10:51+00:00"),
        )
        conn.commit()
        return {}

    engine.library_sync.sync_all = AsyncMock(side_effect=sync_all)

    asyncio.run(engine._confirm_emby(engine.store.get_task(task["id"])))

    done = engine.store.get_task(task["id"])
    assert engine.library_sync.sync_all.await_count == 1
    assert done["state"] == TaskState.COMPLETED.value
    assert done["emby_item_id"] == "ep-5"
    conn.close()


def _awaiting_task(engine, identifier, *, episode=2, strm=None, snapshot=True):
    """一个停在 awaiting_emby 上的剧集任务。"""

    subscription = movie_subscription(identifier)
    subscription.update({"kind": "tv", "tmdb_id": 902, "category": "剧集"})
    engine.subscription_repo.add(subscription)
    task, _ = engine.store.create_task(subscription, 1, episode)
    if snapshot:
        engine.snapshots.replace_emby_snapshot("server", [], [_episode_snapshot_row()])
    engine.store.set_fields(
        task["id"], state=TaskState.AWAITING_EMBY.value,
        media_server_id="server", media_library_id="library",
        local_strm_path=strm or f"/media/剧集/某剧/Season 1/某剧.S01E{episode:02d}.strm",
    )
    return task


def test_a_numbered_item_is_confirmed_straight_from_emby_without_a_sync(tmp_path):
    """Emby 两秒就报出了新文件，确认不该再等快照。

    正式环境量过：STRM 写下去 2.2 秒 Emby 就有了这一集，任务却等到 241.4 秒才
    确认——确认只读快照，快照只有 sync_all 会刷新，而 sync_all 排在第 4 轮。
    """

    conn, engine = engine_for(tmp_path)
    task = _awaiting_task(engine, "probe-hit")
    engine.library_sync.season_episodes = AsyncMock(return_value=[
        SimpleNamespace(id="ep-2", sort_meta={"IndexNumber": "2"},
                        path="/vol1/1000/Media/剧集/某剧/Season 1/某剧.S01E02.strm"),
    ])
    engine.library_sync.sync_all = AsyncMock(return_value={})

    asyncio.run(engine._confirm_emby(engine.store.get_task(task["id"])))

    done = engine.store.get_task(task["id"])
    assert done["state"] == TaskState.COMPLETED.value
    assert done["emby_item_id"] == "ep-2"
    engine.library_sync.sync_all.assert_not_awaited()
    conn.close()


def test_a_stub_is_repaired_on_the_first_poll_and_rechecked_soon(tmp_path):
    """没有集号的那一版：当场修，而且下一轮排在 15 秒后，不是 60 秒。"""

    conn, engine = engine_for(tmp_path)
    task = _awaiting_task(engine, "probe-stub")
    engine.library_sync.season_episodes = AsyncMock(return_value=[
        SimpleNamespace(id="ep-stub", sort_meta={},
                        path="/vol1/1000/Media/剧集/某剧/Season 1/某剧.S01E02.strm"),
    ])
    engine.library_sync.refresh = AsyncMock()
    engine.library_sync.sync_all = AsyncMock(return_value={})

    asyncio.run(engine._confirm_emby(engine.store.get_task(task["id"])))

    engine.library_sync.refresh.assert_awaited_once_with(
        "server", "ep-stub", metadata_mode="FullRefresh",
    )
    engine.library_sync.sync_all.assert_not_awaited()
    waiting = engine.store.get_task(task["id"])
    assert waiting["state"] == TaskState.AWAITING_EMBY.value
    gap = datetime.fromisoformat(waiting["next_run_at"]) - utcnow()
    assert gap.total_seconds() <= 16
    conn.close()


def test_an_item_emby_numbered_as_another_episode_is_not_accepted(tmp_path):
    """同一季里别人的那一集，名字对不上就不能认——和快照那条判据一致。"""

    conn, engine = engine_for(tmp_path)
    task = _awaiting_task(engine, "probe-wrong")
    engine.library_sync.season_episodes = AsyncMock(return_value=[
        SimpleNamespace(id="ep-9", sort_meta={"IndexNumber": "9"},
                        path="/vol1/1000/Media/剧集/某剧/Season 1/某剧.S01E02.strm"),
    ])
    engine.library_sync.sync_all = AsyncMock(return_value={})

    asyncio.run(engine._confirm_emby(engine.store.get_task(task["id"])))

    assert engine.store.get_task(task["id"])["state"] == TaskState.AWAITING_EMBY.value
    conn.close()


def test_one_season_listing_serves_a_whole_batch_of_episodes(tmp_path):
    """整季转存的一批集共用一次列季请求，别一集问 Emby 一遍。"""

    conn, engine = engine_for(tmp_path)
    engine.library_sync.season_episodes = AsyncMock(return_value=[
        SimpleNamespace(id=f"ep-{number}", sort_meta={"IndexNumber": str(number)},
                        path=f"/vol1/1000/Media/剧集/某剧/Season 1/某剧.S01E{number:02d}.strm")
        for number in range(2, 6)
    ])
    engine.library_sync.sync_all = AsyncMock(return_value={})
    subscription = movie_subscription("batch")
    subscription.update({"kind": "tv", "tmdb_id": 902, "category": "剧集"})
    engine.subscription_repo.add(subscription)
    engine.snapshots.replace_emby_snapshot("server", [], [_episode_snapshot_row()])

    for episode in range(2, 6):
        task, _ = engine.store.create_task(subscription, 1, episode)
        engine.store.set_fields(
            task["id"], state=TaskState.AWAITING_EMBY.value,
            media_server_id="server", media_library_id="library",
            local_strm_path=f"/media/剧集/某剧/Season 1/某剧.S01E{episode:02d}.strm",
        )
        asyncio.run(engine._confirm_emby(engine.store.get_task(task["id"])))
        assert engine.store.get_task(task["id"])["state"] == TaskState.COMPLETED.value

    assert engine.library_sync.season_episodes.await_count == 1
    conn.close()


def test_without_a_season_to_open_confirmation_falls_back_to_the_snapshot(tmp_path):
    """电影，或这一季在快照里还没有 season_item_id——直查无从下手。

    这条回落保留原来的节奏：第 2、6 轮补一次媒体库扫描，第 4、12 轮同步快照。
    """

    conn, engine = engine_for(tmp_path)
    task = _awaiting_task(engine, "no-season", snapshot=False)
    engine.library_sync.season_episodes = AsyncMock()
    engine.library_sync.sync_all = AsyncMock(return_value={})
    engine.library_sync.refresh = AsyncMock()

    ladder = []
    for attempt in range(0, 6):
        engine.store.set_fields(task["id"], attempt_count=attempt)
        asyncio.run(engine._confirm_emby(engine.store.get_task(task["id"])))
        ladder.append((
            attempt + 1,
            engine.library_sync.refresh.await_count,
            engine.library_sync.sync_all.await_count,
        ))

    engine.library_sync.season_episodes.assert_not_awaited()
    # 第 2 轮补扫描，第 4 轮同步快照，第 6 轮再补一次扫描。
    assert ladder == [(1, 0, 0), (2, 1, 0), (3, 1, 0), (4, 1, 1), (5, 1, 1), (6, 2, 1)]
    conn.close()


def _transfer(engine, identifier, url):
    subscription = movie_subscription(identifier)
    engine.subscription_repo.add(subscription)
    task, _ = engine.store.create_task(subscription, 0, 0)
    return engine.store.find_or_create_transfer(task["id"], url, "drive", "/target")


def test_a_failed_transfer_stops_reporting_that_it_is_still_being_received(tmp_path):
    conn, engine = engine_for(tmp_path)
    transfer = _transfer(engine, "task-phase", "ed2k://|file|x.mkv|1|AB|/")
    assert transfer["receive_phase"] == "submitted"
    # The failure branches pass no phase of their own.
    updated = engine.store.update_transfer(
        transfer["id"], state="failed", failure_code="offline_unconfirmed",
    )
    assert updated["receive_phase"] == "failed"
    conn.close()


def test_an_explicit_phase_still_wins_over_the_state(tmp_path):
    conn, engine = engine_for(tmp_path)
    transfer = _transfer(engine, "task-phase-2", "ed2k://|file|y.mkv|1|AB|/")
    updated = engine.store.update_transfer(
        transfer["id"], state="failed", receive_phase="timed_out",
    )
    assert updated["receive_phase"] == "timed_out"
    conn.close()


def test_an_in_flight_transfer_keeps_waiting_to_be_received(tmp_path):
    conn, engine = engine_for(tmp_path)
    transfer = _transfer(engine, "task-phase-3", "ed2k://|file|z.mkv|1|AB|/")
    updated = engine.store.update_transfer(transfer["id"], state="transferring")
    assert updated["receive_phase"] == "submitted"
    conn.close()


def _emby_task(**overrides):
    task = {
        "id": "task-confirm", "media_kind": "tv", "tmdb_id": 902,
        "season": 1, "episode": 1,
        "local_strm_path": "/media/剧集/某剧/Season 1/某剧.S01E01.strm",
        "strm_written_at": "2026-08-24T08:00:00+00:00",
    }
    task.update(overrides)
    return task


def test_a_snapshot_older_than_the_strm_cannot_confirm_it(tmp_path):
    """The observed E187 false confirm: a row synced hours before the file."""

    conn, engine = engine_for(tmp_path)
    stale = [{"emby_item_id": "21356", "path": None,
              "synced_at": "2026-08-24T01:30:00+00:00"}]
    assert engine._snapshot_evidence(_emby_task(), stale) is None
    fresh = [{"emby_item_id": "21371",
              "path": "/vol1/1000/Media/剧集/某剧/Season 1/某剧.S01E01.strm",
              "synced_at": "2026-08-24T08:05:00+00:00"}]
    assert engine._snapshot_evidence(_emby_task(), fresh)["emby_item_id"] == "21371"
    conn.close()


def test_a_snapshot_naming_another_release_cannot_confirm_this_one(tmp_path):
    conn, engine = engine_for(tmp_path)
    sibling = [{
        "emby_item_id": "other",
        "path": "/vol1/1000/Media/剧集/某剧/Season 1/某剧.S01E01.1080p.strm",
        "synced_at": "2026-08-24T09:00:00+00:00",
    }]
    assert engine._snapshot_evidence(_emby_task(), sibling) is None
    conn.close()


def test_confirmation_picks_this_task_file_out_of_several_rows(tmp_path):
    conn, engine = engine_for(tmp_path)
    rows = [
        {"emby_item_id": "stale", "path": None,
         "synced_at": "2026-08-24T01:30:00+00:00"},
        {"emby_item_id": "sibling",
         "path": "/vol1/1000/Media/剧集/某剧/Season 1/某剧.S01E01.1080p.strm",
         "synced_at": "2026-08-24T09:00:00+00:00"},
        {"emby_item_id": "mine",
         "path": "/vol1/1000/Media/剧集/某剧/Season 1/某剧.S01E01.strm",
         "synced_at": "2026-08-24T09:00:00+00:00"},
    ]
    assert engine._snapshot_evidence(_emby_task(), rows)["emby_item_id"] == "mine"
    conn.close()


def test_a_task_from_before_the_columns_existed_still_confirms(tmp_path):
    """Neither judgement can run, so the old presence test has to stand."""

    conn, engine = engine_for(tmp_path)
    legacy = _emby_task(local_strm_path=None, strm_written_at=None)
    rows = [{"emby_item_id": "21356", "path": None, "synced_at": None}]
    assert engine._snapshot_evidence(legacy, rows)["emby_item_id"] == "21356"
    conn.close()


def test_a_snapshot_taken_before_the_paths_existed_still_confirms(tmp_path):
    """Deployed but not yet re-synced: identity is unknown, not failed."""

    conn, engine = engine_for(tmp_path)
    rows = [{"emby_item_id": "21371", "path": None,
             "synced_at": "2026-08-24T09:00:00+00:00"}]
    assert engine._snapshot_evidence(_emby_task(), rows)["emby_item_id"] == "21371"
    conn.close()


def test_a_confirmed_movie_must_also_be_the_file_this_task_wrote(tmp_path):
    conn, engine = engine_for(tmp_path)
    movie = _emby_task(media_kind="movie",
                       local_strm_path="/media/电影/某片 (2026)/某片.strm")
    rows = [{"emby_item_id": "movie-old",
             "path": "/vol1/1000/Media/电影/某片 (2026)/某片.1080p.strm",
             "synced_at": "2026-08-24T09:00:00+00:00"}]
    assert engine._snapshot_evidence(movie, rows) is None
    conn.close()


def test_the_snapshot_remembers_which_file_each_row_stands_for(tmp_path):
    conn, engine = engine_for(tmp_path)
    engine.snapshots.replace_emby_snapshot("server", [], [_episode_snapshot_row(
        path="/vol1/1000/Media/剧集/某剧/Season 1/某剧.S01E01.strm",
    )])
    assert conn.execute(
        "SELECT path FROM emby_episode_snapshot WHERE emby_item_id = 'ep-1'"
    ).fetchone()[0] == "/vol1/1000/Media/剧集/某剧/Season 1/某剧.S01E01.strm"
    conn.close()


def _mortal_journey(engine, identifier="mortal-journey"):
    """一部剧名在这些文件名里一个字都没出现的订阅。"""

    subscription = movie_subscription(identifier)
    subscription.update({
        "kind": "tv", "season": 1, "tmdb_id": 904, "title": "凡人修仙传",
        "original_title": "A Record of a Mortal's Journey to Immortality",
    })
    engine.subscription_repo.add(subscription)
    return identifier


def test_a_receive_lands_in_a_directory_named_after_the_series(tmp_path):
    """转存目标是「每部剧一个目录」，不是所有订阅共用一个临时根。

    115 把平铺的分享原样倒进它被告知的目录里，共用一个根就等于把所有订阅的
    下载混在一起；收进「标题 (年份) {tmdb-ID}」之后，剧名一定写在路径上。
    """

    conn, engine = engine_for(tmp_path)
    subscription = {**movie_subscription("named-dir"), "kind": "tv", "season": 1,
                    "tmdb_id": 902, "title": "测试剧集"}
    engine.subscription_repo.add(subscription)
    task, _ = engine.store.create_task(subscription, 1, 1)
    assert engine._transfer_target_dir(task) == "/incoming/测试剧集 {tmdb-902}"

    # 起不出安全目录名时退回共用根，转存本身不该因为命名失败而失败。
    assert engine._transfer_target_dir(
        {**task, "title": "", "tmdb_id": None, "subscription_id": "不存在"}
    ) == "/incoming"
    conn.close()


def test_the_directory_we_made_for_this_receive_speaks_for_its_files(tmp_path):
    """分享自带的目录会落在我们建的那层下面，把剧名挤出文件名三段窗口。

    目录是按订阅建的，里面的文件就都是这部剧的——不必再从文件名里找剧名。
    """

    conn, engine = engine_for(tmp_path)
    subscription = {**movie_subscription("nested-share"), "kind": "tv", "season": 1,
                    "tmdb_id": 902, "title": "测试剧集"}
    engine.subscription_repo.add(subscription)
    task, _ = engine.store.create_task(subscription, 1, 7)
    target = engine._transfer_target_dir(task)
    buried = {"id": "1", "name": "07.mkv",
              "path": f"{target}/PACK-1080P/Season 1/07.mkv"}

    # 埋到第三层之后，文件名、上级、上上级三段里一个剧名都读不出来。
    assert not engine._path_names_series(buried["path"], ["测试剧集"])
    # 但转存目录自己就写着剧名，这一层足以说明这些文件是谁的。
    assert engine._select_discovered_file(
        task, [buried], {"target_dir": target},
    ) is buried
    # 另一部订阅的文件哪怕混进来，也仍旧要按各自的目录归属算。
    intruder = {"id": "2", "name": "07.mkv", "path": "/incoming/别的剧 {tmdb-999}/07.mkv"}
    engine.subscription_repo.add({**movie_subscription("other-show"), "kind": "tv",
                                  "season": 1, "tmdb_id": 999, "title": "别的剧"})
    assert engine._select_discovered_file(
        task, [buried, intruder], {"target_dir": target},
    ) is buried
    conn.close()


def test_a_file_naming_another_series_never_wins_on_the_episode_number(tmp_path):
    """同一个临时目录里，剧名先说话，集号再说话。

    115 把每一次离线下载都摊进同一个 ``/MediaTemp``。2026-08 的那一批里，将夜
    更新到 14–19、仙逆更新到 151–155，集号刚好错开才各自认领成功；集号一旦撞上，
    两个文件会以同样的分数并列、双双出局，任务卡在「未找到匹配文件」。
    """

    _, engine = engine_for(tmp_path)
    mine = {"id": "1", "name": "[Doomdos] - 将夜 - 第19话 - [4K].mp4",
            "path": "/MediaTemp/将夜 第19话/[Doomdos] - 将夜 - 第19话 - [4K].mp4"}
    theirs = {"id": "2", "name": "[Shridhuu] 仙逆 Xian Ni - 19 [4k].mp4",
              "path": "/MediaTemp/仙逆 19/[Shridhuu] 仙逆 Xian Ni - 19 [4k].mp4"}

    engine.subscription_repo.add({**movie_subscription("ever-night"), "kind": "tv",
                                  "season": 1, "tmdb_id": 905, "title": "将夜"})
    engine.subscription_repo.add({**movie_subscription("xian-ni"), "kind": "tv",
                                  "season": 1, "tmdb_id": 907, "title": "仙逆"})
    task = {"media_kind": "tv", "season": 1, "episode": 19,
            "subscription_id": "ever-night"}
    assert engine._select_discovered_file(task, [mine, theirs]) is mine
    # 别人的剧集号对得上也不算数：剩它一个也不选，它写着另一部订阅的剧名。
    assert engine._select_discovered_file(task, [theirs]) is None


def test_the_series_name_may_sit_one_or_two_directories_up(tmp_path):
    """剧名写在上级或上上级目录名里也算数，文件名自己可以只剩集号。"""

    _, engine = engine_for(tmp_path)
    engine.subscription_repo.add({**movie_subscription("ever-night-dirs"), "kind": "tv",
                                  "season": 1, "tmdb_id": 906, "title": "将夜"})
    task = {"media_kind": "tv", "season": 1, "episode": 19,
            "subscription_id": "ever-night-dirs"}
    parent = {"id": "1", "path": "/MediaTemp/将夜/E19.mp4", "name": "E19.mp4"}
    grandparent = {"id": "2", "path": "/将夜/Season 1/E19.mp4", "name": "E19.mp4"}
    assert engine._select_discovered_file(task, [parent]) is parent
    assert engine._select_discovered_file(task, [grandparent]) is grandparent
    # 再往上就不算：那是临时根目录，说不了这个文件的事。
    stranger = {"id": "3", "path": "/将夜/x/Season 1/E19.mp4", "name": "E19.mp4"}
    theirs = {"id": "4", "path": "/仙逆/x/Season 1/E19.mp4", "name": "E19.mp4"}
    assert engine._select_discovered_file(task, [stranger, theirs]) is None


def test_a_directory_that_names_nobody_still_falls_back_to_the_episode(tmp_path):
    """整个目录都没提剧名时，剧名筛不出信息，仍旧只能靠集号。

    115 收下一份分享后会把文件摊平，剧名和季号一个字都不剩——见
    ``test_flat_temp_directory_file_is_read_by_its_leading_episode_number``。
    """

    _, engine = engine_for(tmp_path)
    task = {"media_kind": "tv", "season": 1, "episode": 182,
            "subscription_id": _mortal_journey(engine, "flat-temp")}
    stripped = {"id": "1", "path": "/MediaTemp/182 4K.mp4", "name": "182 4K.mp4"}
    assert engine._select_discovered_file(task, [stripped]) is stripped


def test_a_renamed_offline_file_is_found_by_the_size_its_link_declared(tmp_path):
    """115 把离线文件名里的空格吃掉后，靠链接声明的大小认回这个文件。

    ``183 4K.mp4`` 落到 115 上叫 ``1834K.mp4``，季集匹配无从下手；同目录
    里还躺着别的任务的文件，所以只有大小唯一命中时才算认出来。
    """

    _, engine = engine_for(tmp_path)
    task = {"media_kind": "tv", "season": 1, "episode": 183,
            "subscription_id": _mortal_journey(engine)}
    mine = {"id": "1", "name": "1834K.mp4", "size": 2519122504}
    neighbour = {"id": "2", "name": "ARecordofaMortalsJourney.S01E184.mp4", "size": 2479018799}
    transfer = {
        "transfer_type": "ed2k",
        "url": "ed2k://|file|183 4K.mp4|2519122504|91D140E4951068404770151D9E7EFCCD|/",
    }

    assert engine._select_discovered_file(task, [mine, neighbour], transfer) is mine
    # 没有链接可读时不猜。
    assert engine._select_discovered_file(task, [mine, neighbour]) is None
    # 大小对不上就不是这个文件。
    assert engine._select_discovered_file(task, [neighbour], transfer) is None
    # 大小撞车时也不猜。
    twin = {"id": "3", "name": "another.mp4", "size": 2519122504}
    assert engine._select_discovered_file(task, [mine, twin], transfer) is None
    # 分享是一整包，从里面读出的大小不代表这一集。
    share = {"transfer_type": "share", "url": "https://115cdn.com/s/abc?password=1"}
    assert engine._select_discovered_file(task, [mine, neighbour], share) is None


def test_a_name_that_still_says_the_episode_beats_a_matching_size(tmp_path):
    """名字还认得出季集时，就不该退到按大小猜。"""

    _, engine = engine_for(tmp_path)
    task = {"media_kind": "tv", "season": 1, "episode": 184,
            "subscription_id": _mortal_journey(engine)}
    named = {"id": "1", "name": "ARecordofaMortalsJourney.S01E184.mp4", "size": 111}
    same_size_as_link = {"id": "2", "name": "unrelated.mp4", "size": 2479018799}
    transfer = {
        "transfer_type": "ed2k",
        "url": "ed2k://|file|x.S01E184.mp4|2479018799|0A4D8CE88316E178104F791344B7B1BC|/",
    }

    assert engine._select_discovered_file(
        task, [named, same_size_as_link], transfer
    ) is named


def test_a_stranger_in_our_own_directory_does_not_block_the_episode(tmp_path):
    """收进本剧目录里的别人一集，不该把同集号的自家文件一起拖下水。

    转存目录是我们按订阅命名的，所以目录本身就替里面每个文件作证「这是遮天」
    ——平铺的分享把剧名从文件名里洗掉时，这是唯一的线索。可它是无差别作证的：
    那份遮天整包里混进一集《一念永恆》，集号刚好也是 173，两个文件同分并列，
    E173 就卡在「未找到匹配文件」，还去 115 白收了一次。
    """

    _, engine = engine_for(tmp_path)
    engine.subscription_repo.add({**movie_subscription("cover-sky"), "kind": "tv",
                                  "season": 1, "tmdb_id": 224839, "title": "遮天"})
    target = "/MediaTemp/遮天 (2023) {tmdb-224839}"
    transfer = {"target_dir": target}
    task = {"media_kind": "tv", "season": 1, "episode": 173,
            "subscription_id": "cover-sky"}
    mine = {"id": "1", "name": "遮天.2023.S01E173.mp4",
            "path": f"{target}/遮天.2023.S01E173.mp4"}
    stranger = {"id": "2", "name": "一念永恆.2020.S01E173.mp4",
                "path": f"{target}/一念永恆.2020.S01E173.mp4"}
    # 文件名自己报出剧名的那个说了算：目录只说得清「在哪」。
    assert engine._select_discovered_file(task, [mine, stranger], transfer) is mine

    # 拆并列而已，不参与筛选——名字里只剩集号的平铺分享照旧靠目录说话。
    flat = {"id": "3", "name": "173.mp4", "path": f"{target}/173.mp4"}
    assert engine._select_discovered_file(task, [flat], transfer) is flat

    # 并列的两个都报了剧名，或者都没报，就仍旧不猜。
    twin = {"id": "4", "name": "遮天.S01E173.4K.mp4",
            "path": f"{target}/遮天.S01E173.4K.mp4"}
    assert engine._select_discovered_file(task, [mine, twin], transfer) is None
    anonymous = [{"id": "5", "name": "S01E173.mp4", "path": f"{target}/S01E173.mp4"},
                 {"id": "6", "name": "S01E173.4K.mp4", "path": f"{target}/S01E173.4K.mp4"}]
    assert engine._select_discovered_file(task, anonymous, transfer) is None


def test_task_event_prune_also_runs_on_a_freshly_booted_machine(
    tmp_path, monkeypatch
):
    """同 JobCenter._pruned_at：0.0 在刚开机的机器上会被读成「刚跑过」。"""
    conn, engine = engine_for(tmp_path)
    engine.config.taskEventRetentionDays = 30
    calls = []
    engine.store = SimpleNamespace(prune_task_events=lambda days: calls.append(days))
    monkeypatch.setattr(time, "monotonic", lambda: 12.0)

    engine._prune_task_events_if_due()
    assert calls == [30]
    engine._prune_task_events_if_due()
    assert calls == [30]
    conn.close()


def test_cache_prunes_are_throttled_instead_of_running_every_scheduler_tick(
    tmp_path, monkeypatch
):
    """调度循环 30 秒一圈，这两条删的却是 30 天前的行——跟着转是白开两个写事务。"""
    conn, engine = engine_for(tmp_path)
    link_calls: list[int] = []
    resource_calls: list[int] = []
    engine.store = SimpleNamespace(prune_link_health=lambda: link_calls.append(1))
    engine.resources = SimpleNamespace(prune=lambda: resource_calls.append(1))

    now = 12.0
    monkeypatch.setattr(time, "monotonic", lambda: now)

    # 刚开机（monotonic 还很小）也要真跑一次，不能被当成「刚清理过」。
    engine._prune_caches_if_due()
    assert (link_calls, resource_calls) == ([1], [1])

    # 一个间隔之内，调度循环转多少圈都不再开事务。
    for _ in range(9):  # 30 秒一圈，9 圈还没到 300 秒
        now += 30.0
        engine._prune_caches_if_due()
    assert (link_calls, resource_calls) == ([1], [1])

    # 过了间隔才真跑第二次，而且两条一起。
    now += 30.0
    engine._prune_caches_if_due()
    assert (link_calls, resource_calls) == ([1, 1], [1, 1])
    conn.close()


def _landed(engine, subscription, season, episode, seconds_ago):
    """摆一集已经入库的任务，入库时间在 ``seconds_ago`` 秒前。

    直接改状态而不是走一遍状态机：这里要测的是攒批播报，不是流转白名单。
    """

    task, _ = engine.store.create_task(subscription, season, episode)
    with engine.conn:
        engine.conn.execute(
            "UPDATE pipeline_task SET state = ?, updated_at = ? WHERE id = ?",
            (
                TaskState.COMPLETED.value,
                iso(utcnow() - timedelta(seconds=seconds_ago)),
                task["id"],
            ),
        )
    return task


def _tv_sub(engine, slug, title, poster=None):
    tv = {
        **movie_subscription(slug), "title": title, "tmdb_id": abs(hash(slug)) % 9000,
        "kind": "tv", "season": 1, "category": "剧集", "poster_path": poster,
    }
    engine.subscription_repo.add(tv)
    return tv


def test_a_pack_landing_four_episodes_sends_one_notice_not_four(tmp_path):
    """通知曾经写在 _confirm_emby 里，一集一条。

    九门整包入库那天，一分钟内推了 16 条，每条只差两个数字。攒批的判据是
    「这一批安静下来了」——生产库里同一部相邻两集的完成间隔有 106/112 次落在
    60 秒内，再往上直接跳到 6 分半，所以 2 分钟的静默窗既不会切开一批，也不
    会把两批粘在一起。
    """

    conn, engine = engine_for(tmp_path)
    nine = _tv_sub(engine, "tv-nine", "九门", "/bkyBY4EYv1htCkgmgVNfVrJ7qqW.jpg")
    for episode in range(1, 5):
        _landed(engine, nine, 1, episode, 30)

    # 30 秒前还在往里掉集，这一批没完。
    asyncio.run(engine._flush_ingest_notices())
    engine.notify.send.assert_not_awaited()

    with conn:
        conn.execute(
            "UPDATE pipeline_task SET updated_at = ?",
            (iso(utcnow() - timedelta(seconds=180)),),
        )
    asyncio.run(engine._flush_ingest_notices())
    assert engine.notify.send.await_count == 1
    assert engine.notify.send.await_args.args[0] == (
        "🎬 九门 · 入库 4 集\nS01E01–E04\n刚刚 · Emby 已识别"
    )
    assert engine.notify.send.await_args.kwargs["photo"] == (
        "https://image.tmdb.org/t/p/w342/bkyBY4EYv1htCkgmgVNfVrJ7qqW.jpg"
    )

    # 发过的不再发。
    asyncio.run(engine._flush_ingest_notices())
    assert engine.notify.send.await_count == 1


def test_two_works_landing_together_get_a_notice_each(tmp_path):
    """攒批是按作品攒的，不是按时间窗攒的。

    没有海报的那部照发——海报是锦上添花，不是发通知的前提。
    """

    conn, engine = engine_for(tmp_path)
    for slug, title, poster in (
        ("tv-a", "将夜", "/xS1jaBgymz4Smc3IUNDwh9uYxhX.jpg"),
        # v42 已经把这种指回自家代理的路径清过一遍；真混进来也不能当海报发，
        # 因为去取图的是 Telegram 的服务器，那条路径它根本访问不到。
        ("tv-b", "凡人修仙传", "/api/v1/library/poster/abc"),
    ):
        subscription = _tv_sub(engine, slug, title, poster)
        for episode in (186, 188) if slug == "tv-b" else (1, 2):
            _landed(engine, subscription, 1, episode, 300)

    asyncio.run(engine._flush_ingest_notices())
    sent = {
        call.args[0].splitlines()[0]: call.kwargs["photo"]
        for call in engine.notify.send.await_args_list
    }
    assert sent == {
        "🎬 将夜 · 入库 2 集": "https://image.tmdb.org/t/p/w342/xS1jaBgymz4Smc3IUNDwh9uYxhX.jpg",
        "🎬 凡人修仙传 · 入库 2 集": None,
    }
    assert conn.execute(
        "SELECT COUNT(*) FROM pipeline_task WHERE notified_at IS NULL"
    ).fetchone()[0] == 0


def test_switching_the_bot_off_still_burns_through_the_backlog(tmp_path):
    """关着开关也要打「已播报」。

    不打的话，哪天把开关拨回来，攒了几个月的历史会当成新消息一次全推出来。
    v57 回填要挡的是同一件事，只是那次挡的是升级。
    """

    conn, engine = engine_for(tmp_path)
    engine.config.enableTgNotify = False
    subscription = _tv_sub(engine, "tv-quiet", "仙逆")
    for episode in (1, 2, 3):
        _landed(engine, subscription, 1, episode, 300)

    asyncio.run(engine._flush_ingest_notices())
    engine.notify.send.assert_not_awaited()
    assert conn.execute(
        "SELECT COUNT(*) FROM pipeline_task WHERE notified_at IS NULL"
    ).fetchone()[0] == 0

    engine.config.enableTgNotify = True
    asyncio.run(engine._flush_ingest_notices())
    engine.notify.send.assert_not_awaited()


def test_a_batch_that_never_goes_quiet_is_sent_anyway(tmp_path):
    """兜底：一直以略短于静默窗的节奏滴入，也不能永远攒下去。"""

    _, engine = engine_for(tmp_path)
    subscription = _tv_sub(engine, "tv-drip", "遮天")
    _landed(engine, subscription, 1, 175, 900)
    _landed(engine, subscription, 1, 177, 30)

    asyncio.run(engine._flush_ingest_notices())
    assert engine.notify.send.await_args.args[0] == (
        "🎬 遮天 · 入库 2 集\nS01E175、S01E177\n刚刚 · Emby 已识别"
    )


def test_reconcile_keeps_the_poster_it_already_fetched(tmp_path):
    """12 部订阅里只有 5 部有海报，可 reconcile 每次都取到了又扔掉。

    追更订阅不经过 TMDB 搜索，海报那一列就一直空着；入库通知要拿它配图。
    详情本来就在手上，补进那条已有的 UPDATE 即可，不多打一次 TMDB。
    """

    conn, engine = engine_for(tmp_path)
    tracked = {
        **movie_subscription("no-poster"),
        "title": "凡人修仙传", "tmdb_id": 96795, "kind": "tv", "season": 1,
        "category": "剧集", "poster_path": None,
    }
    engine.subscription_repo.add(tracked)
    engine.tmdb = SimpleNamespace(
        tv_show_details=AsyncMock(return_value=SimpleNamespace(
            expected_episodes={1: 1}, first_air_date="2020-07-25",
            poster_path="/kK2mFVCoNCFaBaTsxvJLakhNZ.jpg",
        )),
        season_episodes=AsyncMock(return_value=[
            {"season": 1, "episode": 1, "title": "第一集",
             "air_date": "2020-07-25", "aired": True},
        ]),
    )

    asyncio.run(engine.reconcile_subscription(tracked))
    assert conn.execute(
        "SELECT poster_path FROM subscription WHERE id = ?", (tracked["id"],)
    ).fetchone()[0] == "/kK2mFVCoNCFaBaTsxvJLakhNZ.jpg"

    # 已经有的不覆盖，而 v42 清掉的那种自家代理路径也别被重新写回去。
    engine.tmdb.tv_show_details = AsyncMock(return_value=SimpleNamespace(
        expected_episodes={1: 1}, first_air_date="2020-07-25",
        poster_path="/api/v1/library/poster/abc",
    ))
    asyncio.run(engine.reconcile_subscription(tracked))
    assert conn.execute(
        "SELECT poster_path FROM subscription WHERE id = ?", (tracked["id"],)
    ).fetchone()[0] == "/kK2mFVCoNCFaBaTsxvJLakhNZ.jpg"
    conn.close()


def _wrong_season_pack(count=16, season=3):
    return [
        {
            "id": f"f{number}",
            "name": f"一念永恒.S{season:02d}E{number:02d}.1080p.mkv",
            "path": f"/incoming/一念永恒.S{season:02d}E{number:02d}.1080p.mkv",
            "size": 10,
        }
        for number in range(1, count + 1)
    ]


def _eternal_moment(engine, identifier="eternal-moment"):
    subscription = movie_subscription(identifier)
    subscription.update({
        "kind": "tv", "season": 1, "tmdb_id": 907, "title": "一念永恒",
        "original_title": "A Will Eternal",
    })
    engine.subscription_repo.add(subscription)
    return subscription


def _transferring_task(engine, subscription, season=1, episode=1):
    """一条已经选好资源、正在转存的任务——失败只能从这里发生。"""

    task, _ = engine.store.create_task(subscription, season, episode)
    engine.store.replace_candidates(task["id"], [{
        "title": "一念永恒 (2020) 更新至16集",
        "url": "https://115cdn.com/s/eternal?password=1234",
        "high_confidence": True, "season_matched": True, "episode_matched": True,
    }])
    engine.store.transition(task["id"], TaskState.SEARCHING, "search", "测试")
    engine.store.select_candidate(
        task["id"], engine.store.candidates(task["id"])[0]["id"],
    )
    engine.store.transition(task["id"], TaskState.TRANSFERRING, "transfer", "测试")
    return engine.store.get_task(task["id"])


def test_a_pack_from_another_season_says_which_season_it_holds(tmp_path):
    """整包是第 3 季，任务要第 1 季第 1 集——失败原因得说出这件事。

    发布组按自己的编号切包，TMDB 那边一念永恒只有一季 200 集。标题不写季号，
    解析兜底记成第 1 季，第 1 季的订阅照单全收，转存回来 16 个文件一集也对不
    上。原来只有一句「未找到与本任务季集明确匹配的视频文件」，看不出这一层。
    """

    _, engine = engine_for(tmp_path)
    task = _transferring_task(engine, _eternal_moment(engine))
    transfer = {"discovered_files": _wrong_season_pack(), "url": ""}

    engine._fail_unmatched_transfer(task, transfer, "转存")

    failed = engine.store.get_task(task["id"])
    assert failed["failure_code"] == "file_not_matched"
    assert "第 3 季" in failed["failure_detail"]
    assert "S03E01–E16" in failed["failure_detail"]
    assert "本任务要第 1 季第 1 集" in failed["failure_detail"]
    assert "未找到" not in failed["failure_detail"]


def test_a_truncated_directory_walk_says_so_instead_of_just_not_finding(tmp_path):
    """「没找到」和「没读完」是两回事，失败原因里得分得出来。

    临时目录的展开有层数上限，撞上限就停。原来停下来和「这个包里就这些文件」
    在返回值上一模一样，人看到的只有一句「未找到匹配文件」，只会当成这份包
    不对，白换一个源。
    """

    _, engine = engine_for(tmp_path)
    task = _transferring_task(engine, _eternal_moment(engine, "deep-pack"))

    engine._fail_unmatched_transfer(
        task,
        {"discovered_files": [], "url": "",
         "submit_result": {"snapshotTruncated": True}},
        "转存",
    )

    detail = engine.store.get_task(task["id"])["failure_detail"]
    assert f"超过 {engine.SNAPSHOT_MAX_DIRECTORIES} 层" in detail
    assert "可能有文件没读到" in detail


def test_a_complete_directory_walk_adds_no_caveat(tmp_path):
    """走完了就别加那句话——每加一次都是在教人怀疑一个正确的结论。"""

    _, engine = engine_for(tmp_path)
    task = _transferring_task(engine, _eternal_moment(engine, "shallow-pack"))

    engine._fail_unmatched_transfer(
        task,
        {"discovered_files": [], "url": "",
         "submit_result": {"snapshotTruncated": False}},
        "转存",
    )

    assert "没读到" not in engine.store.get_task(task["id"])["failure_detail"]


def test_snapshot_reports_whether_the_directory_walk_ran_out_of_budget(tmp_path):
    """一层一次 115 读，上限不动——但走没走完必须带出来。"""

    _, engine = engine_for(tmp_path)

    class DeepDrive:
        """每个目录里都还有一个子目录，永远走不到头。"""

        async def list(self, path, **_options):
            return [SimpleNamespace(
                id=f"d:{path}", name="更深一层", path=f"{path}/更深一层",
                size=0, is_directory=True, pickcode=None,
            )]

    truncated = asyncio.run(engine._snapshot_temp(DeepDrive(), "/incoming"))
    assert truncated.truncated is True
    assert truncated.files == []

    class ShallowDrive:
        async def list(self, path, **_options):
            return [SimpleNamespace(
                id="f1", name="第 1 集.mp4", path=f"{path}/第 1 集.mp4",
                size=10, is_directory=False, pickcode="pc1",
            )]

    complete = asyncio.run(engine._snapshot_temp(ShallowDrive(), "/incoming"))
    assert complete.truncated is False
    assert [item["name"] for item in complete.files] == ["第 1 集.mp4"]


def test_a_pack_that_never_says_a_season_keeps_the_old_wording(tmp_path):
    """平铺、只写集号的包说不清是第几季，就别替它编一个。"""

    _, engine = engine_for(tmp_path)
    task = _transferring_task(engine, _eternal_moment(engine, "flat-pack"))
    flat = [
        {"id": "f1", "name": "第 174 集.mp4", "path": "/incoming/第 174 集.mp4", "size": 10},
        {"id": "f2", "name": "第 175 集.mp4", "path": "/incoming/第 175 集.mp4", "size": 10},
    ]

    engine._fail_unmatched_transfer(task, {"discovered_files": flat, "url": ""}, "转存")

    failed = engine.store.get_task(task["id"])
    assert "未找到与本任务季集明确匹配的视频文件" in failed["failure_detail"]


def test_a_pack_holding_this_very_season_is_not_reported_as_a_mismatch(tmp_path):
    """季号对得上却选不出文件，是另一码事——别扣到季号头上。"""

    _, engine = engine_for(tmp_path)
    task = _transferring_task(engine, _eternal_moment(engine, "same-season"))
    same = _wrong_season_pack(count=2, season=1)

    engine._fail_unmatched_transfer(task, {"discovered_files": same, "url": ""}, "转存")

    failed = engine.store.get_task(task["id"])
    assert "未找到与本任务季集明确匹配的视频文件" in failed["failure_detail"]


def test_the_season_a_pack_turned_out_to_hold_is_written_back(tmp_path):
    """认出错季之后要写回资源库，否则下一轮还会选中同一份包。"""

    _, engine = engine_for(tmp_path)
    task = _transferring_task(engine, _eternal_moment(engine, "written-back"))
    recorded = Mock(return_value=True)
    engine.resources.record_observed_season = recorded
    transfer = {
        "discovered_files": _wrong_season_pack(),
        "share_hash": "hash-eternal",
        "url": "https://115cdn.com/s/eternal?password=1234",
    }

    engine._fail_unmatched_transfer(task, transfer, "转存")

    share_hash, observed, detail = recorded.call_args.args
    assert share_hash == "hash-eternal"
    assert observed == {3: list(range(1, 17))}
    assert "第 3 季" in detail


def test_a_pack_speaks_with_one_voice_or_it_says_nothing(tmp_path):
    """判据本身：众口一词才算数，含糊的一律不判。

    引擎在转存收尾时用它，v59 迁移在存量的失败任务上也用它——所以它得是一个
    不碰数据库的纯函数。
    """

    assert observed_season_from_files(_wrong_season_pack(), 1) == (3, list(range(1, 17)))
    # 两种季号各说各的，说不清就不说。
    assert observed_season_from_files(
        _wrong_season_pack(count=2, season=3) + _wrong_season_pack(count=2, season=4), 1
    ) is None
    # 就是本任务这一季，没什么可更正的。
    assert observed_season_from_files(_wrong_season_pack(count=2, season=1), 1) is None
    # 平铺的分享把季号洗光了，``identify`` 说不清是第几季，这里也不猜。
    assert observed_season_from_files(
        [{"name": "179 4K.mp4"}, {"name": "180 4K.mp4"}], 1
    ) is None
    # 目录名里的 (2020) 和 {tmdb-107371} 不是季集号，只读文件名这一段。
    assert observed_season_from_files(
        [{
            "name": "一念永恒.S03E01.mkv",
            "path": "/MediaTemp/一念永恒 (2020) {tmdb-107371}/一念永恒.S03E01.mkv",
        }], 1,
    ) == (3, [1])
    # 非视频文件不参与表决。
    assert observed_season_from_files(
        _wrong_season_pack(count=1, season=3) + [{"name": "一念永恒.S05E01.txt"}], 1
    ) == (3, [1])


def test_the_directory_we_built_does_not_vouch_for_a_movie(tmp_path):
    """电影分支不能拿我们自己造的那层目录当片名证据。

    转存把分享收进 ``/MediaTemp/八仙！ (2026) {tmdb-1633056}/``，这层目录是
    ``_transfer_target_dir`` 按订阅拼出来的。原来整条路径被喂给
    ``CandidateMatcher``，片名于是永远匹配——里面装的是《遮天》和《一念永恆》
    的剧集，照样一路绿灯当电影入库。
    """

    _, engine = engine_for(tmp_path)
    engine.subscription_repo.add({
        **movie_subscription("eight-immortals"), "tmdb_id": 1633056,
        "title": "八仙！", "original_title": "The Eight Immortals",
    })
    target = "/MediaTemp/八仙！ (2026) {tmdb-1633056}"
    task = {"media_kind": "movie", "season": None, "episode": None,
            "subscription_id": "eight-immortals"}
    transfer = {"target_dir": target}
    strangers = [
        {"id": "1", "name": "遮天.2023.S01E179.mp4", "size": 900,
         "path": f"{target}/遮天.2023.S01E179.mp4"},
        {"id": "2", "name": "一念永恆.2020.S01E174.mp4", "size": 800,
         "path": f"{target}/一念永恆.2020.S01E174.mp4"},
    ]
    assert engine._select_discovered_file(task, strangers, transfer) is None

    # 片名写在文件名上的那个仍然照收。
    mine = {"id": "3", "name": "八仙！.2026.2160p.mp4", "size": 10,
            "path": f"{target}/八仙！.2026.2160p.mp4"}
    assert engine._select_discovered_file(task, [*strangers, mine], transfer) is mine

    # 分享自带的目录名是别人写的，作数。
    inner = {"id": "4", "name": "movie.mp4", "size": 10,
             "path": f"{target}/八仙！ 2026 4K/movie.mp4"}
    assert engine._select_discovered_file(task, [inner], transfer) is inner

    # 只有一个视频的老兜底不受影响：分享把文件名洗成 1080P.mp4 是常态。
    lone = {"id": "5", "name": "1080P.mp4", "size": 10, "path": f"{target}/1080P.mp4"}
    assert engine._select_discovered_file(task, [lone], transfer) is lone


def _unmatched_pack(engine, subscription, files, target="/MediaTemp/一念永恒"):
    """把一条任务摆到「转存回来一个文件也对不上」的失败上。"""

    task = _transferring_task(engine, subscription)
    transfer = engine.store.find_or_create_transfer(
        task["id"], "https://115cdn.com/s/eternal", "drive-1", target,
    )
    engine.store.update_transfer(transfer["id"], discovered_files=files)
    engine._fail_unmatched_transfer(
        engine.store.get_task(task["id"]),
        engine.store.get_transfer(transfer["id"]),
        "转存",
    )
    return engine.store.get_task(task["id"]), transfer


def test_an_unmatched_pack_offers_two_ways_out(tmp_path):
    """对不上时给两条出路：重试换个源，或者由人指认包里的文件。

    重收同一份包收到的还是同样几个文件，所以重试要回到换源；而人往往看一眼
    文件名就知道哪个是这一集，指认比换源快得多。
    """

    _, engine = engine_for(tmp_path)
    files = [
        {"id": "f1", "name": "一念永恒.S03E01.mkv", "size": 300,
         "path": "/MediaTemp/一念永恒/一念永恒.S03E01.mkv"},
        {"id": "f2", "name": "一念永恒.S03E02.mkv", "size": 900,
         "path": "/MediaTemp/一念永恒/一念永恒.S03E02.mkv"},
        {"id": "f3", "name": "说明.txt", "size": 10,
         "path": "/MediaTemp/一念永恒/说明.txt"},
    ]
    failed, _ = _unmatched_pack(engine, _eternal_moment(engine, "two-ways"), files)

    assert failed["failure_code"] == "file_not_matched"
    assert "指认" in failed["failure_detail"]
    # 重试是第一条出路，落点是换源，不是把同一份包再收一遍。
    assert engine.store.retry(failed["id"])["state"] == TaskState.PENDING_SEARCH.value


def test_only_the_videos_of_this_very_receive_can_be_pointed_at(tmp_path):
    """给人挑的清单只有这一单转存回来的视频，大的排前面。"""

    _, engine = engine_for(tmp_path)
    files = [
        {"id": "f1", "name": "一念永恒.S03E01.mkv", "size": 300,
         "path": "/MediaTemp/一念永恒/一念永恒.S03E01.mkv"},
        {"id": "f2", "name": "一念永恒.S03E02.mkv", "size": 900,
         "path": "/MediaTemp/一念永恒/一念永恒.S03E02.mkv"},
        {"id": "f3", "name": "说明.txt", "size": 10,
         "path": "/MediaTemp/一念永恒/说明.txt"},
    ]
    failed, _ = _unmatched_pack(engine, _eternal_moment(engine, "pick-list"), files)

    listed = engine.unmatched_transfer_files(failed["id"])
    assert [item["fileId"] for item in listed] == ["f2", "f1"]
    assert [item["name"] for item in listed] == [
        "一念永恒.S03E02.mkv", "一念永恒.S03E01.mkv",
    ]


def test_pointing_at_a_file_sends_the_episode_on_to_organizing(tmp_path):
    """人指认之后从整理接着走，命名仍按任务的季集，不看原文件名。"""

    _, engine = engine_for(tmp_path)
    files = [
        {"id": "f1", "name": "一念永恒.S03E01.mkv", "size": 300, "pickcode": "pc-1",
         "path": "/MediaTemp/一念永恒/一念永恒.S03E01.mkv"},
        {"id": "f2", "name": "一念永恒.S03E02.mkv", "size": 900, "pickcode": "pc-2",
         "path": "/MediaTemp/一念永恒/一念永恒.S03E02.mkv"},
    ]
    failed, _ = _unmatched_pack(engine, _eternal_moment(engine, "confirmed"), files)

    task = engine.confirm_transfer_file(failed["id"], "f1")

    assert task["state"] == TaskState.PENDING_ORGANIZE.value
    assert task["cloud_file_id"] == "f1"
    assert task["cloud_path"] == "/MediaTemp/一念永恒/一念永恒.S03E01.mkv"
    assert task["pickcode"] == "pc-1"
    # 失败痕迹要一起收干净，否则界面上还挂着「等待重试」。
    assert task["failure_code"] is None
    assert task["failure_detail"] is None
    assert int(task["attempt_count"] or 0) == 0


def test_a_file_from_somewhere_else_cannot_be_pointed_at(tmp_path):
    """指认是这次转存回来的文件里挑一个，不是随便填个 ID 就放行。"""

    _, engine = engine_for(tmp_path)
    files = [
        {"id": "f1", "name": "一念永恒.S03E01.mkv", "size": 300,
         "path": "/MediaTemp/一念永恒/一念永恒.S03E01.mkv"},
        {"id": "f2", "name": "一念永恒.S03E02.mkv", "size": 900,
         "path": "/MediaTemp/一念永恒/一念永恒.S03E02.mkv"},
        {"id": "f3", "name": "说明.txt", "size": 10,
         "path": "/MediaTemp/一念永恒/说明.txt"},
    ]
    subscription = _eternal_moment(engine, "outsider")
    failed, _ = _unmatched_pack(engine, subscription, files)

    with pytest.raises(ValueError):
        engine.confirm_transfer_file(failed["id"], "别处的文件")
    # 非视频也不行——指认的是「哪一个是这一集」，不是「随便收哪个文件」。
    with pytest.raises(ValueError):
        engine.confirm_transfer_file(failed["id"], "f3")

    # 没被拦下的任务本来就不需要指认。
    healthy = _transferring_task(engine, subscription, episode=2)
    with pytest.raises(ValueError):
        engine.confirm_transfer_file(healthy["id"], "f1")


def _applied_alias(engine, tmdb_id=907, publisher_season=3, offset=106, span=59):
    """一条已经生效的对照：发布组第 3 季 = TMDB 第 1 季第 107 集起。"""

    return engine.season_aliases.record(tmdb_id, publisher_season, {
        "candidate": AliasCandidate.plain(1, offset, span, "剧集组第 3 段「质子篇」"),
        "state": "active", "reason": "日期逐条对上", "matches": [], "alternatives": [],
    })


def test_a_file_named_the_publisher_way_is_claimed_by_the_tmdb_task(tmp_path):
    """任务要 TMDB 的 S01E107，包里写的是 ``一念永恒.S03E01.mkv``。

    对照应用之后，任务的坐标反着翻一次就认得出它——这一步不做的话，转存回来
    的文件永远对不上，任务卡在「未找到匹配文件」。
    """

    _, engine = engine_for(tmp_path)
    subscription = _eternal_moment(engine, "alias-claim")
    task = _transferring_task(engine, subscription, season=1, episode=107)
    item = {
        "id": "f1", "name": "一念永恒.S03E01.1080p.mkv",
        "path": "/incoming/一念永恒.S03E01.1080p.mkv", "size": 10,
    }

    # 没有对照时它不是这一集：S03E01 和 S01E107 是两个坐标。
    assert engine._select_discovered_file(task, [item]) is None

    _applied_alias(engine)
    assert engine._select_discovered_file(task, [item]) is item


def test_a_pack_the_alias_explains_is_not_reported_as_the_wrong_season(tmp_path):
    """包里是第 3 季、任务要第 1 季，对照说得通就不是错季。

    不挡这一道的话，一份好资源会被「更正」成第 3 季写回资源库——那是把对的
    改坏。
    """

    _, engine = engine_for(tmp_path)
    subscription = _eternal_moment(engine, "alias-observed")
    task = _transferring_task(engine, subscription, season=1, episode=107)
    files = _wrong_season_pack(count=16, season=3)

    # 判据本身照旧认出「包里是第 3 季」。
    assert engine._observed_season_pack(task, files) == (3, list(range(1, 17)))
    # 但对照解释得了这件事，就不往资源库里写更正。
    _applied_alias(engine)
    assert engine._observed_wrong_season(task, files) is None


def test_a_pack_that_simply_lacks_this_episode_is_not_the_wrong_season(tmp_path):
    """包里是第 3 季第 1–16 集，任务要第 140 集——季号说得通，只是没装到。

    这一道问的是「资源方第 3 季这个**季号**对本剧算不算说得通」，不是「包里有
    没有我要的那一集」。所以它反着翻，不像转存前那道闸那样正向。要是改成逐集
    正向翻，这个包会被判成错季，「第 3 季」写回一条本来正确的资源——就是上面
    那条测试要防的事，只是换了个入口。这一条把那个入口也堵上。
    """

    _, engine = engine_for(tmp_path)
    subscription = _eternal_moment(engine, "alias-partial")
    task = _transferring_task(engine, subscription, season=1, episode=140)
    files = _wrong_season_pack(count=16, season=3)

    _applied_alias(engine)
    # 第 140 集是发布组的 S03E34，这个包里没有——可这不代表它是错季。
    assert engine._observed_wrong_season(task, files) is None


def test_the_other_show_in_the_title_does_not_make_this_season_a_guess(tmp_path):
    """``一念永恒S03E59+遮天119``：遮天没写季号，一念永恒那段写着 S03。

    资源那一列 ``season_guessed`` 按段取或，说的是「这条标题里有没有哪一段的
    季号是造出来的」。闸问的是另一件事——「我要转的这一段可不可信」。生产上
    2026-09-08 拿整条的答案回答，对着一个白纸黑字的 S03 举了闸，任务停在了
    转存前。
    """

    conn, engine, subscription = _guessed_season_setup(tmp_path)
    task, _ = engine.store.create_task(subscription, 1, 165)

    def guessed_here(title):
        candidate = dict(_guessed_candidate(conn), title=title)
        return engine._season_is_guessed_here(
            engine.store.get_task(task["id"]), candidate,
        )

    # 本剧那一段写了季号——不举闸，别人那半句不算数。
    assert not guessed_here("名称: 一念永恒S03E59+遮天119")
    # 本剧那一段没写季号——照旧举闸。
    assert guessed_here("一念永恒 更新至59集")
    # 认不出哪一段是本剧，就退回整条的答案：多读一页文件名比默认可信便宜。
    assert guessed_here("遮天119+完美世界E284")
    assert guessed_here("")


def test_a_candidate_whose_season_was_written_down_is_never_read_again(tmp_path):
    """整条标题都没有可疑季号时，闸连问都不问——不该多打一次 115。"""

    conn, engine, subscription = _guessed_season_setup(tmp_path)
    task, _ = engine.store.create_task(subscription, 1, 165)
    candidate = dict(_guessed_candidate(conn), season_guessed=0,
                     title="名称: 一念永恒S03E59")
    assert not engine._season_is_guessed_here(
        engine.store.get_task(task["id"]), candidate,
    )


def test_a_task_the_gate_stopped_can_still_be_retried(tmp_path):
    """闸停下的任务，人点重试必须真的能重试。

    生产上 2026-09-08：恢复态写的是「待选源」，可 ``TRANSITIONS[FAILED]`` 里
    没有它——``fail`` 写进去的时候不响，等到人点重试才抛 ``ValueError``，任务
    就此卡死在失败那一格，界面上按什么都没用。
    """

    conn, engine, subscription = _guessed_season_setup(tmp_path)
    task, _ = engine.store.create_task(subscription, 1, 7)

    assert not _reads_right(engine, conn, task, ["一念永恒 第7集.mkv"])
    stopped = engine.store.get_task(task["id"])
    assert stopped["state"] == TaskState.FAILED.value
    assert stopped["failure_code"] == "season_unknown"

    resumed = engine.store.retry(task["id"])
    assert resumed["state"] == TaskState.PENDING_SEARCH.value


def test_a_resume_state_failed_cannot_reach_is_refused_on_the_spot(tmp_path):
    """恢复态从「失败」到不了的地方，写的时候就该被拦住。

    不拦的话，``ValueError`` 会推迟到人点重试的那一刻，落在一个已经恢复不了的
    任务上——写错的人早就走了，收到报错的是用户。
    """

    conn, engine, subscription = _guessed_season_setup(tmp_path)
    task, _ = engine.store.create_task(subscription, 1, 7)
    with pytest.raises(ValueError, match="failed 恢复不到 awaiting_selection"):
        engine.store.fail(
            task["id"], "transfer", "season_unknown", "读不出季号",
            True, TaskState.AWAITING_SELECTION,
        )
    # 拦住之后任务原地没动，没有被写成一个恢复不了的失败。
    assert engine.store.get_task(task["id"])["state"] != TaskState.FAILED.value


def test_a_dead_share_hands_the_task_back_to_search_not_to_a_person(tmp_path):
    """所选分享被判失效、手上还有别的候选——回检索重挑，不是停在待选源。

    「待转存 → 待选源」这条边 ``TRANSITIONS`` 根本不认，原来那句 ``transition``
    一走到就抛 ``ValueError``：一条明明还有别的源可用的任务，会卡死在 worker
    里，谁也救不回来。而排名早就排出了第二名，也没有请人再挑一次的道理——
    「115 拒收这个分享」那条路上早就是这么处理的。
    """

    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("dead-link-alternatives")
    engine.subscription_repo.add(subscription)
    for index in (1, 2):
        engine.resources.ingest(
            "pansou", f"测试电影 Test Movie 2026 1080p 第{index}版",
            f"https://115.com/s/dead-link-{index}",
            source_key=f"pipeline:dead-link-{index}", source_name="PanSou",
        )
    task, _ = engine.store.create_task(subscription, 0, 0)
    asyncio.run(engine._search(task))
    assert len(engine.store.candidates(task["id"], internal=True)) == 2
    doomed = engine.store.selected_candidate(task["id"])
    engine.store.cache_link_health([{
        "url": doomed["transfer_url"], "state": "bad",
        "summary": "分享已失效",
        "expires_at": iso(utcnow() + timedelta(hours=1)),
    }])

    asyncio.run(engine._submit_transfer(engine.store.get_task(task["id"])))

    parked = engine.store.get_task(task["id"])
    assert parked["state"] == TaskState.PENDING_SEARCH.value
    assert parked["selected_candidate_id"] is None
    assert engine.store.last_event_detail(task["id"]) == (
        "所选分享链接已失效，另有候选，重新检索换一条"
    )
    # 判死的那条不会再被端上来，所以下一轮检索选的是另一条——不需要任何人点击。
    asyncio.run(engine._search(parked))
    picked = engine.store.selected_candidate(task["id"])
    assert picked is not None and picked["url"] != doomed["url"]
    assert engine.store.get_task(task["id"])["state"] == TaskState.PENDING_TRANSFER.value
    conn.close()


def test_a_link_verdict_stops_hiding_the_share_once_it_expires(tmp_path):
    """判死是有期限的：判定一过期，这条分享就回到排名里。

    ``select_candidate`` 拒收已判失效的分享，所以排名先把它滤掉；但滤的依据是
    一次会过期的检测结论，不是「永久失效」那份名单——后者要 PanSou 和 115 都
    说话才算。混为一谈，就会因为一次模糊的检测把唯一的源永久埋掉。
    """

    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("dead-link-expiry")
    engine.subscription_repo.add(subscription)
    engine.resources.ingest(
        "pansou", "测试电影 Test Movie 2026 1080p",
        "https://115.com/s/expiring-verdict",
        source_key="pipeline:expiring-verdict", source_name="PanSou",
    )
    task, _ = engine.store.create_task(subscription, 0, 0)

    engine.store.cache_link_health([{
        "url": "https://115.com/s/expiring-verdict", "state": "bad",
        "summary": "分享已失效",
        "expires_at": iso(utcnow() + timedelta(hours=1)),
    }])
    assert engine._local_catalog_candidates(task, subscription) == []

    engine.store.cache_link_health([{
        "url": "https://115.com/s/expiring-verdict", "state": "bad",
        "summary": "分享已失效",
        "expires_at": iso(utcnow() - timedelta(seconds=1)),
    }])
    assert len(engine._local_catalog_candidates(task, subscription)) == 1
    conn.close()


def test_a_wait_caused_by_a_dead_link_does_not_claim_the_catalog_is_empty(tmp_path):
    """候选一条不剩，得说清是哪种「不剩」。

    「资源库暂无」和「有，只是链接刚被判失效」是两种处境：前者要人去补资源，
    后者什么都不用做——判定会过期，到时自己再试。混成一句话，人会去找一份
    其实早就躺在库里的资源。
    """

    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("dead-link-wording")
    engine.subscription_repo.add(subscription)
    engine.resources.ingest(
        "pansou", "测试电影 Test Movie 2026 1080p",
        "https://115.com/s/wording-verdict",
        source_key="pipeline:wording-verdict", source_name="PanSou",
    )
    task, _ = engine.store.create_task(subscription, 0, 0)
    engine.store.cache_link_health([{
        "url": "https://115.com/s/wording-verdict", "state": "bad",
        "summary": "分享已失效",
        "expires_at": iso(utcnow() + timedelta(hours=1)),
    }])

    asyncio.run(engine._search(task))

    parked = engine.store.get_task(task["id"])
    # 不是「等待资源」：那一格醒来要等新资源绑上来，而这里等的是判定自己过期。
    assert parked["state"] == TaskState.PENDING_SEARCH.value
    detail = engine.store.last_event_detail(task["id"])
    assert detail != engine._NO_LOCAL_RESOURCE
    assert "1 条能对上的资源" in detail and "链接刚被判定失效" in detail
    # 闹钟定在判定过期那一刻，不用等任何人、任何新资源。
    assert parse_iso(parked["next_run_at"]) == parse_iso(
        engine.store.active_link_health("https://115.com/s/wording-verdict")["expires_at"]
    )

    # 判定一过期，这条资源回到排名里，话也跟着变回「选中了」。
    engine.store.cache_link_health([{
        "url": "https://115.com/s/wording-verdict", "state": "bad",
        "summary": "分享已失效",
        "expires_at": iso(utcnow() - timedelta(seconds=1)),
    }])
    asyncio.run(engine._search(engine.store.get_task(task["id"])))
    assert engine.store.get_task(task["id"])["state"] == TaskState.PENDING_TRANSFER.value
    conn.close()


def test_an_empty_catalog_still_says_the_catalog_is_empty(tmp_path):
    """库里是真没有的时候，别顺嘴说成「链接失效」。"""

    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("empty-catalog-wording")
    engine.subscription_repo.add(subscription)
    task, _ = engine.store.create_task(subscription, 0, 0)

    asyncio.run(engine._search(task))

    assert engine.store.get_task(task["id"])["state"] == TaskState.WAITING_RESOURCE.value
    assert engine.store.last_event_detail(task["id"]) == engine._NO_LOCAL_RESOURCE
    conn.close()


def test_candidates_dying_one_after_another_still_come_to_rest(tmp_path):
    """候选一条条被判死，任务也要停得下来。

    换源是靠「回检索重挑」实现的，而检索每绕一圈都会把刚判死的那条滤掉——所以
    每一圈至少少一条候选，绕不成死循环。这一条守的就是那个「至少」：候选耗尽
    时任务落在待搜索上、闹钟定在判定过期那一刻，而不是接着转。
    """

    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("candidates-dying")
    engine.subscription_repo.add(subscription)
    for index in (1, 2):
        engine.resources.ingest(
            "pansou", f"测试电影 Test Movie 2026 1080p 第{index}版",
            f"https://115.com/s/dying-{index}",
            source_key=f"pipeline:dying-{index}", source_name="PanSou",
        )
    task, _ = engine.store.create_task(subscription, 0, 0)
    asyncio.run(engine._search(task))

    tried = []
    settled = False
    for _ in range(12):
        current = engine.store.get_task(task["id"])
        if current["state"] == TaskState.PENDING_TRANSFER.value:
            picked = engine.store.selected_candidate(task["id"])
            tried.append(picked["url"])
            # 每一条刚被选中就判死，逼它一路换下去。
            engine.store.cache_link_health([{
                "url": picked["transfer_url"], "state": "bad",
                "summary": "分享已失效",
                "expires_at": iso(utcnow() + timedelta(hours=1)),
            }])
            asyncio.run(engine._submit_transfer(current))
            continue
        assert current["state"] == TaskState.PENDING_SEARCH.value
        run_at = parse_iso(current["next_run_at"])
        if run_at is not None and run_at > utcnow():
            settled = True
            break
        asyncio.run(engine._search(current))

    assert settled, "两条候选都判死之后没有停下来"
    # 每条只试一次：滤掉的那条不会被重新选回来。
    assert sorted(tried) == [
        "https://115.com/s/dying-1", "https://115.com/s/dying-2",
    ]
    conn.close()


def batch_subscription(identifier="batch-sub"):
    return {
        "id": identifier,
        "title": "凡人修仙传",
        "original_title": "",
        "tmdb_id": 106449,
        "season": 1,
        "kind": "tv",
        "enabled": True,
        "start_episode": 1,
        "category": "动漫",
        "aliases": "",
        "first_air_date": "2020-07-25",
    }


def organize_drive(landed=None, incoming=None, moves_that_land=None):
    """一个会记账的 115 替身：谁被改了名，move 一次收到了哪几个文件。

    ``moves_that_land`` 让批量 move「只搬走一部分」——115 的批量语义没法在不发
    写请求的前提下证实，没搬到位这条路必须能测。
    """

    library = list(landed or [])
    temp = list(incoming or [])
    calls = {"renames": [], "batches": [], "singles": [], "deletes": []}

    def arrive(fid):
        library.append(CloudFile(fid, f"{fid}.bin", f"/Media/{fid}.bin", 1, False))

    async def rename_file(fid, name):
        calls["renames"].append((fid, name))

    async def move_file_ids(fids, cid):
        fids = list(fids)
        calls["batches"].append((fids, cid))
        for fid in fids if moves_that_land is None else moves_that_land(fids):
            arrive(fid)

    async def move_file_id(fid, cid):
        calls["singles"].append((fid, cid))
        arrive(fid)

    async def delete_file_id(fid, cid=None):
        calls["deletes"].append(fid)
        library[:] = [item for item in library if item.id != fid]

    drive = SimpleNamespace(
        ensure_dir_id=AsyncMock(return_value="target-cid"),
        get_dir_id=AsyncMock(return_value="target-cid"),
        list=AsyncMock(side_effect=lambda path, strict=False: (
            list(temp) if str(path).startswith("/incoming") else list(library)
        )),
        delete_file_id=delete_file_id,
        rename_file=rename_file,
        move_file_id=move_file_id,
        move_file_ids=move_file_ids,
        invalidate_directory_cache=lambda _cid: None,
    )
    return drive, calls


def organize_batch(tmp_path, monkeypatch, episodes=3, **drive_options):
    conn, engine = engine_for(tmp_path)
    subscription = batch_subscription()
    engine.subscription_repo.add(subscription)
    names = {
        f"file-{episode}": f"凡人修仙传.S01E{episode:02d}.2160p.mkv"
        for episode in range(1, episodes + 1)
    }
    drive, calls = organize_drive(
        incoming=[
            # 转存件的体积，去重比较要用；任务行上不带这个字段，只能回盘里读。
            CloudFile(fid, name, f"/incoming/{name}", 5_000, False)
            for fid, name in names.items()
        ],
        **drive_options,
    )
    monkeypatch.setattr(
        engine, "_drive", lambda _id: ({"id": "drive", "name": "115"}, drive)
    )
    tasks = []
    for episode in range(1, episodes + 1):
        task, _ = engine.store.create_task(subscription, 1, episode)
        tasks.append(engine.store.set_fields(
            task["id"],
            state=TaskState.PENDING_ORGANIZE.value,
            cloud_drive_id="drive",
            cloud_file_id=f"file-{episode}",
            cloud_path=f"/incoming/{names[f'file-{episode}']}",
        ))
    return engine, tasks, drive, calls


def test_a_whole_season_shares_one_move_and_still_gets_renamed_one_by_one(
    tmp_path, monkeypatch
):
    """一集一次 move 是整理阶段最贵的一笔：写请求之间要隔 3 秒。

    157 集的整季包光是搬运就 8 分钟。改名合并不了（``files/edit`` 一次只收一个
    文件），搬运可以——同一个目标目录的一批文件一次 ``files/move`` 就够。
    """

    engine, tasks, _drive, calls = organize_batch(tmp_path, monkeypatch, episodes=3)

    asyncio.run(engine._organize(tasks[0]))

    assert len(calls["batches"]) == 1
    assert calls["batches"][0] == (["file-1", "file-2", "file-3"], "target-cid")
    assert calls["singles"] == []
    assert len(calls["renames"]) == 3
    for task in tasks:
        settled = engine.store.get_task(task["id"])
        assert settled["state"] == TaskState.PENDING_STRM.value
        assert settled["cloud_path"].startswith(
            "/Media/动漫/凡人修仙传 (2020) {tmdb-106449}/Season 1/"
        )


def test_files_the_batch_move_left_behind_are_moved_one_at_a_time(tmp_path, monkeypatch):
    """115 的批量语义我没法在不发一次写请求的前提下证实。

    所以批量 move 之后要列一次目标目录核对，没到位的逐个补——猜错了会自愈，
    而不是悄悄把文件丢在临时目录里。
    """

    engine, tasks, _drive, calls = organize_batch(
        tmp_path, monkeypatch, episodes=3,
        moves_that_land=lambda fids: fids[:1],
    )

    asyncio.run(engine._organize(tasks[0]))

    assert len(calls["batches"]) == 1
    assert calls["singles"] == [("file-2", "target-cid"), ("file-3", "target-cid")]
    for task in tasks:
        assert engine.store.get_task(task["id"])["state"] == TaskState.PENDING_STRM.value


def test_a_dedupe_loser_inside_a_batch_costs_only_its_own_task(tmp_path, monkeypatch):
    """去重判负的那条不参与搬运——它的文件已经进回收站了。

    整批一起搬的时候这条最容易被搞错：把一个已经删掉的 id 塞进 move，
    整次请求都可能被 115 打回。
    """

    incumbent = CloudFile(
        "library-2", "凡人修仙传.2020.S01E02.第2集.2160p.mkv",
        "/Media/动漫/凡人修仙传 (2020) {tmdb-106449}/Season 1/"
        "凡人修仙传.2020.S01E02.第2集.2160p.mkv",
        9_000, False, pickcode="pc-old",
    )
    engine, tasks, _drive, calls = organize_batch(
        tmp_path, monkeypatch, episodes=3, landed=[incumbent],
    )
    # 体积比不过媒体库里那一份：留原文件，删本次转存件。
    engine.config.organizeDedupeRule = "size"

    asyncio.run(engine._organize(tasks[0]))

    assert calls["batches"] == [(["file-1", "file-3"], "target-cid")]
    assert calls["deletes"] == ["file-2"]
    loser = engine.store.get_task(tasks[1]["id"])
    assert loser["state"] == TaskState.PENDING_STRM.value
    # 后面几步得指着留下来的那个文件，不是刚被删掉的那个。
    assert loser["cloud_file_id"] == "library-2"
    for task in (tasks[0], tasks[2]):
        assert engine.store.get_task(task["id"])["state"] == TaskState.PENDING_STRM.value


def test_a_rename_that_never_got_moved_is_not_renamed_again(tmp_path, monkeypatch):
    """攒批把「改完名」和「搬过去」之间的空档拉开了。

    任务的 ``cloud_path`` 得跟着文件走，否则中途崩一次，重跑时手里的旧名字
    对不上盘里的文件——改名会白发一次，去重比较也会拿错名字去打分。
    """

    engine, tasks, drive, calls = organize_batch(tmp_path, monkeypatch, episodes=2)
    original = [task["cloud_path"] for task in tasks]

    async def move_died(_fids, _cid):
        raise RuntimeError("115 断在这里了")

    drive.move_file_ids = move_died
    with pytest.raises(RuntimeError):
        asyncio.run(engine._organize(tasks[0]))

    renamed = [engine.store.get_task(task["id"])["cloud_path"] for task in tasks]
    assert all(path.startswith("/incoming/") for path in renamed)
    assert renamed != original
    assert len(calls["renames"]) == 2

    # 进程崩了：启动恢复把 organizing 拨回 pending_organize，然后重跑。
    for task in tasks:
        current = engine.store.get_task(task["id"])
        if current["state"] == TaskState.ORGANIZING.value:
            engine.store.transition(
                task["id"], TaskState.PENDING_ORGANIZE, "organize", "恢复",
            )
    drive.move_file_ids = organize_drive()[0].move_file_ids
    calls["renames"].clear()
    asyncio.run(engine._organize(engine.store.get_task(tasks[0]["id"])))

    assert calls["renames"] == []


def test_a_lone_task_organizes_exactly_the_way_it_did_before(tmp_path, monkeypatch):
    """只有一条任务时不该走批量那条路——回归保护。"""

    engine, tasks, _drive, calls = organize_batch(tmp_path, monkeypatch, episodes=1)

    asyncio.run(engine._organize(tasks[0]))

    assert calls["batches"] == []
    assert calls["singles"] == [("file-1", "target-cid")]
    assert engine.store.get_task(tasks[0]["id"])["state"] == TaskState.PENDING_STRM.value


def test_siblings_pulled_into_a_batch_that_dies_go_back_to_the_queue(
    tmp_path, monkeypatch
):
    """认领了就得还回去。

    兄弟任务是被这一轮租走的，不是 worker 自己那条——出错时 worker 循环
    管不到它们，卡在 organizing 就得等下次重启才动得了。
    """

    engine, tasks, drive, _calls = organize_batch(tmp_path, monkeypatch, episodes=3)

    async def rename_died(_fid, _name):
        raise RuntimeError("改名断了")

    drive.rename_file = rename_died
    with pytest.raises(RuntimeError):
        asyncio.run(engine._organize(tasks[0]))

    for task in tasks[1:]:
        settled = engine.store.get_task(task["id"])
        assert settled["state"] == TaskState.PENDING_ORGANIZE.value
        assert settled["lease_until"] is None


def test_resource_classification_is_timed_as_one_synchronous_block(tmp_path, monkeypatch):
    """资源分类是一整段同步代码，得让采样看得见它。

    生产上每个 telegram_sync 作业收尾时都无条件跑一遍这个函数，一轮三次；
    同期 loop.lag 涨 1.5-1.8 秒，而整条 Telegram 取数路径一轮只烧 0.2 秒
    CPU——凑不出那个数，剩下的账在这里。它是 ``def`` 不是 ``async def``，
    函数体里不可能有 await，所以墙上时间就等于它按住事件循环的时间。
    """
    conn, engine = engine_for(tmp_path)
    for index, title in enumerate(("将夜", "遮天"), start=1):
        engine.subscription_repo.add({
            "id": f"classify-timing-{index}", "title": title, "original_title": title,
            "tmdb_id": 282130 + index, "season": 1, "kind": "tv", "enabled": True,
            "start_episode": 1, "category": "剧集", "aliases": "",
        })

    monkeypatch.setattr(TIMINGS, "enabled", True)
    before = TIMINGS.counters()
    engine.classify_collected_resources()
    counted = {
        name: after_count - before.get(name, (0, 0.0))[0]
        for name, (after_count, _total) in TIMINGS.counters().items()
    }

    # 整段一次，同族名单一次。
    assert counted["pipeline.classify"] == 1
    assert counted["classify.siblings"] == 1
    # 里面两段按订阅数走：不带 query 时一个都不筛，全部订阅每轮都要过一遍。
    # 这正是它贵的原因，采样得能看出「贵在按订阅数摊开」。
    assert counted["classify.match"] == 2
    assert counted["classify.seasons"] == 2
    conn.close()


def test_worker_loop_fails_fast_when_115_has_already_said_no(tmp_path):
    """115 明确拒绝过的请求，不该再排一轮 5/15/60 分钟的自动重试。

    那三轮只是把同一句话推迟一小时再听一遍，中间这条任务一直占着位子，而
    时间线上是三条「将在 N 分钟后自动重试」——看起来系统在努力，其实一次
    都没换过做法。``retryable`` 仍然留着：换源或者改完配置之后，手动重试这
    条路要是通的。
    """

    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("worker-permanent")
    engine.subscription_repo.add(subscription)
    task, _ = engine.store.create_task(subscription, 0, 0)

    async def fake_process(acquired):
        engine.store.transition(acquired["id"], TaskState.SEARCHING, "search", "测试")
        engine.closed = True
        raise Pan115PermanentError(
            "115 拒绝了这次请求（HTTP 404）",
            status_code=404,
            endpoint="proapi.115.com/files/delete",
        )

    engine.process = fake_process
    asyncio.run(engine._worker_loop())

    updated = engine.store.get_task(task["id"])
    assert updated["state"] == TaskState.FAILED.value
    assert updated["failure_code"] == "provider_rejected"
    assert updated["retryable"] == 1, "手动重试的入口要留着"
    assert updated["attempt_count"] == 0, "没有排过自动重试"
    # 端点留下来了，整条 URL 没有——query 里带着 pickcode。
    assert "proapi.115.com/files/delete" in updated["failure_detail"]
    assert "http" not in updated["failure_detail"]
    conn.close()


def test_worker_loop_retries_when_115s_own_server_is_the_problem(tmp_path):
    """5xx 是另一回事：115 那边现在不行，等一会儿再来是有意义的。"""

    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("worker-transient")
    engine.subscription_repo.add(subscription)
    task, _ = engine.store.create_task(subscription, 0, 0)

    async def fake_process(acquired):
        engine.store.transition(acquired["id"], TaskState.SEARCHING, "search", "测试")
        engine.closed = True
        raise Pan115TransientError(
            "115 服务端暂时不可用（HTTP 502）",
            status_code=502,
            endpoint="webapi.115.com/files",
        )

    engine.process = fake_process
    asyncio.run(engine._worker_loop())

    updated = engine.store.get_task(task["id"])
    assert updated["state"] == TaskState.PENDING_SEARCH.value
    assert updated["attempt_count"] == 1
    assert updated["next_run_at"]
    assert "provider_unavailable" in engine.store.last_event_detail(task["id"])
    conn.close()


def test_a_rejected_submission_lands_the_transfer_record_too(tmp_path, monkeypatch):
    """115 在提交这一步拒了，转存记录不能留在 submitting 上。

    留着的话，之后每一轮确认都在等一个永远不会来的回执，要一直耗到确认超时
    才收场——而 115 早就把话说完了。
    """

    conn, engine = engine_for(tmp_path)
    subscription = movie_subscription("transfer-permanent")
    engine.subscription_repo.add(subscription)
    engine.resources.ingest(
        "pansou", subscription["title"],
        "https://115cdn.com/s/rejected-submit?password=1234",
        source_key="pipeline:rejected", access_code="1234",
    )
    stored = dict(engine.subscription_repo.fetch_all(True)[0])
    engine.resources.classify_for_subscription(stored)
    task, _ = engine.store.create_task(stored, 0, 0)
    asyncio.run(engine._search(engine.store.get_task(task["id"])))
    candidate = engine.store.selected_candidate(task["id"])
    assert candidate

    monkeypatch.setattr(engine, "_pansou_check", AsyncMock(return_value={
        candidate["url_hash"]: {
            "state": "ok", "expires_at": iso(utcnow() + timedelta(hours=1)),
        }
    }))

    async def rejected(*_args, **_kwargs):
        raise Pan115PermanentError(
            "115 拒绝了这次请求（HTTP 403）",
            status_code=403,
            endpoint="webapi.115.com/share/receive",
        )

    client = SimpleNamespace(
        share_root_names=AsyncMock(return_value=[]),
        ensure_dir_id=AsyncMock(return_value="incoming"),
        list=AsyncMock(return_value=[]),
        offload=rejected,
    )
    monkeypatch.setattr(
        engine, "_default_drive", lambda: ({"id": "drive", "name": "115"}, client),
    )
    monkeypatch.setattr(
        engine, "_drive", lambda _id: ({"id": "drive", "name": "115"}, client),
    )
    asyncio.run(engine._submit_transfer(engine.store.get_task(task["id"])))

    updated = engine.store.get_task(task["id"])
    assert updated["state"] == TaskState.FAILED.value
    assert updated["failure_code"] == "provider_rejected"
    transfer = engine.store.get_transfer(updated["transfer_job_id"])
    assert transfer["state"] == "failed"
    assert transfer["failure_code"] == "provider_rejected"
    assert transfer["provider_terminal_at"]
    conn.close()
