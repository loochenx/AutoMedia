import hashlib
import json
import sqlite3
from datetime import datetime

from app.db import CloudDriveRepo, Database, SubscriptionRepo
from app.domain import (
    TaskState,
    download_link_hash,
    download_link_size,
    origin_works_json,
    parse_resource_structure,
    resource_share_hash,
    resource_url_hash,
)
from app.migrations.v18_structured_resource_catalog import apply as apply_v18
from app.migrations.v20_resource_origin_dedupe import collapse_duplicate_origins
from app.migrations.v29_115_share_aliases import apply as apply_v29_aliases
from app.migrations.v39_unified_resource_types import apply as apply_v39_types, _type_for_url
from app.migrations.v44_ed2k_link_repair import VERSION as V44_VERSION, apply as apply_v44
from app.migrations.v48_fansub_episode_backfill import apply as apply_v48
from app.migrations.v70_bracket_episode_backfill import VERSION as VERSION_V70
from app.migrations.v70_bracket_episode_backfill import apply as apply_v70
from app.migrations.v58_resource_origin_works import (
    VERSION as V58_VERSION,
    apply as apply_v58,
)
from app.migrations.v59_observed_season_backfill import (
    VERSION as V59_VERSION,
    apply as apply_v59,
)
from app.migrations.v61_season_alias_evidence_label import (
    VERSION as V61_VERSION,
    apply as apply_v61,
)
from app.migrations.v62_drop_pending_aliases_from_loose_evidence import (
    VERSION as V62_VERSION,
    apply as apply_v62,
)
from app.migrations.v64_origin_observed_coverage import (
    VERSION as V64_VERSION,
    apply as apply_v64,
)
from app.migrations.v65_binding_titles_from_parsed_names import (
    VERSION as V65_VERSION,
    apply as apply_v65,
)
from app.migrations.v68_origin_season_guessed import (
    VERSION as V68_VERSION,
    apply as apply_v68,
)
from app.pipeline_store import PipelineStore, iso
from app.resource_catalog import ResourceCatalog, evidence_label
from app.services.season_alias import (
    AliasCandidate,
    AliasSegment,
    SeasonAliasStore,
    SiblingStore,
)
from app.services.pansou import ResourceHit


def database(tmp_path):
    connection = sqlite3.connect(tmp_path / "catalog.sqlite", check_same_thread=False)
    connection.row_factory = sqlite3.Row
    Database.run_migrations(connection)
    return connection


def test_same_share_with_different_access_codes_has_one_resource(tmp_path):
    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    first = "https://115.com/s/abc123?password=1111"
    second = "https://115.com/s/abc123?password=2222"
    resource_a, origin_a = catalog.ingest(
        "pansou", "测试剧 S01E01 1080p", first,
        source_key="pansou:a", source_name="频道 A", access_code="1111",
    )
    resource_b, origin_b = catalog.ingest(
        "telegram", "测试剧 S01E01 4K", second,
        source_key="telegram:1:2", source_name="频道 B", access_code="2222",
        trust_score=80,
    )
    assert resource_a == resource_b
    assert origin_a != origin_b
    assert resource_share_hash(first) == resource_share_hash(second)
    assert connection.execute("SELECT COUNT(*) FROM resource_item").fetchone()[0] == 1
    assert connection.execute("SELECT COUNT(*) FROM resource_origin").fetchone()[0] == 2
    detail = catalog.resource_detail(resource_a)
    assert detail["accessCode"] == "2222"
    assert "password=2222" in detail["shareURLWithAccess"]
    codes = {origin["sourceName"]: origin["accessCode"] for origin in detail["origins"]}
    assert codes == {"频道 A": "1111", "频道 B": "2222"}
    assert all(
        f"password={origin['accessCode']}" in origin["shareURL"]
        for origin in detail["origins"]
    )


def test_ingest_recovers_access_code_from_share_url_and_never_clears_it(tmp_path):
    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    _, origin_id = catalog.ingest(
        "telegram", "按钮资源 S01E01",
        "https://115cdn.com/s/button-code?password=2468",
        source_key="telegram:button-code",
    )
    assert connection.execute(
        "SELECT access_code FROM resource_origin WHERE id = ?", (origin_id,)
    ).fetchone()[0] == "2468"
    catalog.ingest(
        "telegram", "按钮资源 S01E01", "https://115.com/s/button-code",
        source_key="telegram:button-code", access_code=None,
    )
    assert connection.execute(
        "SELECT access_code FROM resource_origin WHERE id = ?", (origin_id,)
    ).fetchone()[0] == "2468"


def test_resources_sort_and_stats_use_source_publication_time(tmp_path):
    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    older_id, _ = catalog.ingest(
        "telegram", "较早资源", "https://115.com/s/older-resource",
        source_key="telegram:older", published_at="2026-08-01T12:00:00+00:00",
    )
    newer_id, _ = catalog.ingest(
        "telegram", "较新资源", "https://115.com/s/newer-resource",
        source_key="telegram:newer", published_at="2026-08-09T12:00:00+00:00",
    )
    with connection:
        connection.execute(
            "UPDATE resource_item SET last_seen_at = '2026-08-10T12:00:00+00:00' WHERE id = ?",
            (older_id,),
        )
        connection.execute(
            "UPDATE resource_item SET last_seen_at = '2026-08-02T12:00:00+00:00' WHERE id = ?",
            (newer_id,),
        )

    page = catalog.list_resources(sort="latest_published")
    assert [item["id"] for item in page["items"]] == [newer_id, older_id]
    assert page["items"][0]["latestPublishedAt"] == "2026-08-09T12:00:00+00:00"
    stats = catalog.stats()
    assert stats["resourceCount"] == 2
    assert stats["latestResourceAt"] == "2026-08-09T12:00:00+00:00"
    assert stats["latestResourceProvider"] == "telegram"


def test_multi_season_resource_has_compact_structured_display_name(tmp_path):
    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    resource_id, _ = catalog.ingest(
        "telegram",
        "📺 花开锦绣 (2026) S01E01-E10 S02E01-E12 🌟 评分：9.0",
        "https://115.com/s/multi-season",
        source_key="telegram:multi-season",
        published_at="2026-08-10T12:00:00+00:00",
    )

    item = catalog.list_resources(sort="latest_published")["items"][0]
    assert item["id"] == resource_id
    assert item["displayTitle"] == "花开锦绣（2026）"
    assert item["displayName"] == "花开锦绣（2026）· S01E01-E10、S02E01-E12"
    assert item["coverageLabel"] == "S01E01-E10、S02E01-E12"
    assert [group["season"] for group in item["coverageGroups"]] == [1, 2]
    detail = catalog.resource_detail(resource_id)
    assert detail["origins"][0]["coverageLabel"] == "S01E01-E10、S02E01-E12"


def test_resource_structure_supports_full_multi_season_and_non_contiguous_episodes():
    full = parse_resource_structure("花开锦绣（2026） S01-S05 全集")
    assert full.title == "花开锦绣"
    assert [group.season for group in full.coverage_groups] == [1, 2, 3, 4, 5]
    assert all(group.coverage_kind == "season_pack" for group in full.coverage_groups)

    sparse = parse_resource_structure("花开锦绣（2026） S01E01 E03 E05")
    assert sparse.coverage_groups[0].episodes == (1, 3, 5)


def test_resource_structure_supports_cumulative_chinese_episode_marker():
    parsed = parse_resource_structure(
        "名称:凡人修仙传 年番4 幕兰之战（2026）【更182集】【4K.高码率】"
    )
    assert parsed.kind == "tv"
    assert parsed.title == "凡人修仙传 年番4 幕兰之战"
    assert parsed.year == 2026
    assert parsed.season is None
    assert parsed.episodes[0] == 1
    assert parsed.episodes[-1] == 182
    assert len(parsed.episodes) == 182
    assert parsed.coverage_kind == "episodes"

    # URL path/query fragments such as ``e799`` are not episode markers.
    with_links = parse_resource_structure(
        "名称：凡人修仙传（2026）【更182集】"
        " 百度：https://pan.baidu.com/s/10w1ORIhwTcipOH6eIgxc-A?pwd=Yu66"
    )
    assert with_links.episodes[-1] == 182
    assert len(with_links.episodes) == 182

    updated = parse_resource_structure("凡人修仙传（2026）更新至第182集")
    assert updated.episodes[-1] == 182


def test_a_season_number_the_title_never_wrote_is_marked_as_a_guess():
    """「更新至59集」的第 1 季是解析凭空造的，得留下记号。

    2026-08 生产上那 8.5 GB：一份写着「一念永恒 更新至59集」的包，解析出来和
    一份真正的 S01E01-59 完全同形，可包里装的是第 3 季，转回来一集也对不上。
    标题本身分不出这两者——唯一的区别是季号有没有被**写出来**，所以只能在解析
    的时候记下来，转存前那道闸才有人可认。
    """

    guessed = parse_resource_structure("一念永恒 更新至59集")
    assert guessed.season is None and guessed.season_guessed

    # 标题真写了季号的，一个都不能算猜。
    for raw, season in [
        ("一念永恒 第三季 更59集", 3),
        ("斩神之凡尘神域 S01E01-E15", 1),
        ("完美世界 第二季 全26集", 2),
        ("遮天 第3季全59集", 3),
        ("将夜 S01-S03", 1),
    ]:
        parsed = parse_resource_structure(raw)
        assert parsed.season == season, raw
        assert not parsed.season_guessed, raw

    # ``\b`` 在 CJK 紧邻拉丁字母处不成立，``沧元图S02E63`` 三条显式写法一条都读
    # 不出来——季号是 ``_RESOURCE_EPISODE_RE`` 自带的显式组补上的，那是真写出来
    # 的。只看「有没有走兜底赋值」会把它误判成猜的。
    stuck = parse_resource_structure("沧元图S02E63")
    assert stuck.season == 2 and not stuck.season_guessed

    # 一条标题装两部剧时按段取或：后半段的季号照样是猜的，闸门要看得见。
    mixed = parse_resource_structure("灵笼S02E09+沧元图更65集")
    assert mixed.season == 2 and mixed.season_guessed
    assert not parse_resource_structure("沧元图S02E63+灵笼S02E09").season_guessed

    # 压根没读出季集的不算「猜错了季号」，那是两回事。
    assert not parse_resource_structure("纯文字没有集号").season_guessed
    assert parse_resource_structure("凡人修仙传 E01-E20").season_guessed


def test_a_bracketed_number_is_the_episode_the_fansub_meant():
    """字幕组把集号单独装进一格方括号，那一格就是集号。

    2026-09-11 生产上的那条：``[GM-Team][国漫][一念永恒 第4季][…][2026][08][…]``
    只读出「第 4 季」，集号是空的，于是被当成「第 4 季都在这」，E175 的任务照着
    它转存，回来只有一个 08。
    """

    parsed = parse_resource_structure(
        "[GM-Team][国漫][一念永恒 第4季][Yi Nian Yong Heng 4th Season]"
        "[2026][08][AVC][GB][1080P]"
    )
    assert parsed.season == 4
    assert parsed.episodes == (8,)
    assert parsed.coverage_kind == "episodes"

    # 同一格里写一段的也要读出来。``[01-59 Fin]`` 是真的整季包，读不出这 59 集
    # 就会被翻译层按「宁可少认」丢掉，把对的一起丢了。
    ranged = parse_resource_structure(
        "[GM-Team][国漫][一念永恒 第3季][Yi Nian Yong Heng 3th Season]"
        "[2024][01-59 Fin][AVC][GB][1080P]"
    )
    assert ranged.season == 3
    assert ranged.episodes == tuple(range(1, 60))
    assert parse_resource_structure(
        "[GM-Team][国漫][一念永恒 第3季][2024][50-52][AVC][GB][1080P]"
    ).episodes == (50, 51, 52)

    # 年份是四位、画质和编码带字母，都不该被当成集号。
    assert parse_resource_structure("[字幕组][某番][2026][1080P][AVC][GB]").episodes == ()
    # 画质那几个三位数走和动漫兜底同一份 false friends。
    assert parse_resource_structure("[字幕组][某番][720][AVC]").episodes == ()
    # 已经读出集号的标题不走这条兜底，方括号里的数字不能再插一脚。
    assert parse_resource_structure("[字幕组][某番 S01E05][1080P][12]").episodes == (5,)

    # 数字后面只允许跟完结标记：``[54 END]``、``[12完]`` 是集号。
    assert parse_resource_structure(
        "[GM-Team][国漫][一念永恒 第2季][2022][54 END][AVC][GB][1080P]"
    ).episodes == (54,)
    assert parse_resource_structure("[字幕组][某番 第1季][2026][12完][1080P]").episodes == (12,)
    # 尾巴放宽成「随便几个非数字」就会把这三格读成集号，白名单挡的就是这些。
    assert parse_resource_structure(
        "[字幕组][某番 第1季][2026][4K][10bit][60fps][HEVC]"
    ).episodes == ()
    assert parse_resource_structure("[字幕组][某番 第1季][2026][1-2季][1080P]").episodes == ()


def test_each_work_in_one_title_answers_for_its_own_season():
    """顶层那一列按段取或，可每一段还得说得清自己。

    生产上 2026-09-08：``一念永恒S03E59+遮天119`` 整条算季号存疑——存疑的是
    遮天那半句，一念永恒那半句白纸黑字写着 S03。转存前那道闸拿整条的答案去问
    「我要转的这一段可不可信」，于是对着一个写得清清楚楚的季号举了闸。
    """

    parsed = parse_resource_structure("名称: 一念永恒S03E59+遮天119")
    assert parsed.season_guessed
    by_title = {work.title: work.season_guessed for work in parsed.works}
    assert by_title == {"一念永恒": False, "遮天": True}

    # 单作品的那一段就是整条自己，两个口径必须对得上。
    single = parse_resource_structure("一念永恒（第9集）")
    assert single.season_guessed
    assert [work.season_guessed for work in single.works] == [True]
    assert not parse_resource_structure("沧元图S02E63").works[0].season_guessed


def test_a_long_running_show_keeps_its_episode_list_past_two_hundred(tmp_path):
    """「更新至第259集」写的是上界，不是「随便哪一集都有」。

    枚举上限从前是 200：一超过，这条覆盖就被整条丢掉，只剩下「第 1 季」那一条，
    于是包被当成整季通配。2026-08-28 线上：完美世界 E275–E284 十集都挑中了一个
    写着「更新至第259集」的包，十次转存换回十句同样的拒绝——包里本来就没有那
    几集。上限只该拦住明显不是集数的数字，而两三百集的国漫、国剧一点都不少见。
    """
    group = parse_resource_structure("完美世界 第一季 更新至第259集 4K").coverage_groups[0]
    assert group.coverage_kind == "episodes"
    assert len(group.episodes) == 259
    assert group.episodes[-1] == 259
    assert 275 not in group.episodes, "包里没有的集数，不能拿它去补"
    # 离谱的数字仍然按老样子处理：宁可退回整季，也不枚举一千五百集。
    assert parse_resource_structure("某剧 第1季 更新至第1500集").coverage_groups[0].coverage_kind == "season"


def test_fansub_naming_yields_an_episode_even_without_a_season(tmp_path):
    """字幕组从不写季号，而没有季号的资源在 classify 那一步会被整条跳过。

    「更 182 集」早就兜底到第一季了，「第 19 话」却把集号一起丢掉；``EP155``
    和 ``仙逆 Xian Ni - 153`` 更是连剧名都没认出来。结果是 nyaa 抓回来的更新
    躺在资源库里，绑定为 0、覆盖表为空，选源看不见它——任务只能一直停在
    「等待资源」，看上去像是没有片源。
    """

    for raw, episode in [
        ("[Doomdos] - 将夜 - 第19话 - [4K BILIBILI COM WEB-DL]", 19),
        ("[Shridhuu][1080p] Renegade Immortal - 仙逆 (Xian Ni) - EP155", 155),
        ("[Shridhuu]Renegade Immortal - 仙逆 Xian NI - 153", 153),
        ("[BonoboSubs][4k]Renegade Immortal - 仙逆 Xian Ni - 151", 151),
    ]:
        parsed = parse_resource_structure(raw)
        assert parsed.season is None, raw
        assert parsed.episodes == (episode,), raw

    # 破折号后面的三位数不一定是集号，画质标记也长这样。
    assert parse_resource_structure("某片 1080p - 720").episodes == ()
    # 常规写法照旧，兜底只在一个集号都没认出来时才接手。
    assert parse_resource_structure("📺 电视剧：吞噬星空 (2020) - S01E228").episodes == (228,)
    assert parse_resource_structure("某剧 第 2 季 全 12 集").season == 2


def test_an_episode_range_is_not_read_as_its_last_episode(tmp_path):
    """``4K 1-49`` 是集数范围，不是第 49 集。

    破折号后面接数字的写法，字幕组用来写集号，网盘帖用来写范围。分不清就会
    把一个整季包标成单集——那比留空更糟：选源会拿它去补一集，而真正缺的
    四十八集在覆盖表里依旧不存在，还没人看得出标错了。破折号前面紧挨着数字
    时一律不认，让范围规则去管。
    """

    for raw in ["沧元图 (2023) 4K 1-49", "沧元图 (2023) 第二季1-2（含第一季）"]:
        assert parse_resource_structure(raw).episodes == (), raw
    # 前面不是数字的，仍然是集号。
    assert parse_resource_structure("[Shridhuu]Renegade Immortal - 仙逆 Xian NI - 153").episodes == (153,)


def test_a_season_spelled_out_in_chinese_is_still_a_season(tmp_path):
    """「第二季」和「第 2 季」是同一句话，网盘帖里前者更常见。

    只认阿拉伯数字时，「百年孤独 第二季 更07集」的季号整个落空，被「更 N 集」
    的兜底当成第一季——第二季的更新就这样记进了第一季的覆盖里，而第一季看上去
    还是齐的。
    """

    parsed = parse_resource_structure("名称：百年孤独 第二季(2026)【更07集】【NF.1080p】")
    assert parsed.season == 2
    assert parsed.episodes == tuple(range(1, 8))
    assert parse_resource_structure("某剧 第十季 全12集").season == 10
    assert parse_resource_structure("某剧 第十二季 更3集").season == 12
    # 季号只到两位数，再往上的写法宁可不认，也不猜。
    assert parse_resource_structure("某剧 第千季 更3集").season is None


def test_a_fansub_release_reaches_task_selection(tmp_path):
    """解析只是第一步；没有季号的资源连绑定都建不起来。"""

    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    catalog.ingest(
        "nyaa", "[Doomdos] - 将夜 - 第19话 - [4K BILIBILI COM WEB-DL]",
        "magnet:?xt=urn:btih:" + "b" * 40,
        source_key="plugin:nyaa", source_name="plugin:nyaa",
    )
    subscription = {
        "id": "sub-fansub", "tmdb_id": 9941, "kind": "tv",
        "title": "将夜", "season": 1, "aliases": "", "enabled": True,
    }
    assert catalog.classify_for_subscription(subscription) == 0
    assert catalog.structured_search(9941, "tv", 1, 19) == []
    rid = connection.execute("SELECT id FROM resource_item").fetchone()[0]
    catalog.bind_resource_to_media(rid, tmdb_id=9941, media_kind="tv", title="将夜", season=1, episodes=[19])
    assert [row["coverage_kind"] for row in catalog.structured_search(9941, "tv", 1, 19)]
    assert catalog.structured_search(9941, "tv", 1, 18) == []


def test_a_bare_season_number_does_not_stand_in_for_every_episode(tmp_path):
    """只写了 S01 的包不是「这一季都在」，不能拿去认第 191 集。

    2026-09-12 生产上的代价：一份 2025 真人剧的 ``S01`` 包（实际 30 集）被绑到
    2020 动画版，覆盖表里只留下 ``(1, 0, season)`` 这个整季哨兵，于是动画版第
    191 集的任务选中了它，52 GB 转存回来一集也对不上。
    """

    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    catalog.ingest(
        "clxiong", "凡人修仙传-The.Immortal.Ascension.S01.1080p.NF.WEB-DL-CHIOS[52G]",
        "magnet:?xt=urn:btih:" + "c" * 40,
        source_key="plugin:clxiong", source_name="plugin:clxiong",
    )
    subscription = {
        "id": "sub-bare-season", "tmdb_id": 9942, "kind": "tv",
        "title": "凡人修仙传", "season": 1, "aliases": "", "enabled": True,
    }
    assert catalog.classify_for_subscription(subscription) == 1
    # 季号读出来了，集号没有——哪一集都不该认领。
    assert catalog.structured_search(9942, "tv", 1, 191) == []
    assert catalog.structured_search(9942, "tv", 1, 1) == []

    # 标题真写了「全 30 集」的，照旧认领它说得出的那几集，也只认那几集。
    catalog.ingest(
        "clxiong", "凡人修仙传 S01 全30集",
        "magnet:?xt=urn:btih:" + "d" * 40,
        source_key="plugin:clxiong", source_name="plugin:clxiong",
    )
    assert catalog.classify_for_subscription(subscription) >= 1
    assert catalog.structured_search(9942, "tv", 1, 5)
    assert catalog.structured_search(9942, "tv", 1, 191) == []


def test_v48_reparses_the_titles_the_old_parser_gave_up_on(tmp_path):
    """已经入库的那批资源存的是旧结果，新解析器不会自己回头看它们。"""

    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    fansub, _ = catalog.ingest(
        "nyaa", "[Doomdos] - 将夜 - 第19话 - [4K]",
        "magnet:?xt=urn:btih:" + "c" * 40, source_key="plugin:nyaa",
    )
    intact, _ = catalog.ingest(
        "telegram", "📺 电视剧：吞噬星空 (2020) - S01E228",
        "https://115.com/s/v48-intact", source_key="tg:gimy115",
    )
    # 回到升级前的样子：v48 没跑过，这条资源的季号和集号都是空的。
    with connection:
        connection.execute(
            "DELETE FROM schema_migration WHERE version = 'v48_fansub_episode_backfill'"
        )
        connection.execute(
            """UPDATE resource_origin SET structured_season = NULL,
               structured_episodes_json = '[]' WHERE resource_id = ?""",
            (fansub,),
        )
        connection.execute(
            "DELETE FROM resource_origin_coverage WHERE origin_id IN"
            " (SELECT id FROM resource_origin WHERE resource_id = ?)",
            (fansub,),
        )
        apply_v48(connection)

    # Historical v48 requires a canonical season. The current resumable repair
    # retains unseasoned numbers without manufacturing season-one coverage.
    import threading
    from app.services.resource_reparse import reparse_page
    with connection:
        connection.execute("UPDATE resource_origin SET parser_version=0 WHERE resource_id=?", (fansub,))
    assert reparse_page(connection, threading.Event()) == 1

    row = connection.execute(
        """SELECT structured_season, structured_episodes_json FROM resource_origin
           WHERE resource_id = ?""", (fansub,),
    ).fetchone()
    assert row["structured_season"] is None
    assert json.loads(row["structured_episodes_json"]) == [19]
    assert connection.execute(
        """SELECT season, episode FROM resource_origin_coverage WHERE origin_id IN
           (SELECT id FROM resource_origin WHERE resource_id = ?)""", (fansub,),
    ).fetchall() == []
    # 旧解析器读得懂的条目一个字都不许改。
    assert json.loads(connection.execute(
        "SELECT structured_episodes_json FROM resource_origin WHERE resource_id = ?",
        (intact,),
    ).fetchone()["structured_episodes_json"]) == [228]


def test_v70_takes_back_the_coverage_nobody_claimed(tmp_path):
    """摊平出来的整季覆盖已经写进库里了，改解析器和翻译层都追不回来。

    生产上 42 个绑定带着这种覆盖：一条只写着「第 4 季」的单集资源，覆盖表里却
    记着 166–195 整整 30 集。v70 重读一遍标题，读得出集号的按集号重写，读不出
    的把绑定覆盖收回去，等分类作业按新口径重建。
    """

    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    single, _ = catalog.ingest(
        "nyaa",
        "[GM-Team][国漫][一念永恒 第4季][Yi Nian Yong Heng 4th Season]"
        "[2026][08][AVC][GB][1080P]",
        "magnet:?xt=urn:btih:" + "e" * 40, source_key="plugin:nyaa",
    )
    bare, _ = catalog.ingest(
        "clxiong", "凡人修仙传-The.Immortal.Ascension.S01.1080p.NF.WEB-DL-CHIOS[52G]",
        "magnet:?xt=urn:btih:" + "f" * 40, source_key="plugin:clxiong",
    )
    intact, _ = catalog.ingest(
        "telegram", "📺 电视剧：吞噬星空 (2020) - S01E228",
        "https://115.com/s/v70-intact", source_key="tg:gimy115",
    )
    # 回到升级前的样子：两条资源都只剩季号，绑定覆盖是摊平出来的。
    with connection:
        connection.execute(
            "DELETE FROM schema_migration WHERE version = ?", (VERSION_V70,)
        )
        for resource_id, season, spread in (
            (single, 4, range(166, 196)), (bare, 1, [0]),
        ):
            connection.execute(
                """UPDATE resource_origin SET structured_season = ?,
                   structured_episodes_json = '[]', coverage_kind = 'season'
                   WHERE resource_id = ?""",
                (season, resource_id),
            )
            binding_id = f"binding-{resource_id}"
            connection.execute(
                """INSERT INTO resource_media_binding
                   (id, resource_id, media_id, match_state, confidence,
                    match_source, evidence_json, created_at, updated_at)
                   VALUES (?, ?, ?, 'auto', 90, 'auto', '{}', '', '')""",
                (binding_id, resource_id, f"media-{resource_id}"),
            )
            connection.executemany(
                """INSERT INTO resource_episode_coverage
                   (binding_id, season, episode, coverage_kind, created_at)
                   VALUES (?, ?, ?, ?, '')""",
                [
                    (binding_id, 1, episode, "episode" if episode else "season")
                    for episode in spread
                ],
            )
        apply_v70(connection)

    def origin_of(resource_id):
        return connection.execute(
            """SELECT structured_season, structured_episodes_json, coverage_kind
                 FROM resource_origin WHERE resource_id = ?""", (resource_id,),
        ).fetchone()

    # 方括号里那一格读出来了。
    row = origin_of(single)
    assert row["structured_season"] == 4
    assert json.loads(row["structured_episodes_json"]) == [8]
    assert [
        (row["season"], row["episode"], row["coverage_kind"])
        for row in connection.execute(
            """SELECT season, episode, coverage_kind FROM resource_origin_coverage
               WHERE origin_id IN
               (SELECT id FROM resource_origin WHERE resource_id = ?)""", (single,),
        ).fetchall()
    ] == [(4, 8, "episode")]
    # 读不出集号的那条，季号和空集号都原样留着——重读不等于瞎猜。
    assert json.loads(origin_of(bare)["structured_episodes_json"]) == []
    # 两条的绑定覆盖都收回去了，等分类作业按新口径重建。
    assert connection.execute(
        "SELECT COUNT(*) AS n FROM resource_episode_coverage"
    ).fetchone()["n"] == 0
    # 旧解析器读得懂的条目一个字都不许改。
    assert json.loads(connection.execute(
        "SELECT structured_episodes_json FROM resource_origin WHERE resource_id = ?",
        (intact,),
    ).fetchone()["structured_episodes_json"]) == [228]


def test_resource_structure_removes_telegram_metadata_from_display_title():
    rich = parse_resource_structure(
        "📺 花开锦绣 (2026) S01E05 ✨4K WEB-DL 🔶HDR10 ATMOS "
        "🌟 评分：0.0 📽 类型：剧情"
    )
    assert rich.title == "花开锦绣"
    assert rich.year == 2026

    inline_link = parse_resource_structure(
        "📺 凛冬下的罪恶 Vivid 高码率 杜比环绕声 "
        "https://115cdn.com/s/example?password=x5e1 (2026)"
    )
    assert inline_link.title == "凛冬下的罪恶"
    assert inline_link.year == 2026

    punctuation = parse_resource_structure("📺 天才，女友 (2026) S01E21 4K")
    assert punctuation.title == "天才，女友"


def test_catalog_recomputes_task_matching_and_fuses_sources(tmp_path):
    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    share = "https://115.com/s/season-pack"
    catalog.ingest(
        "pansou", "正确剧名 S01E01-E12 1080p HEVC", share,
        source_key="pansou:pack", source_name="PanSou 源",
    )
    catalog.ingest(
        "telegram", "正确剧名 第一季 全12集 1080p", share,
        source_key="tg:pack", source_name="可信频道", trust_score=90,
    )
    catalog.ingest(
        "telegram", "另一部剧 S01E03", "https://115.com/s/wrong",
        source_key="tg:wrong", source_name="可信频道",
    )
    results = catalog.search(["正确剧名"], 1, 3, "tv")
    assert len(results) == 1
    assert results[0]["source_count"] == 2
    assert results[0]["high_confidence"] is True
    assert "2 个来源交叉验证" in results[0]["match_reasons"]


def test_pansou_duplicate_channel_observations_reuse_one_origin(tmp_path):
    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    hits = [
        ResourceHit(
            title="将夜 (2026) S01E06", link="https://115.com/s/same-share",
            source="tg:gimy115", published_at="2026-05-21T03:23:31Z",
        ),
        ResourceHit(
            title="电视剧：将夜 (2026) - S01E06", link="https://115.com/s/same-share",
            source="tg:gimy115", published_at="2026-05-21T03:23:31Z",
            password="1234",
        ),
    ]
    assert catalog.ingest_pansou("query-duplicate", hits) == 2

    assert connection.execute("SELECT COUNT(*) FROM resource_item").fetchone()[0] == 1
    assert connection.execute("SELECT COUNT(*) FROM resource_origin").fetchone()[0] == 1
    origin = connection.execute(
        "SELECT access_code FROM resource_origin"
    ).fetchone()
    assert origin["access_code"] == "1234"


def test_duplicate_origin_migration_preserves_one_actionable_source(tmp_path):
    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    resource_id, first_origin = catalog.ingest(
        "pansou", "电视剧：将夜 (2026) - S01E06", "https://115.com/s/legacy-duplicate",
        source_key="legacy:one", source_name="tg:gimy115",
        published_at="2026-05-21T03:23:31Z",
    )
    _, second_origin = catalog.ingest(
        "pansou", "将夜 (2026) S01E06", "https://115.com/s/legacy-duplicate",
        source_key="legacy:two", source_name="legacy-temp",
        source_url="https://t.me/gimy115/42", access_code="1234",
        published_at="2026-05-21T03:23:31Z", trust_score=80,
    )
    with connection:
        # Simulate rows created by the old legacy import before source keys
        # were normalized around the real PanSou channel identity.
        connection.execute(
            "UPDATE resource_origin SET source_name = 'tg:gimy115' WHERE id = ?",
            (second_origin,),
        )
        connection.execute(
            """INSERT INTO resource_validation_event
               (id, resource_id, origin_id, kind, result_code, created_at)
               VALUES ('dedupe-event', ?, ?, 'pansou_check', 'ok', ?)""",
            (resource_id, first_origin, iso()),
        )

    assert collapse_duplicate_origins(connection) == 1
    detail = catalog.resource_detail(resource_id)

    assert len(detail["origins"]) == 1
    assert detail["origins"][0]["id"] == second_origin
    assert detail["origins"][0]["sourceURL"] == "https://t.me/gimy115/42"
    assert detail["origins"][0]["accessCodeConfigured"] is True
    assert detail["origins"][0]["accessCode"] == "1234"
    assert detail["validationEvents"][0]["originId"] == second_origin
    assert detail["validationEvents"][0]["accessCode"] == "1234"
    assert "password=1234" in detail["validationEvents"][0]["shareUrl"]


def test_structured_catalog_requires_canonical_media_and_covers_season_pack(tmp_path):
    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    catalog.ingest(
        "telegram", "正确剧名 S01E01-E12 2026 1080p",
        "https://115.com/s/structured-pack", source_key="tg:structured",
        source_name="可信频道",
    )
    catalog.ingest(
        "telegram", "同名但不同作品 S01E01-E12",
        "https://115.com/s/other-pack", source_key="tg:other",
    )
    subscription = {
        "id": "sub-structured", "tmdb_id": 9901, "kind": "tv",
        "title": "正确剧名", "original_title": "Correct Show", "season": 1,
        "aliases": "", "enabled": True,
    }
    assert catalog.classify_for_subscription(subscription) == 1

    results = catalog.structured_search(9901, "tv", 1, 8)
    assert len(results) == 1
    assert results[0]["share_hash"] == resource_share_hash("https://115.com/s/structured-pack")
    assert results[0]["coverage_kind"] == "episode"
    assert results[0]["coverage_episode_count"] == 12

    detail = catalog.resource_detail(results[0]["resource_id"])
    assert detail["classificationState"] == "matched"
    assert detail["structuredSeason"] == 1
    assert detail["mediaBindings"][0]["media"]["tmdbId"] == 9901


def test_unresolved_resource_never_enters_structured_task_selection(tmp_path):
    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    catalog.ingest(
        "pansou", "看似相近的剧 S01E01", "https://115.com/s/unresolved",
        source_key="pansou:unresolved",
    )
    subscription = {
        "id": "sub-unresolved", "tmdb_id": 9902, "kind": "tv",
        "title": "目标剧", "season": 1, "aliases": "",
    }
    catalog.ensure_media_for_subscription(subscription)
    assert catalog.structured_search(9902, "tv", 1, 1) == []


def test_v18_backfills_existing_origin_structure_without_external_calls(tmp_path):
    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    resource_id, _ = catalog.ingest(
        "telegram", "旧资源回填测试 S02E01-E03", "https://115.com/s/legacy-structure",
        source_key="tg:legacy-structure",
    )
    with connection:
        connection.execute(
            """UPDATE resource_origin SET structured_kind = NULL, structured_title = NULL,
                   structured_season = NULL, structured_episodes_json = NULL,
                   structure_confidence = 0 WHERE resource_id = ?""",
            (resource_id,),
        )
        connection.execute(
            """UPDATE resource_item SET structured_kind = NULL, structured_title = NULL,
                   structured_season = NULL, structured_episode_count = 0,
                   classification_state = 'unresolved' WHERE id = ?""",
            (resource_id,),
        )
        connection.execute(
            "DELETE FROM schema_migration WHERE version = 'v18_structured_resource_catalog'"
        )
    apply_v18(connection)
    item = connection.execute(
        """SELECT structured_kind, structured_season, structured_episode_count,
                   classification_state FROM resource_item WHERE id = ?""",
        (resource_id,),
    ).fetchone()
    assert item["structured_kind"] == "tv"
    assert item["structured_season"] == 2
    assert item["structured_episode_count"] == 3
    assert item["classification_state"] == "structured"


def test_v29_merges_115_host_aliases_and_repoints_candidates(tmp_path):
    connection = database(tmp_path)
    now = iso()
    legacy_url = "https://115.com/s/alias-share"
    cdn_url = "https://115cdn.com/s/alias-share"
    legacy_hash = hashlib.sha256(legacy_url.encode()).hexdigest()
    cdn_hash = hashlib.sha256(cdn_url.encode()).hexdigest()
    for resource_id, url, share_hash in (
        ("legacy-resource", legacy_url, legacy_hash),
        ("cdn-resource", cdn_url, cdn_hash),
    ):
        connection.execute(
            """INSERT INTO resource_item
               (id, share_hash, share_url, cloud_type, title, work_title,
                normalized_title, first_seen_at, last_seen_at, updated_at)
               VALUES (?, ?, ?, '115', '别名资源', NULL, '别名资源', ?, ?, ?)""",
            (resource_id, share_hash, url, now, now, now),
        )
    for origin_id, resource_id in (("legacy-origin", "legacy-resource"), ("cdn-origin", "cdn-resource")):
        connection.execute(
            """INSERT INTO resource_origin
               (id, resource_id, provider, source_key, title, first_seen_at, last_seen_at)
               VALUES (?, ?, 'telegram', ?, '别名资源', ?, ?)""",
            (origin_id, resource_id, origin_id, now, now),
        )
    subscription = SubscriptionRepo(connection).add(
        {"id": "alias-sub", "title": "别名资源", "tmdb_id": 9001, "kind": "tv", "season": 1}
    )
    task, _ = PipelineStore(connection).create_task(
        {"id": subscription["id"], "title": "别名资源", "tmdb_id": 9001, "kind": "tv"}, 1, 1
    )
    PipelineStore(connection).replace_candidates(
        task["id"], [{
            "id": "alias-candidate", "title": "别名资源", "url": legacy_url,
            "resource_id": "legacy-resource", "origin_id": "legacy-origin",
            "share_hash": legacy_hash,
        }]
    )
    connection.execute(
        """INSERT INTO transfer_job
           (id, url, url_hash, share_hash, drive_id, target_dir, state, created_at, updated_at)
           VALUES ('alias-transfer', ?, ?, ?, 'drive', '/temp', 'failed', ?, ?)""",
        (legacy_url, resource_url_hash(legacy_url), legacy_hash, now, now),
    )
    connection.commit()
    connection.execute("DELETE FROM schema_migration WHERE version = 'v29_115_share_aliases'")
    apply_v29_aliases(connection)
    rows = connection.execute("SELECT id, share_url, share_hash FROM resource_item").fetchall()
    assert [(row["id"], row["share_url"]) for row in rows] == [("cdn-resource", cdn_url)]
    candidate = connection.execute(
        "SELECT resource_id, url FROM resource_candidate WHERE id = 'alias-candidate'"
    ).fetchone()
    assert (candidate["resource_id"], candidate["url"]) == ("cdn-resource", cdn_url)
    transfer = connection.execute(
        "SELECT share_hash, url FROM transfer_job WHERE id = 'alias-transfer'"
    ).fetchone()
    assert transfer["share_hash"] == resource_share_hash(cdn_url)
    assert transfer["url"] == cdn_url




def test_auto_exclusion_never_becomes_high_confidence(tmp_path):
    catalog = ResourceCatalog(database(tmp_path))
    catalog.ingest(
        "telegram", "测试电影 2026 预告 4K", "https://115.com/s/trailer",
        source_key="tg:trailer", source_name="频道",
    )
    results = catalog.search(["测试电影"], 0, 0, "movie")
    assert len(results) == 1
    assert results[0]["auto_excluded"] is True
    assert results[0]["high_confidence"] is False


def test_fetch_jobs_are_deduplicated_and_success_is_cached(tmp_path):
    catalog = ResourceCatalog(database(tmp_path))
    first = catalog.schedule_fetch(
        "pansou", "测试剧", "tv", 1, priority=50, reason="subscription"
    )
    second = catalog.schedule_fetch(
        "pansou", "测试剧", "tv", 1, priority=10, reason="task_missing"
    )
    assert first["jobId"] == second["jobId"]
    job = catalog.acquire_fetch()
    catalog.finish_fetch(job, "success", 0)
    cached = catalog.schedule_fetch(
        "pansou", "测试剧", "tv", 1, priority=10, reason="task_missing"
    )
    assert cached["cached"] is True
    assert cached["jobId"] is None
    assert first["externalQuery"] is True
    assert second["externalQuery"] is False
    assert cached["externalQuery"] is False


def test_v19_resource_refresh_schedule_starts_at_next_window(tmp_path):
    connection = database(tmp_path)
    row = connection.execute(
        "SELECT cron, enabled, next_run_at FROM automation_schedule WHERE id = 'resource.refresh'"
    ).fetchone()
    assert row["cron"] == "15 */12 * * *"
    assert row["enabled"] == 1
    assert datetime.fromisoformat(row["next_run_at"]) > datetime.now().astimezone()
    assert connection.execute(
        "SELECT COUNT(*) FROM subscription_resource_refresh"
    ).fetchone()[0] == 0


def test_only_explicit_share_failure_can_be_permanent(tmp_path):
    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    resource_id, origin_id = catalog.ingest(
        "telegram", "测试剧 S01E01", "https://115.com/s/abc",
        source_key="tg:a", access_code="bad",
    )
    catalog.mark_origin_access_error(origin_id, "访问码错误")
    item = connection.execute(
        "SELECT permanent_state FROM resource_item WHERE id = ?", (resource_id,)
    ).fetchone()
    assert item["permanent_state"] is None
    catalog.mark_share_invalid(
        resource_share_hash("https://115.com/s/abc"),
        "share_cancelled", "分享已取消",
    )
    assert connection.execute(
        "SELECT permanent_state FROM resource_item WHERE id = ?", (resource_id,)
    ).fetchone()["permanent_state"] == "share_cancelled"


def test_resource_library_lists_sources_with_access_code(tmp_path):
    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    resource_id, _ = catalog.ingest(
        "pansou", "资源库测试剧 S01", "https://115.com/s/library-test",
        source_key="pansou:library", source_name="PanSou 频道",
        access_code="2468", work_title="Resource Library Test",
    )
    catalog.ingest(
        "telegram", "资源库测试剧 第一季", "https://115.com/s/library-test",
        source_key="telegram:library", source_name="TG 频道",
        source_url="https://t.me/example/42", trust_score=90,
    )

    listing = catalog.list_resources(query="资源库测试剧")
    assert listing["total"] == 1
    item = listing["items"][0]
    assert item["id"] == resource_id
    assert item["sourceCount"] == 2
    assert item["accessCodeConfigured"] is True
    assert item["accessCode"] == "2468"
    assert "password=2468" in item["shareURLWithAccess"]

    detail = catalog.resource_detail(resource_id)
    assert {origin["provider"] for origin in detail["origins"]} == {
        "pansou", "telegram",
    }
    assert detail["accessCode"] == "2468"
    assert "password=2468" in detail["shareURLWithAccess"]
    protected = next(origin for origin in detail["origins"] if origin["accessCodeConfigured"])
    assert protected["accessCode"] == "2468"
    assert "password=2468" in protected["shareURL"]


def test_offline_resources_are_first_class_and_not_checkable(tmp_path):
    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    ed2k = "ed2k://|file|测试剧.S01E01.mkv|123|ABC|/"
    magnet = "magnet:?xt=urn:btih:ABC123&dn=测试剧"
    ed_id, ed_origin = catalog.ingest(
        "telegram", "测试剧 S01E01 2026", ed2k,
        source_key="telegram:ed2k", access_code="不应保存",
        transfer_type="ed2k",
    )
    mag_id, _ = catalog.ingest(
        "telegram", "测试剧 S01E02 2026", magnet,
        source_key="telegram:magnet", transfer_type="magnet",
    )
    detail = catalog.resource_detail(ed_id)
    assert detail["transferType"] == "ed2k"
    assert detail["transferLabel"] == "115 离线下载"
    assert detail["linkState"] == "not_applicable"
    assert detail["linkCheckApplicable"] is False
    assert detail["canCheck"] is False
    assert detail["accessCode"] is None
    assert detail["origins"][0]["accessCode"] is None
    assert detail["origins"][0]["transferUrl"] == ed2k
    assert catalog.list_resources(transfer_type="ed2k")["items"][0]["id"] == ed_id
    assert catalog.list_resources(transfer_type="magnet")["items"][0]["id"] == mag_id
    stats = catalog.stats()
    assert stats["transferTypeCounts"] == {"ed2k": 1, "magnet": 1}
    assert stats["notCheckableCount"] == 2
    assert connection.execute(
        "SELECT access_code FROM resource_origin WHERE id = ?", (ed_origin,)
    ).fetchone()[0] is None


def test_v39_corrects_protocol_types_and_builds_indexes(tmp_path):
    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    resource_id, origin_id = catalog.ingest(
        "telegram", "迁移电驴资源", "ed2k://|file|迁移.mkv|1|ABCDEF|/",
        source_key="telegram:migration-ed2k", transfer_type="ed2k",
    )
    with connection:
        connection.execute("UPDATE resource_item SET transfer_type = 'share' WHERE id = ?", (resource_id,))
        connection.execute("UPDATE resource_origin SET transfer_type = 'share', access_code = 'bad' WHERE id = ?", (origin_id,))
        connection.execute("DELETE FROM schema_migration WHERE version = 'v39_unified_resource_types'")
    apply_v39_types(connection)
    row = connection.execute("SELECT transfer_type FROM resource_item WHERE id = ?", (resource_id,)).fetchone()
    origin = connection.execute("SELECT transfer_type, access_code FROM resource_origin WHERE id = ?", (origin_id,)).fetchone()
    assert row["transfer_type"] == "ed2k"
    assert origin["transfer_type"] == "ed2k"
    assert origin["access_code"] is None
    indexes = {row["name"] for row in connection.execute("PRAGMA index_list(resource_item)").fetchall()}
    assert "idx_resource_item_transfer_seen" in indexes
    assert _type_for_url("magnet:?xt=urn:btih:test") == "magnet"
    assert _type_for_url("https://115cdn.com/s/test") == "share"


def test_restored_resource_ignores_historical_transfer_failure(tmp_path):
    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    store = PipelineStore(connection)
    url = "https://115.com/s/restored-share"
    resource_id, _ = catalog.ingest(
        "telegram", "恢复测试资源", url, source_key="telegram:restore"
    )
    digest = resource_share_hash(url)
    catalog.mark_share_invalid(digest, "share_expired", "分享已过期")
    now = iso()
    with connection:
        connection.execute(
            """INSERT INTO transfer_job
               (id, url, url_hash, share_hash, drive_id, target_dir, state,
                failure_code, created_at, updated_at)
               VALUES ('historical-invalid', ?, ?, ?, 'drive', '/tmp',
                       'failed', 'share_expired', ?, ?)""",
            (url, resource_url_hash(url), digest, now, now),
        )
    assert digest in store.known_invalid_resources([url])

    catalog.restore_share(resource_id, "115 只读验证确认可用", "job-restore")

    assert digest not in store.known_invalid_resources([url])
    item = catalog.resource_detail(resource_id)
    assert item["permanentState"] is None
    assert item["lastRecheckResult"] == "restored"
    assert item["validationEvents"][0]["resultCode"] == "restored"


def test_existing_resource_title_refreshes_fts_index(tmp_path):
    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    url = "https://115.com/s/title-refresh"
    catalog.ingest(
        "pansou", "短标题", url, source_key="pansou:title-1"
    )
    catalog.ingest(
        "telegram", "更新后的更长资源标题", url, source_key="telegram:title-2"
    )
    result = catalog.list_resources(query="更新后的更长资源标题")
    assert result["total"] == 1
    assert result["items"][0]["title"] == "更新后的更长资源标题"


def test_resource_library_uses_stable_keyset_pagination(tmp_path):
    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    for index in range(5):
        catalog.ingest(
            "pansou",
            f"分页资源 {index}",
            f"https://115.com/s/keyset-{index}",
            source_key=f"pansou:keyset:{index}",
        )
    first = catalog.list_resources(sort="title", limit=2)
    second = catalog.list_resources(
        sort="title", limit=2, cursor=first["nextCursor"]
    )
    assert first["nextCursor"]
    assert len(first["items"]) == 2
    assert len(second["items"]) == 2
    assert {
        item["id"] for item in first["items"]
    }.isdisjoint(item["id"] for item in second["items"])
    decoded = catalog._decode_keyset_cursor(first["nextCursor"], "title")
    assert decoded[0] is not None and decoded[1]


def test_candidates_carry_the_catalog_display_name(tmp_path):
    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    store = PipelineStore(connection)
    subscription = {
        "id": "sub-name", "tmdb_id": 9904, "kind": "tv", "title": "花开锦绣",
        "season": 1, "aliases": "", "enabled": True,
    }
    with connection:
        connection.execute(
            """INSERT INTO subscription(id, title, tmdb_id, season, kind, enabled, created_at)
               VALUES (?, ?, ?, ?, ?, 1, ?)""",
            ("sub-name", "花开锦绣", 9904, 1, "tv", iso()),
        )
    # A real provider caption: a name line, a plot summary and mirror links.
    catalog.ingest(
        "telegram",
        "名称：花开锦绣 (2026) S01E01【4K.高码率】\n\n描述：剧情简介很长很长\n"
        "夸克：https://pan.quark.cn/s/abc\n115：https://115.com/s/display-name",
        "https://115.com/s/display-name",
        source_key="tg:display-name",
    )
    catalog.classify_for_subscription(subscription)
    task, _ = store.create_task(subscription, 1, 1)
    store.replace_candidates(task["id"], catalog.structured_search(9904, "tv", 1, 1))

    candidate = store.candidates(task["id"])[0]
    assert candidate["displayName"] == "花开锦绣（2026）· S01E01"
    assert candidate["displayTitle"] == "花开锦绣（2026）"
    assert candidate["coverageLabel"] == "S01E01"
    # The raw caption stays available; it is only no longer the headline.
    assert candidate["title"].startswith("名称：花开锦绣")


def test_candidates_without_a_resource_keep_working(tmp_path):
    connection = database(tmp_path)
    store = PipelineStore(connection)
    subscription = {
        "id": "sub-orphan", "tmdb_id": 9905, "kind": "tv", "title": "无资源剧",
        "season": 1, "aliases": "", "enabled": True,
    }
    with connection:
        connection.execute(
            """INSERT INTO subscription(id, title, tmdb_id, season, kind, enabled, created_at)
               VALUES (?, ?, ?, ?, ?, 1, ?)""",
            ("sub-orphan", "无资源剧", 9905, 1, "tv", iso()),
        )
    task, _ = store.create_task(subscription, 1, 1)
    store.replace_candidates(task["id"], [
        {"title": "无资源剧 S01E01", "url": "https://115.com/s/orphan", "source": "tg:orphan"},
    ])

    candidate = store.candidates(task["id"])[0]
    assert candidate["title"] == "无资源剧 S01E01"
    assert candidate.get("displayName") is None


def test_offline_link_coverage_comes_from_its_own_filename(tmp_path):
    """An ed2k delivers one file and must not inherit the caption's 【更N集】."""

    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    caption = "凡人修仙传 年番4 慕兰之战【更184集】"
    ed2k = (
        "ed2k://|file|A Record of a Mortal's Journey to Immortality.2020."
        "S01E184.2160p.WEB-DL.AVC.AAC-WF.mp4|2479018799|"
        "0A4D8CE88316E178104F791344B7BEEF|/"
    )
    ed_id, ed_origin = catalog.ingest(
        "telegram", caption, ed2k,
        source_key="telegram:mortal-ed2k", transfer_type="ed2k",
    )
    share_id, share_origin = catalog.ingest(
        "telegram", caption, "https://115cdn.com/s/swzmortal",
        source_key="telegram:mortal-share",
    )

    def coverage(origin_id):
        return sorted(
            row["episode"] for row in connection.execute(
                "SELECT episode FROM resource_origin_coverage WHERE origin_id = ?",
                (origin_id,),
            ).fetchall()
        )

    assert coverage(ed_origin) == [184]
    assert coverage(share_origin) == []
    assert len(json.loads(connection.execute("SELECT structured_episodes_json FROM resource_origin WHERE id=?", (share_origin,)).fetchone()[0])) == 184
    assert connection.execute(
        "SELECT structured_episode_count FROM resource_item WHERE id = ?",
        (ed_id,),
    ).fetchone()[0] == 1
    # The display title still comes from the caption, not the filename.
    assert catalog.resource_detail(ed_id)["structuredTitle"] == "凡人修仙传 年番4 慕兰之战"
    assert share_id != ed_id


def test_offline_link_without_episode_markers_keeps_the_caption_coverage(tmp_path):
    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    _, origin_id = catalog.ingest(
        "telegram", "某剧 第1季 第1-6集", "ed2k://|file|某剧.合集.mkv|4096|ABCDEF|/",
        source_key="telegram:pack-ed2k", transfer_type="ed2k",
    )
    assert sorted(
        row["episode"] for row in connection.execute(
            "SELECT episode FROM resource_origin_coverage WHERE origin_id = ?",
            (origin_id,),
        ).fetchall()
    ) == [1, 2, 3, 4, 5, 6]


def test_offline_link_drops_a_cumulative_span_it_cannot_place(tmp_path):
    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    _, origin_id = catalog.ingest(
        "telegram", "凡人修仙传 年番4【更183集】", "ed2k://|file|183 4K.mp4|1|AB|/",
        source_key="telegram:bare-number-ed2k", transfer_type="ed2k",
    )
    # 更183集 counts the accompanying share, and "183 4K.mp4" names no episode.
    # Claiming 1-183 would offer this one file to every episode of the season.
    assert connection.execute(
        "SELECT COUNT(*) FROM resource_origin_coverage WHERE origin_id = ?",
        (origin_id,),
    ).fetchone()[0] == 0


def test_share_keeps_the_cumulative_span_a_link_would_lose(tmp_path):
    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    _, origin_id = catalog.ingest(
        "telegram", "凡人修仙传 年番4【更183集】", "https://115cdn.com/s/abc123#",
        source_key="telegram:cumulative-share", transfer_type="share",
    )
    assert connection.execute(
        "SELECT COUNT(*) FROM resource_origin_coverage WHERE origin_id = ?",
        (origin_id,),
    ).fetchone()[0] == 0
    assert len(json.loads(connection.execute("SELECT structured_episodes_json FROM resource_origin WHERE id=?", (origin_id,)).fetchone()[0])) == 183


def test_magnet_coverage_comes_from_its_display_name(tmp_path):
    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    _, origin_id = catalog.ingest(
        "telegram", "某剧【更20集】",
        "magnet:?xt=urn:btih:0A4D8CE88316E178104F791344B7BEEF"
        "&dn=%E6%9F%90%E5%89%A7.S01E07.mkv",
        source_key="telegram:magnet-dn", transfer_type="magnet",
    )
    assert [
        row["episode"] for row in connection.execute(
            "SELECT episode FROM resource_origin_coverage WHERE origin_id = ?",
            (origin_id,),
        ).fetchall()
    ] == [7]


def test_link_payloads_never_contribute_episodes_to_a_caption(tmp_path):
    """A sibling link's filename must not widen the share's own coverage."""

    structure = parse_resource_structure(
        "某剧 第3集 "
        "ed2k://|file|某剧.S01E99.mkv|1|0A4D8CE88316E178104F791344B7BEEF|/"
    )
    assert structure.episodes == (3,)


def test_v44_repairs_truncated_ed2k_links_and_their_coverage(tmp_path):
    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    full = (
        "ed2k://|file|A Record of a Mortal's Journey to Immortality.2020."
        "S01E184.2160p.WEB-DL.AVC.AAC-WF.mp4|2479018799|"
        "0A4D8CE88316E178104F791344B7B1BC|/"
    )
    caption = (
        "名称：凡人修仙传 年番4 慕兰之战(2026)【更184集】【4K.高码率】\n"
        "115用户复制直接云保存\n" + full
    )
    # The shape the old whitespace-terminated extractor produced.
    resource_id, origin_id = catalog.ingest(
        "telegram", caption, "ed2k://|file|A",
        source_key="telegram:truncated", transfer_type="ed2k",
    )
    # Restore the coverage the old parser left behind: the caption's cumulative
    # 【更184集】 claimed for a file that holds one episode.  Today's ingest no
    # longer writes this, but every row already in the database does.
    with connection:
        connection.execute(
            "UPDATE resource_origin SET structured_season = 1,"
            " structured_episodes_json = ?, coverage_kind = 'episodes'"
            " WHERE id = ?",
            (json.dumps(list(range(1, 185))), origin_id),
        )
        connection.executemany(
            "INSERT INTO resource_origin_coverage"
            "(origin_id, season, episode, coverage_kind, created_at)"
            " VALUES(?, 1, ?, 'episode', '2026-08-24T00:00:00+00:00')",
            [(origin_id, episode) for episode in range(1, 185)],
        )
        connection.execute(
            "UPDATE resource_item SET structured_episode_count = 184 WHERE id = ?",
            (resource_id,),
        )
        connection.execute(
            "DELETE FROM schema_migration WHERE version = ?", (V44_VERSION,)
        )
    apply_v44(connection)

    row = connection.execute(
        "SELECT share_url, share_hash, structured_episode_count FROM resource_item WHERE id = ?",
        (resource_id,),
    ).fetchone()
    assert row["share_url"] == full
    assert row["share_hash"] == resource_share_hash(full)
    assert row["structured_episode_count"] == 1
    assert [
        item["episode"] for item in connection.execute(
            "SELECT episode FROM resource_origin_coverage WHERE origin_id = ?",
            (origin_id,),
        ).fetchall()
    ] == [184]
    # The candidate that already pointed at this row still points at it.
    assert catalog.resource_detail(resource_id)["origins"][0]["transferUrl"] == full


def test_v44_leaves_share_resources_alone(tmp_path):
    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    resource_id, origin_id = catalog.ingest(
        "telegram", "凡人修仙传【更184集】", "https://115cdn.com/s/swzkeep",
        source_key="telegram:share-keep",
    )
    with connection:
        connection.execute(
            "DELETE FROM schema_migration WHERE version = ?", (V44_VERSION,)
        )
    apply_v44(connection)
    assert connection.execute(
        "SELECT COUNT(*) FROM resource_origin_coverage WHERE origin_id = ?",
        (origin_id,),
    ).fetchone()[0] == 0
    assert len(json.loads(connection.execute("SELECT structured_episodes_json FROM resource_origin WHERE id=?", (origin_id,)).fetchone()[0])) == 184
    assert connection.execute(
        "SELECT share_url FROM resource_item WHERE id = ?", (resource_id,),
    ).fetchone()[0] == "https://115cdn.com/s/swzkeep"


def test_an_offline_link_yields_the_hash_115_files_its_task_under():
    """115 按 info hash 记离线任务，所以链接里的 hash 就是任务 id。

    ed2k 的文件名可以带空格和撇号，只有竖线是分隔符；磁力的 hash 藏在
    ``xt=urn:btih:`` 里，可能是 40 位十六进制，也可能是 32 位 base32。
    """

    assert download_link_hash(
        "ed2k://|file|凡人修仙传.S01E185.mp4|2002086228"
        "|F2D57546AC43E03869C813A0A96B28B8|/"
    ) == "f2d57546ac43e03869c813a0a96b28b8"
    assert download_link_hash(
        "ed2k://|file|A Record of a Mortal's Journey.S01E184.mp4|123"
        "|0A4D8CE88316E178104F791344B7B1BC|h=abc|/"
    ) == "0a4d8ce88316e178104f791344b7b1bc"
    assert download_link_hash(
        "magnet:?xt=urn:btih:0A4D8CE88316E178104F791344B7B1BC0A4D8CE8&dn=x"
    ) == "0a4d8ce88316e178104f791344b7b1bc0a4d8ce8"
    assert download_link_hash(
        "magnet:?xt=urn:btih:BUGZQ3UIGLQXQECPPEJUJN5RXQ&dn=x"
    ) is None  # 26 位，既不是 40 位十六进制也不是 32 位 base32

    # 没有 hash 可读的链接不能编一个出来。
    assert download_link_hash("https://mirror.invalid/file.mp4") is None
    assert download_link_hash("ed2k://|file|A") is None
    assert download_link_hash("magnet:?xt=urn:ed2k:F2D57546AC43E03869C813A0A96B28B8") is None
    assert download_link_hash("") is None


def test_an_offline_link_declares_the_size_of_the_file_it_stands_for():
    """115 会把离线文件名里的空格吃掉，链接声明的大小是唯一没被改写的身份。

    ``183 4K.mp4`` 落到 115 上变成 ``1834K.mp4``，名字里的集数就没了；
    大小是第四个字段，重命名动不了它。
    """

    assert download_link_size(
        "ed2k://|file|183 4K.mp4|2519122504|91D140E4951068404770151D9E7EFCCD|/"
    ) == 2519122504
    assert download_link_size(
        "ed2k://|file|A Record of a Mortal's Journey.S01E184.mp4|2479018799"
        "|0A4D8CE88316E178104F791344B7B1BC|h=abc|/"
    ) == 2479018799
    assert download_link_size("magnet:?xt=urn:btih:" + "a" * 40 + "&xl=1234") == 1234

    # 读不出大小就不能编一个出来，0 和负数也不是大小。
    assert download_link_size("ed2k://|file|x.mp4|0|" + "A" * 32 + "|/") is None
    assert download_link_size("ed2k://|file|x.mp4|不是数字|" + "A" * 32 + "|/") is None
    assert download_link_size("ed2k://|file|A") is None
    assert download_link_size("magnet:?xt=urn:btih:" + "a" * 40) is None
    assert download_link_size("https://mirror.invalid/file.mp4") is None
    assert download_link_size("") is None


def test_a_share_that_refused_transfer_falls_behind_the_ones_nobody_tried(tmp_path):
    """Suspicion has to change the running order, or it changes nothing at all.

    A share that 115 browses but refuses to receive stays perfectly healthy to
    every read-only check, so it kept its place at the head of the candidate
    list and every task picked it again.  It sinks instead of disappearing:
    115 never called it invalid, and an episode with a single source still
    needs that source.
    """

    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    catalog.ingest(
        "telegram", "沉底剧 S01E01-E12 2026 1080p",
        "https://115.com/s/refused-pack", source_key="tg:refused",
        source_name="先来的频道",
    )
    catalog.ingest(
        "telegram", "沉底剧 S01E01-E12 2026 1080p",
        "https://115.com/s/untried-pack", source_key="tg:untried",
        source_name="没试过的频道",
    )
    subscription = {
        "id": "sub-refused", "tmdb_id": 9931, "kind": "tv",
        "title": "沉底剧", "season": 1, "aliases": "", "enabled": True,
    }
    assert catalog.classify_for_subscription(subscription) == 2
    refused_hash = resource_share_hash("https://115.com/s/refused-pack")
    before = [row["share_hash"] for row in catalog.structured_search(9931, "tv", 1, 3)]
    assert len(before) == 2

    catalog.mark_share_suspected(
        refused_hash, "share_not_receivable", "115 可以浏览这个分享，但拒绝转存其中的文件",
    )
    after = [row["share_hash"] for row in catalog.structured_search(9931, "tv", 1, 3)]
    assert set(after) == set(before), "疑似失效只降级，不能把来源从候选里删掉"
    assert after[-1] == refused_hash

    # 转存成功是唯一能推翻这个结论的证据；别的地方都清不掉 suspected。
    catalog.clear_share_suspicion(refused_hash, "115 已受理转存请求")
    assert connection.execute(
        "SELECT suspected_state FROM resource_item WHERE share_hash = ?",
        (refused_hash,),
    ).fetchone()["suspected_state"] is None
    assert connection.execute(
        """SELECT COUNT(*) AS total FROM resource_validation_event
           WHERE result_code = 'restored'""",
    ).fetchone()["total"] == 1


def test_clearing_suspicion_never_touches_a_retired_share(tmp_path):
    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    resource_id, _ = catalog.ingest(
        "telegram", "已退休剧 S01E01", "https://115.com/s/retired",
        source_key="tg:retired",
    )
    catalog.mark_share_invalid(
        resource_share_hash("https://115.com/s/retired"),
        "share_cancelled", "分享已取消",
    )
    catalog.clear_share_suspicion(
        resource_share_hash("https://115.com/s/retired"), "115 已受理转存请求",
    )
    assert connection.execute(
        "SELECT permanent_state FROM resource_item WHERE id = ?", (resource_id,)
    ).fetchone()["permanent_state"] == "share_cancelled"


def test_the_season_a_transfer_saw_replaces_the_one_the_title_implied(tmp_path):
    """转存回来的文件名说了实话，标题的兜底季号就该让位。

    「一念永恒 (2020) 更新至16集」不写季号，解析兜底记成第 1 季；包里其实是
    ``一念永恒.S03E01.mkv``…``S03E16.mkv``。不更正的话，第 1 季的订阅每一轮
    都会重新选中它，转存 8.5 GB 回来一集也对不上。
    """

    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    url = "https://115cdn.com/s/eternal-pack?password=1234"
    resource_id, _ = catalog.ingest(
        "pansou", "一念永恒 (2020) 更新至16集", url,
        source_key="pansou:eternal", source_name="频道 A", access_code="1234",
    )
    subscription = {
        "id": "sub-eternal", "tmdb_id": 107371, "kind": "tv",
        "title": "一念永恒", "season": 1, "aliases": "", "enabled": True,
    }
    # 兜底季号让第 1 季的订阅认下了这份包。
    assert catalog.classify_for_subscription(subscription) == 0
    assert catalog.structured_search(107371, "tv", 1, 1)

    observed = list(range(1, 17))
    assert catalog.record_observed_season(
        resource_share_hash(url), {3: observed},
        "转存完成后，包里是第 3 季（S03E01–E16），本任务要第 1 季第 1 集",
    ) is True

    # 覆盖落到 origin 上，所以下一轮分类不会把第 1 季重新写回来。
    catalog.classify_for_subscription(subscription)
    assert catalog.structured_search(107371, "tv", 1, 1) == []
    assert {
        row["season"] for row in connection.execute(
            "SELECT DISTINCT season FROM resource_origin_coverage"
        ).fetchall()
    } == {3}
    assert {
        row["season"] for row in connection.execute(
            "SELECT DISTINCT season FROM resource_episode_coverage"
        ).fetchall()
    } == set()
    origin = connection.execute(
        "SELECT structured_season, structured_episodes_json FROM resource_origin"
    ).fetchone()
    assert origin["structured_season"] == 3
    assert json.loads(origin["structured_episodes_json"]) == observed
    event = connection.execute(
        "SELECT kind, detail FROM resource_classification_event ORDER BY created_at DESC"
    ).fetchone()
    assert event["kind"] == "auto"
    assert "第 3 季" in event["detail"]


def test_a_season_nobody_recognised_is_not_written_back(tmp_path):
    """没有分享对得上、或者一集都没数出来时，什么都别改。"""

    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    url = "https://115cdn.com/s/nothing-observed?password=1234"
    catalog.ingest(
        "pansou", "一念永恒 (2020) 更新至16集", url, source_key="pansou:nothing",
    )

    assert catalog.record_observed_season(
        resource_share_hash(url), {0: [1, 2]}, "空的",
    ) is False
    assert catalog.record_observed_season("no-such-hash", {3: [1]}, "找不到") is False
    assert connection.execute(
        "SELECT structured_season FROM resource_origin"
    ).fetchone()["structured_season"] is None


MIXED_PACKS = [
    (
        "名称: 沧元图S02E63+灵笼S02E09｜高码2.6G无台标",
        [("沧元图", [(2, (63,))]), ("灵笼", [(2, (9,))]), ("高码2.6G无台标", [])],
    ),
    (
        "名称: 灵笼S02E11+龙族S02E04+沧元图S02E65+苍兰诀S02E04",
        [("灵笼", [(2, (11,))]), ("龙族", [(2, (4,))]),
         ("沧元图", [(2, (65,))]), ("苍兰诀", [(2, (4,))])],
    ),
    (
        "名称: 灵笼 S02E12+沧元图S03E66+龙族S02E05",
        [("灵笼", [(2, (12,))]), ("沧元图", [(3, (66,))]), ("龙族", [(2, (5,))])],
    ),
    (
        "名称: 灵笼S02E10+沧元图S03E64+龙族+苍兰诀最新",
        [("灵笼", [(2, (10,))]), ("沧元图", [(3, (64,))]),
         ("龙族", []), ("苍兰诀最新", [])],
    ),
    (
        "名称: 一念永恒S03E59+遮天119",
        [("一念永恒", [(3, (59,))]), ("遮天", [(None, (119,))])],
    ),
    (
        "名称: 遮天 EP121+紫川S02E04｜老太婆姬慧终于下线了",
        [("遮天", [(None, (121,))]), ("紫川", [(2, (4,))]),
         ("老太婆姬慧终于下线了", [])],
    ),
    ("名称: 遮天128+紫川11", [("遮天", [(None, (128,))]), ("紫川", [(None, (11,))])]),
    (
        "名称: 凡人修仙传 EP150，诡秘之主S01E03，云深不知梦S01E01-02｜均为高码版本，115链接可跳转",
        [("凡人修仙传", [(None, (150,))]), ("诡秘之主", [(1, (3,))]),
         ("云深不知梦", [(1, (1, 2))]), ("均为高码版本", []), ("115链接可跳转", [])],
    ),
]


def test_a_share_holding_two_shows_gives_each_its_own_episodes():
    """资源库里真实存在的七条混合包，逐条断言谁拿到了哪几集。

    从前作品名只取最前面那一段，集号却把整串的正则命中合并成一份：
    ``灵笼S02E11+龙族S02E04+沧元图S02E65`` 记成灵笼的第 4、11、65 集，于是资源
    库相信灵笼的第 4 集有源可用——那个文件其实是龙族的。
    """

    for title, expected in MIXED_PACKS:
        structure = parse_resource_structure(title)
        assert [
            (work.title, [(group.season, group.episodes) for group in work.coverage_groups]
             or ([(None, work.unseasoned_episodes)] if work.unseasoned_episodes else []))
            for work in structure.works
        ] == expected, title


def test_a_single_work_title_is_never_carved_up():
    """分隔符两边说不出作品和集号的，就不是两部作品——一个字都不许切。"""

    for title in (
        "云秀行(2026)全36集 4K SDR 60帧 高码率(DTS环绕声+杜比环绕声)",
        "名称:揭秘日(2026)【4K.DV&HDR10+ 双版本】【高码率】【内封简繁英】",
        "凡人修仙传 年番4 慕兰之战(2026)【更190集】【4K.高码率】【内嵌简中】",
        "沧元图 S02E54.4K|群战新歌上线,燃起来!",
        "4K+HDR10",
        "国语+粤语",
        # 逗号现在也切，但拦得住的是那道两段闸：「有你」「你好」这半截数不出集号。
        "📺 电视剧：有你，我不怕 (2026) - S01E01-E06(完结)",
        "📺 电视剧：说了不打算爱我的公爵继承人，不知为何对我宠爱有加 (2026) 更新至2集",
        "你好，之华 (2018) 1080P",
    ):
        structure = parse_resource_structure(title)
        assert len(structure.works) == 1, title
        # 单作品资源的顶层结果就是整串的解析结果，分类走的还是原来那条路。
        assert structure.works[0].coverage_groups == structure.coverage_groups
        assert origin_works_json(structure) is None


def test_a_mixed_pack_only_offers_each_show_its_own_segment(tmp_path):
    """分类按段各归各家：沧元图只拿到第 65 集，第 4、11 集是别人的。"""

    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    resource_id, _ = catalog.ingest(
        "telegram", "名称: 灵笼S02E11+龙族S02E04+沧元图S02E65+苍兰诀S02E04",
        "https://115.com/s/mixed-pack", source_key="tg:mixed",
    )
    canyuan = {
        "id": "sub-canyuan", "tmdb_id": 9911, "kind": "tv", "title": "沧元图",
        "season": 2, "aliases": "", "enabled": True,
    }
    linglong = {
        "id": "sub-linglong", "tmdb_id": 9912, "kind": "tv", "title": "灵笼",
        "season": 2, "aliases": "", "enabled": True,
    }
    assert catalog.classify_for_subscription(canyuan) == 1
    assert catalog.classify_for_subscription(linglong) == 1

    assert [row["episode"] for row in connection.execute(
        """SELECT coverage.episode FROM resource_episode_coverage coverage
             JOIN resource_media_binding binding ON binding.id = coverage.binding_id
             JOIN catalog_media media ON media.id = binding.media_id
            WHERE media.tmdb_id = 9911 ORDER BY coverage.episode""",
    ).fetchall()] == [65]
    assert [row["episode"] for row in connection.execute(
        """SELECT coverage.episode FROM resource_episode_coverage coverage
             JOIN resource_media_binding binding ON binding.id = coverage.binding_id
             JOIN catalog_media media ON media.id = binding.media_id
            WHERE media.tmdb_id = 9912 ORDER BY coverage.episode""",
    ).fetchall()] == [11]
    # 选源那一步也只看得见自己的那一集。
    assert catalog.structured_search(9911, "tv", 2, 65)
    assert catalog.structured_search(9911, "tv", 2, 11) == []
    assert catalog.structured_search(9911, "tv", 2, 4) == []
    assert resource_id


def test_a_show_the_pack_only_names_gets_no_episodes(tmp_path):
    """段里只有名字、没有集号，就是「这包里有它，但说不清哪几集」。"""

    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    catalog.ingest(
        "telegram", "名称: 灵笼S02E10+沧元图S03E64+龙族+苍兰诀最新",
        "https://115.com/s/named-only", source_key="tg:named-only",
    )
    dragon = {
        "id": "sub-dragon", "tmdb_id": 9913, "kind": "tv", "title": "龙族",
        "season": 2, "aliases": "", "enabled": True,
    }
    catalog.ensure_media_for_subscription(dragon)
    assert catalog.classify_for_subscription(dragon) == 0
    assert catalog.structured_search(9913, "tv", 2, 10) == []


def test_v58_splits_the_mixed_packs_already_in_the_library(tmp_path):
    """存量的混合包按段重写，单作品资源一个字节都不动。"""

    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    mixed, _ = catalog.ingest(
        "telegram", "名称: 沧元图S02E63+灵笼S02E09｜高码2.6G无台标",
        "https://115.com/s/v58-mixed", source_key="tg:v58-mixed",
    )
    plain, _ = catalog.ingest(
        "telegram", "📺 电视剧：吞噬星空 (2020) - S01E228",
        "https://115.com/s/v58-plain", source_key="tg:v58-plain",
    )
    # 回到升级前的样子：整串合并成一份覆盖，分段结果还不存在。
    with connection:
        connection.execute(
            "DELETE FROM schema_migration WHERE version = ?", (V58_VERSION,)
        )
        connection.execute(
            """UPDATE resource_origin SET structured_works_json = NULL,
                   structured_episodes_json = '[9, 63]'
               WHERE resource_id = ?""",
            (mixed,),
        )
        connection.executemany(
            """INSERT OR REPLACE INTO resource_origin_coverage
               (origin_id, season, episode, coverage_kind, created_at)
               SELECT id, 2, ?, 'episode', ? FROM resource_origin WHERE resource_id = ?""",
            [(9, iso(), mixed), (63, iso(), mixed)],
        )
        apply_v58(connection)

    row = connection.execute(
        """SELECT structured_works_json, structured_episodes_json
             FROM resource_origin WHERE resource_id = ?""", (mixed,),
    ).fetchone()
    assert json.loads(row["structured_episodes_json"]) == [63]
    assert [work["title"] for work in json.loads(row["structured_works_json"])] == [
        "沧元图", "灵笼", "高码2.6G无台标",
    ]
    assert [dict(row)["episode"] for row in connection.execute(
        """SELECT episode FROM resource_origin_coverage WHERE origin_id IN
           (SELECT id FROM resource_origin WHERE resource_id = ?)""", (mixed,),
    ).fetchall()] == [63]
    # 单作品资源不写这一列，覆盖也原样留着。
    plain_row = connection.execute(
        """SELECT structured_works_json, structured_episodes_json
             FROM resource_origin WHERE resource_id = ?""", (plain,),
    ).fetchone()
    assert plain_row["structured_works_json"] is None
    assert json.loads(plain_row["structured_episodes_json"]) == [228]


def _failed_unmatched_task(connection, url, season, files):
    """一条早就停在「未找到匹配文件」上的任务，连着它那次转存的清单。

    v59 上线之前失败的任务就是这个样子：转存把整包收回来了，文件名写着
    第 3 季，任务要第 1 季，于是失败——但没人把这件事写回资源库。
    """

    from current_pipeline import configured_store
    store = configured_store(connection)
    subscription = {
        "id": "sub-backfill", "title": "一念永恒", "tmdb_id": 107371,
        "kind": "tv", "season": season,
    }
    SubscriptionRepo(connection).add(dict(subscription))
    CloudDriveRepo(connection).add({"id": "drive-1", "name": "115 fixture", "kind": "pan115"})
    task, _ = store.create_task(subscription, season, 1)
    transfer = store.find_or_create_transfer(task["id"], url, "drive-1", "/MediaTemp/一念永恒")
    store.update_transfer(transfer["id"], discovered_files=files)
    for state in (
        TaskState.SEARCHING, TaskState.PENDING_TRANSFER, TaskState.TRANSFERRING,
    ):
        store.transition(task["id"], state, "transfer", "走到转存")
    store.fail(
        task["id"], "transfer", "file_not_matched", "未找到与本任务季集明确匹配的视频文件",
        True, TaskState.PENDING_SEARCH,
    )
    return task


def test_v59_corrects_the_season_of_packs_that_already_failed(tmp_path):
    """存量的失败任务把包里的季号补记回资源库，任务本身一个字不动。"""

    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    url = "https://115cdn.com/s/v59-eternal?password=1234"
    catalog.ingest(
        "pansou", "一念永恒 (2020) 更新至16集", url,
        source_key="pansou:v59", access_code="1234",
    )
    subscription = {
        "id": "sub-backfill", "tmdb_id": 107371, "kind": "tv",
        "title": "一念永恒", "season": 1, "aliases": "", "enabled": True,
    }
    # 标题不写季号，解析兜底记成第 1 季，第 1 季的订阅就认下了它。
    assert catalog.classify_for_subscription(subscription) == 0
    assert catalog.structured_search(107371, "tv", 1, 1)

    task = _failed_unmatched_task(connection, url, 1, [
        {"name": f"一念永恒.S03E{number:02d}.1080p.mp4", "id": f"f{number}"}
        for number in range(1, 17)
    ])
    with connection:
        connection.execute(
            "DELETE FROM schema_migration WHERE version = ?", (V59_VERSION,)
        )
        apply_v59(connection)

    origin = connection.execute(
        "SELECT structured_season, structured_episodes_json FROM resource_origin"
    ).fetchone()
    assert origin["structured_season"] == 3
    assert json.loads(origin["structured_episodes_json"]) == list(range(1, 17))
    assert {row["season"] for row in connection.execute(
        "SELECT DISTINCT season FROM resource_origin_coverage"
    ).fetchall()} == {3}
    # 更正在资源库界面上看得见。
    event = connection.execute(
        "SELECT kind, detail FROM resource_classification_event ORDER BY created_at DESC"
    ).fetchone()
    assert event["kind"] == "auto"
    assert "S03E01–E16" in event["detail"]
    # 覆盖既然改了，第 1 季就再也选不中它。
    catalog.classify_for_subscription(subscription)
    assert catalog.structured_search(107371, "tv", 1, 1) == []
    # 任务留在原地：重试只会把同一份 8.5 GB 的包再转一遍。
    after = connection.execute(
        "SELECT state, failure_code FROM pipeline_task WHERE id = ?", (task["id"],)
    ).fetchone()
    assert after["state"] == "failed"
    assert after["failure_code"] == "file_not_matched"


def test_v59_leaves_alone_the_packs_that_never_said_which_season(tmp_path):
    """平铺的分享一个季号都不写，就不该被凭空判成某一季。"""

    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    url = "https://115cdn.com/s/v59-flat?password=1234"
    catalog.ingest("pansou", "遮天 (2023) 更新至179集", url, source_key="pansou:v59-flat")
    _failed_unmatched_task(connection, url, 1, [
        {"name": "179 4K.mp4", "id": "f1"}, {"name": "180 4K.mp4", "id": "f2"},
    ])
    before = connection.execute(
        "SELECT structured_season FROM resource_origin"
    ).fetchone()["structured_season"]
    with connection:
        connection.execute(
            "DELETE FROM schema_migration WHERE version = ?", (V59_VERSION,)
        )
        apply_v59(connection)
    assert connection.execute(
        "SELECT structured_season FROM resource_origin"
    ).fetchone()["structured_season"] == before
    assert connection.execute(
        "SELECT COUNT(*) AS total FROM resource_classification_event"
    ).fetchone()["total"] == 0


def _eternal_subscription(identifier="sub-observed"):
    return {
        "id": identifier, "tmdb_id": 107371, "kind": "tv",
        "title": "一念永恒", "season": 1, "aliases": "", "enabled": True,
    }


def test_a_reingest_no_longer_wipes_what_the_files_said(tmp_path):
    """同一份分享再被发现一次，观测结论不能跟着标题解析一起被重置。

    生产现场：止血把《一念永恒 (2020) 更新至16集》更正成第 3 季，PanSou 隔天又
    发现同一个分享，``ingest`` 的 upsert 把 ``structured_season`` 整列按标题重写，
    第 3 季被碾回兜底的第 1 季，16 条任务把同一份 8.5 GB 又转了一遍。
    """

    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    url = "https://115cdn.com/s/observed-sticks?password=1234"
    catalog.ingest(
        "pansou", "一念永恒 (2020) 更新至16集", url,
        source_key="pansou:sticks", access_code="1234",
    )
    subscription = _eternal_subscription()
    assert catalog.classify_for_subscription(subscription) == 0

    assert catalog.record_observed_season(
        resource_share_hash(url), {3: list(range(1, 17))},
        "转存完成后，包里是第 3 季（S03E01–E16），本任务要第 1 季第 1 集",
    ) is True

    # 标题一个字都没变，解析照旧兜底到第 1 季——但观测压在它上面。
    catalog.ingest(
        "pansou", "一念永恒 (2020) 更新至16集", url,
        source_key="pansou:sticks", access_code="1234",
    )
    origin = connection.execute(
        """SELECT structured_season, observed_source, observed_coverage_json
             FROM resource_origin"""
    ).fetchone()
    assert origin["structured_season"] == 3
    assert origin["observed_source"] == "transfer_files"
    assert json.loads(origin["observed_coverage_json"]) == [
        {"season": 3, "episodes": list(range(1, 17))}
    ]
    assert {row["season"] for row in connection.execute(
        "SELECT DISTINCT season FROM resource_origin_coverage"
    ).fetchall()} == {3}
    catalog.classify_for_subscription(subscription)
    assert catalog.structured_search(107371, "tv", 1, 1) == []


def test_another_channel_posting_the_same_share_inherits_the_correction(tmp_path):
    """换个频道再发一次同一份分享，新 origin 不能带着错季号重新上岗。

    生产库里 ``tg:QukanMovie`` 就是这样加进来的：新 origin 天生带着标题解析的
    第 1 季，第 1 季的订阅立刻又认下了这份包。
    """

    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    url = "https://115cdn.com/s/observed-second-channel?password=1234"
    catalog.ingest(
        "pansou", "一念永恒 (2020) 更新至16集", url,
        source_key="pansou:chan-a", source_name="频道 A", access_code="1234",
    )
    assert catalog.record_observed_season(
        resource_share_hash(url), {3: list(range(1, 17))}, "包里是第 3 季",
    ) is True

    catalog.ingest(
        "pansou", "一念永恒 (2020) 更新至16集", url,
        source_key="pansou:chan-b", source_name="频道 B", access_code="1234",
    )
    seasons = [
        row["structured_season"] for row in connection.execute(
            "SELECT structured_season FROM resource_origin ORDER BY source_key"
        ).fetchall()
    ]
    assert seasons == [3, 3]
    assert {row["season"] for row in connection.execute(
        "SELECT DISTINCT season FROM resource_origin_coverage"
    ).fetchall()} == {3}
    assert catalog.classify_for_subscription(_eternal_subscription()) == 0


def test_a_mixed_pack_keeps_its_own_segments_when_a_transfer_disagrees(tmp_path):
    """带分段的混合包不压观测——观测的是整包，压上去就是替别人认领集号。"""

    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    url = "https://115.com/s/observed-mixed"
    catalog.ingest(
        "telegram", "灵笼S02E11+龙族S02E04+沧元图S02E65", url,
        source_key="tg:observed-mixed",
    )
    before = connection.execute(
        "SELECT structured_season, structured_works_json FROM resource_origin"
    ).fetchone()

    assert catalog.record_observed_season(
        resource_share_hash(url), {2: [4, 11, 65]}, "包里是第 2 季",
    ) is False

    after = connection.execute(
        "SELECT structured_season, structured_works_json FROM resource_origin"
    ).fetchone()
    assert after["structured_season"] == before["structured_season"]
    assert after["structured_works_json"] == before["structured_works_json"]


def test_the_same_correction_is_only_written_down_once(tmp_path):
    """一份包失败几条任务就报几次，同一句话记一次就够了。

    生产库里这句话攒了 32 行——两轮各 16 条任务，一字不差。
    """

    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    url = "https://115cdn.com/s/observed-once?password=1234"
    catalog.ingest(
        "pansou", "一念永恒 (2020) 更新至16集", url, source_key="pansou:once",
    )
    detail = "转存完成后，包里是第 3 季（S03E01–E16），本任务要第 1 季第 1 集"
    for _ in range(3):
        assert catalog.record_observed_season(
            resource_share_hash(url), {3: list(range(1, 17))}, detail,
        ) is True
    assert connection.execute(
        """SELECT COUNT(*) AS total FROM resource_classification_event
            WHERE detail = ?""", (detail,),
    ).fetchone()["total"] == 1


def test_an_observed_season_reaches_the_subscription_through_the_mapping(tmp_path):
    """包里写着 S03E01，对照说 S03 就是 TMDB S01 第 107 集起——两件事要连起来。

    标题只写「更新至16集」，季号得靠转存回来的文件名才说得清；说清之后还要过一遍
    发布组季号对照，订阅要的 TMDB 第 107 集才找得到源。
    """

    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    url = "https://115cdn.com/s/observed-alias?password=1234"
    catalog.ingest(
        "pansou", "一念永恒 (2020) 更新至16集", url,
        source_key="pansou:observed-alias", access_code="1234",
    )
    subscription = _eternal_subscription("sub-observed-alias")
    store = SeasonAliasStore(connection)
    store.record(107371, 3, {
        "candidate": AliasCandidate.plain(1, 106, 59, "剧集组第 3 段「质子篇」"),
        "state": "active", "reason": "日期逐条对上", "matches": [], "alternatives": [],
    }, applied_by="user")

    # 还没观测之前，这份包自称第 1 季，对照根本轮不到它头上。
    assert catalog.classify_for_subscription(subscription) == 0
    assert catalog.structured_search(107371, "tv", 1, 107) == []

    assert catalog.record_observed_season(
        resource_share_hash(url), {3: list(range(1, 17))}, "包里是第 3 季",
    ) is True
    assert catalog.classify_for_subscription(subscription) == 1
    assert catalog.structured_search(107371, "tv", 1, 107)
    assert catalog.structured_search(107371, "tv", 1, 122)
    assert catalog.structured_search(107371, "tv", 1, 1) == []

    # 再被发现一次也还在——这才是这次修的东西。
    catalog.ingest(
        "pansou", "一念永恒 (2020) 更新至16集", url,
        source_key="pansou:observed-alias", access_code="1234",
    )
    catalog.classify_for_subscription(subscription)
    assert catalog.structured_search(107371, "tv", 1, 107)


def test_v64_puts_back_the_correction_that_reingest_had_wiped(tmp_path):
    """v59 的更正被碾掉了，v64 直接从转存清单重算，这次存得住。

    那 16 条任务后来被重试过，``transfer_job_id`` 换成了新的空单，v59 那条
    「失败任务 join 转存单」的查询因此一条都找不到。v64 改成直接扫
    ``transfer_job`` 自己的清单。
    """

    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    url = "https://115cdn.com/s/v64-eternal?password=1234"
    catalog.ingest(
        "pansou", "一念永恒 (2020) 更新至16集", url,
        source_key="pansou:v64", access_code="1234",
    )
    subscription = _eternal_subscription("sub-backfill")
    assert catalog.classify_for_subscription(subscription) == 0
    task = _failed_unmatched_task(connection, url, 1, [
        {"name": f"一念永恒.S03E{number:02d}.1080p.mp4", "id": f"f{number}"}
        for number in range(1, 17)
    ])
    with connection:
        connection.execute(
            """UPDATE pipeline_task SET transfer_job_id = NULL,
                   failure_code = 'share_receive_rejected'"""
        )
        connection.execute(
            "DELETE FROM schema_migration WHERE version = ?", (V59_VERSION,)
        )
        apply_v59(connection)
    assert connection.execute(
        "SELECT structured_season FROM resource_origin"
    ).fetchone()["structured_season"] is None

    with connection:
        connection.execute(
            "DELETE FROM schema_migration WHERE version = ?", (V64_VERSION,)
        )
        apply_v64(connection)

    origin = connection.execute(
        "SELECT structured_season, observed_coverage_json FROM resource_origin"
    ).fetchone()
    assert origin["structured_season"] == 3
    assert json.loads(origin["observed_coverage_json"]) == [
        {"season": 3, "episodes": list(range(1, 17))}
    ]
    catalog.classify_for_subscription(subscription)
    assert catalog.structured_search(107371, "tv", 1, 1) == []
    # 任务留在原地：重试只会把同一份 8.5 GB 的包再转一遍。
    after = connection.execute(
        "SELECT state, failure_code FROM pipeline_task WHERE id = ?", (task["id"],)
    ).fetchone()
    assert after["state"] == "failed"
    assert after["failure_code"] == "share_receive_rejected"


def test_v64_leaves_alone_the_packs_whose_files_agree_with_the_title(tmp_path):
    """文件名和资源库记的是同一季，就什么都别动。

    生产库上 71 份有转存清单的分享里，只有一念永恒这一份对不上。
    """

    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    url = "https://115cdn.com/s/v64-agree?password=1234"
    catalog.ingest("pansou", "测试剧 S02E01-E03", url, source_key="pansou:v64-agree")
    _failed_unmatched_task(connection, url, 2, [
        {"name": f"测试剧.S02E{number:02d}.mp4", "id": f"f{number}"}
        for number in range(1, 4)
    ])
    with connection:
        connection.execute(
            "DELETE FROM schema_migration WHERE version = ?", (V64_VERSION,)
        )
        apply_v64(connection)
    origin = connection.execute(
        "SELECT structured_season, observed_coverage_json FROM resource_origin"
    ).fetchone()
    assert origin["structured_season"] == 2
    assert origin["observed_coverage_json"] is None
    assert connection.execute(
        "SELECT COUNT(*) AS total FROM resource_classification_event"
    ).fetchone()["total"] == 0


# 生产库里那条真的：简介第 240 个字符撞上了订阅名。
_LIFE_AFTER_LIFE = (
    "名称：人生复本 1-2季(2026)【更01集】【4K.HDR10+】【高码率】【内封简繁英】\n\n"
    "描述：在第二季中，Dessen 一家终于在一个看似安全的世界里安顿下来。"
    "而在另一条时间线上，一心想阻止自己的 Blair，"
    "Leighton 执着地追逐着创造完美世界的宏伟愿景。"
)


def test_a_plot_summary_that_names_another_show_does_not_bind_it(tmp_path):
    """整条 TG 原文不能替资源作证。

    《人生复本》的简介里有一句「执着地追逐着创造完美世界的宏伟愿景」，从前这就
    足以让它被绑到《完美世界》名下，还声明《完美世界》S02E01 有源可用。
    """

    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    catalog.ingest(
        "telegram", _LIFE_AFTER_LIFE, "https://115.com/s/dark-matter",
        source_key="tg:dark-matter",
    )
    perfect_world = {
        "id": "sub-perfect", "tmdb_id": 124003, "kind": "tv",
        "title": "完美世界", "season": 2, "aliases": "", "enabled": True,
    }
    assert catalog.classify_for_subscription(perfect_world) == 0
    assert catalog.structured_search(124003, "tv", 2, 1) == []


def test_a_resource_whose_own_name_matches_still_binds(tmp_path):
    """收紧的是「谁能作证」，不是「还认不认」——名字自己对得上的照旧绑得上。"""

    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    catalog.ingest(
        "telegram", "🐾 动漫｜仙逆 (2023) 更新至114集 4K【161.57GB】",
        "https://115.com/s/xianni", source_key="tg:xianni",
    )
    subscription = {
        "id": "sub-xianni", "tmdb_id": 223911, "kind": "tv",
        "title": "仙逆", "season": 1, "aliases": "", "enabled": True,
    }
    assert catalog.classify_for_subscription(subscription) == 0
    rid = connection.execute("SELECT id FROM resource_item").fetchone()[0]
    catalog.bind_resource_to_media(rid, tmdb_id=223911, media_kind="tv", title="仙逆", season=1, episodes=[114])
    assert catalog.structured_search(223911, "tv", 1, 114)


def test_v65_drops_the_binding_that_only_the_caption_supported(tmp_path):
    """存量的错绑要靠迁移清——分类只 upsert，不会自己把绑定收回去。"""

    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    resource_id, _ = catalog.ingest(
        "telegram", _LIFE_AFTER_LIFE, "https://115.com/s/v65-dark-matter",
        source_key="tg:v65-dark-matter",
    )
    media = catalog.ensure_media_for_subscription({
        "tmdb_id": 124003, "kind": "tv", "title": "完美世界",
    })
    # 老口径下建立的绑定：整条原文里撞上了「完美世界」才成立的。
    catalog._upsert_binding(
        resource_id, media["id"], "auto", 100, "subscription_match",
        {"matchedTitles": ["完美世界"], "structuredTitle": "人生复本 1-2季"},
        [(2, 1, "episode")],
    )
    # 人点过的那条不许碰，哪怕名字一样对不上。
    keeper = catalog.ensure_media_for_subscription({
        "tmdb_id": 999001, "kind": "tv", "title": "另一部剧",
    })
    catalog._upsert_binding(
        resource_id, keeper["id"], "confirmed", 100, "manual", {"manual": True},
        [(1, 1, "episode")],
    )
    assert connection.execute(
        "SELECT COUNT(*) AS n FROM resource_media_binding"
    ).fetchone()["n"] == 2

    with connection:
        connection.execute(
            "DELETE FROM schema_migration WHERE version = ?", (V65_VERSION,)
        )
        apply_v65(connection)

    remaining = connection.execute(
        """SELECT m.tmdb_id, b.match_state FROM resource_media_binding b
             JOIN catalog_media m ON m.id = b.media_id"""
    ).fetchall()
    assert [(r["tmdb_id"], r["match_state"]) for r in remaining] == [(999001, "confirmed")]
    assert connection.execute(
        """SELECT COUNT(*) AS n FROM resource_episode_coverage
            WHERE season = 2 AND episode = 1"""
    ).fetchone()["n"] == 0
    event = connection.execute(
        """SELECT resource_id, binding_id, detail FROM resource_classification_event
            WHERE detail LIKE '解除%'"""
    ).fetchone()
    assert event["resource_id"] == resource_id
    assert event["binding_id"] is None
    assert "完美世界" in event["detail"]


def test_v65_splits_the_pack_that_used_a_comma_between_shows(tmp_path):
    """逗号分隔的混合包，集号各归各家；凡人修仙传拿回自己的 EP150。"""

    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    title = "名称: 凡人修仙传 EP150，诡秘之主S01E03，云深不知梦S01E01-02｜均为高码版本"
    resource_id, origin_id = catalog.ingest(
        "telegram", title, "https://115.com/s/v65-comma", source_key="tg:v65-comma",
    )
    subscription = {
        "id": "sub-fanren", "tmdb_id": 106449, "kind": "tv",
        "title": "凡人修仙传", "season": 1, "aliases": "", "enabled": True,
    }
    # 老口径：整串当一部作品，别人的集号全记在凡人修仙传名下。
    with connection:
        connection.execute(
            """UPDATE resource_origin SET structured_works_json = NULL,
                   structured_title = '凡人修仙传 EP150,诡秘之主',
                   structured_season = 1, structured_episodes_json = '[1, 2, 3]'
                WHERE id = ?""", (origin_id,),
        )
        connection.execute(
            "DELETE FROM resource_origin_coverage WHERE origin_id = ?", (origin_id,)
        )
        connection.executemany(
            """INSERT INTO resource_origin_coverage
               (origin_id, season, episode, coverage_kind, created_at)
               VALUES (?, 1, ?, 'episode', ?)""",
            [(origin_id, episode, iso()) for episode in (1, 2, 3)],
        )
    catalog.classify_for_subscription(subscription)
    assert catalog.structured_search(106449, "tv", 1, 1)

    with connection:
        connection.execute(
            "DELETE FROM schema_migration WHERE version = ?", (V65_VERSION,)
        )
        apply_v65(connection)
    catalog.classify_for_subscription(subscription)

    assert catalog.structured_search(106449, "tv", 1, 1) == []
    assert catalog.structured_search(106449, "tv", 1, 2) == []
    assert catalog.structured_search(106449, "tv", 1, 3) == []
    assert catalog.structured_search(106449, "tv", 1, 150)
    works = json.loads(connection.execute(
        "SELECT structured_works_json FROM resource_origin WHERE id = ?", (origin_id,)
    ).fetchone()["structured_works_json"])
    assert [work["title"] for work in works][:3] == [
        "凡人修仙传", "诡秘之主", "云深不知梦",
    ]
    assert connection.execute(
        "SELECT id FROM resource_item WHERE id = ?", (resource_id,)
    ).fetchone() is not None


def test_an_applied_alias_lets_the_subscription_find_the_season_it_asked_for(tmp_path):
    """发布组的 S03E01 就是 TMDB 的 S01E107，翻译之后订阅才找得到源。

    这是 158 条 waiting_resource 的出口：它们等的是一份早就躺在库里的资源，
    只是双方用的不是一套编号。
    """

    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    url = "https://115cdn.com/s/alias-eternal?password=1234"
    catalog.ingest(
        "pansou", "一念永恒 S03E01-E16", url, source_key="pansou:alias", access_code="1234",
    )
    subscription = {
        "id": "sub-alias", "tmdb_id": 107371, "kind": "tv",
        "title": "一念永恒", "season": 1, "aliases": "", "enabled": True,
    }
    # 没有对照时，第 3 季的资源和第 1 季的订阅碰不到一起。
    assert catalog.classify_for_subscription(subscription) == 0
    assert catalog.structured_search(107371, "tv", 1, 107) == []
    assert catalog.unmapped_publisher_seasons(subscription) == [3]

    store = SeasonAliasStore(connection)
    store.record(107371, 3, {
        "candidate": AliasCandidate.plain(1, 106, 59, "剧集组第 3 段「质子篇」"),
        "state": "active", "reason": "日期逐条对上", "matches": [], "alternatives": [],
    }, applied_by="user")
    # 判得死就当场生效，没有「算出来了却翻不动」这一档。
    assert catalog.unmapped_publisher_seasons(subscription) == []
    assert catalog.classify_for_subscription(subscription) == 1
    assert catalog.structured_search(107371, "tv", 1, 107)
    assert catalog.structured_search(107371, "tv", 1, 122)
    # 出了这一段的集不该被认领：E16 是磨砺篇的，这份包里没有。
    assert catalog.structured_search(107371, "tv", 1, 16) == []
    assert {row["season"] for row in connection.execute(
        "SELECT DISTINCT season FROM resource_episode_coverage"
    ).fetchall()} == {1}
    reasons = json.loads(connection.execute(
        "SELECT evidence_json FROM resource_media_binding"
    ).fetchone()["evidence_json"])
    assert reasons["aliasedSeasons"] == [3]


def test_a_mapping_that_could_not_be_computed_still_counts_as_not_translated(tmp_path):
    """算不准的对照留在库里，可一条资源都翻不动——闸不能因为「算过了」就撤。

    ``unmapped_publisher_seasons`` 问的是「这一季**有没有** ``season_alias``
    行」，它是给探测排队用的：行一没就该重新排队，口径不能动。算不准的那一行
    照旧留着（否则每天白探一次 TMDB），于是它一算就是 ``[]``——而
    ``translate_groups`` 只认生效的那些，这一季的资源仍旧一条都翻不动。
    转存前那道闸读的必须是后一个判据。
    """

    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    catalog.ingest(
        "pansou", "沧元图 S02E01-E10",
        "https://115cdn.com/s/pending-alias?password=1234",
        source_key="pansou:pending", access_code="1234",
    )
    subscription = {
        "id": "sub-pending", "tmdb_id": 202020, "kind": "tv",
        "title": "沧元图", "season": 1, "aliases": "", "enabled": True,
    }
    assert catalog.declared_season_reach(subscription) == {2: 10}
    assert catalog.pending_publisher_seasons(subscription) == [2]
    assert catalog.pending_season_resource_count(subscription, [2]) == 1

    store = SeasonAliasStore(connection)
    decision = {
        "candidate": AliasCandidate.plain(1, 52, 54, "同族条目的日期对撞"),
        "state": "pending", "reason": "另一个方案也只差 3 天", "matches": [],
        "alternatives": [],
    }
    store.record(202020, 2, decision, applied_by="user")
    # 排队口径在这里就闭嘴了——有行就算已知。闸还举着，因为翻译确实没生效。
    assert catalog.unmapped_publisher_seasons(subscription) == [2]
    assert catalog.pending_publisher_seasons(subscription) == [2]

    store.record(202020, 2, {**decision, "state": "active", "reason": "日期逐条对上"}, applied_by="user")
    assert catalog.pending_publisher_seasons(subscription) == []
    # 条数只管数，「还没对上的是哪几季」由上面那个判据说了算——两处同源，不会
    # 出现「这里说有 10 条、那里说一条没有」。
    assert catalog.pending_season_resource_count(subscription, []) == 0


def test_the_ingest_writes_down_whether_the_season_was_a_guess(tmp_path):
    """兜底季号这件事要落到 ``resource_origin`` 上，转存前那道闸才读得到。"""

    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    catalog.ingest(
        "pansou", "一念永恒 更新至59集",
        "https://115cdn.com/s/guessed-season?password=1234",
        source_key="pansou:guessed", access_code="1234",
    )
    catalog.ingest(
        "pansou", "一念永恒 第三季 更59集",
        "https://115cdn.com/s/declared-season?password=1234",
        source_key="pansou:declared", access_code="1234",
    )
    rows = {
        str(row["title"]): int(row["season_guessed"]) for row in connection.execute(
            "SELECT title, season_guessed FROM resource_origin"
        ).fetchall()
    }
    assert rows == {"一念永恒 更新至59集": 1, "一念永恒 第三季 更59集": 0}


def test_the_evidence_for_an_alias_only_counts_this_show_s_own_segment(tmp_path):
    """混合包里别人的集号不能替这部剧作证。"""

    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    catalog.ingest(
        "telegram", "一念永恒S03E59+遮天119",
        "https://115.com/s/alias-mixed", source_key="tg:alias-mixed",
        published_at="2025-07-22T10:00:00",
    )
    subscription = {
        "id": "sub-alias-mixed", "tmdb_id": 107371, "kind": "tv",
        "title": "一念永恒", "season": 1, "aliases": "", "enabled": True,
    }
    evidence = catalog.alias_evidence(subscription, 3)
    assert [row["episodes"] for row in evidence] == [[59]]
    # 遮天那 119 集属于遮天，不属于一念永恒的第 3 季。
    assert catalog.declared_seasons(subscription) == {3: 1}


def test_the_evidence_label_stops_at_the_first_share_link(tmp_path):
    """证据要写进 season_alias 再渲染到页面上，原文里的分享链接不能跟过去。"""

    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    catalog.ingest(
        "telegram",
        "名称：一念永恒 S03E49\n\n描述：轰动皇城\n夸克：https://pan.quark.cn/s/abcdef\n"
        "百度：https://pan.baidu.com/s/1ISJ?pwd=Yu66",
        "https://115.com/s/alias-label", source_key="tg:alias-label",
        published_at="2025-05-13T10:00:00",
    )
    subscription = {
        "id": "sub-alias-label", "tmdb_id": 107371, "kind": "tv",
        "title": "一念永恒", "season": 1, "aliases": "", "enabled": True,
    }
    evidence = catalog.alias_evidence(subscription, 3)
    assert [row["title"] for row in evidence] == ["一念永恒 S03E49"]


def test_a_word_in_the_synopsis_does_not_make_a_show_testify_for_another(tmp_path):
    """《人生复本》的简介里提了一句「完美世界」，它就不能替《完美世界》作证。"""

    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    catalog.ingest(
        "telegram",
        "人生复本 S02E01\n\n描述：Leighton 执着地追逐着创造完美世界的宏伟愿景。",
        "https://115.com/s/alias-synopsis", source_key="tg:alias-synopsis",
        published_at="2026-09-03T10:00:00",
    )
    subscription = {
        "id": "sub-perfect-world", "tmdb_id": 124003, "kind": "tv",
        "title": "完美世界", "season": 1, "aliases": "", "enabled": True,
    }
    assert catalog.alias_evidence(subscription, 2) == []
    assert catalog.declared_seasons(subscription) == {}
    # 它自己那部剧照样作得了证。
    own = {
        "id": "sub-dark-matter", "tmdb_id": 999001, "kind": "tv",
        "title": "人生复本", "season": 1, "aliases": "", "enabled": True,
    }
    assert [row["episodes"] for row in catalog.alias_evidence(own, 2)] == [[1]]


def test_v62_drops_the_undecided_aliases_but_keeps_what_a_person_touched(tmp_path):
    """按老口径算的待确认对照重来，判定成立的和人点过的都留着。"""

    connection = database(tmp_path)
    aliases = SeasonAliasStore(connection)
    settled = {"candidate": AliasCandidate.plain(1, 106, 59, "质子篇"), "state": "active",
               "reason": "对上了", "alternatives": [], "matches": []}
    thin = {"candidate": AliasCandidate.plain(1, 283, 4, "柳暗花明"), "state": "pending",
            "reason": "只有 1 份资源能对上日期", "alternatives": [], "matches": []}
    aliases.record(107371, 3, settled, applied_by="user")
    aliases.record(124003, 2, thin, applied_by="user")
    aliases.record(229192, 2, thin, applied_by="user")
    aliases.reject(229192, 2)

    with connection:
        connection.execute(
            "DELETE FROM schema_migration WHERE version = ?", (V62_VERSION,)
        )
        apply_v62(connection)

    remaining = connection.execute(
        "SELECT tmdb_id, state FROM season_alias ORDER BY tmdb_id"
    ).fetchall()
    assert [(row["tmdb_id"], row["state"]) for row in remaining] == [
        (107371, "active"), (229192, "rejected"),
    ]


def test_an_evidence_label_keeps_a_plain_title_whole():
    """没有链接、也不算长的标题原样留着，别把能认人的信息也砍掉。"""

    assert evidence_label("一念永恒S03E59+遮天119") == "一念永恒S03E59+遮天119"
    assert evidence_label(None) == ""
    assert evidence_label("名称: 遮天 EP121+紫川S02E04") == "遮天 EP121+紫川S02E04"


def test_v61_scrubs_the_share_links_already_written_into_the_evidence(tmp_path):
    """v60 之后写下的那几行证据，链接得跟着一起收窄。"""

    connection = database(tmp_path)
    aliases = SeasonAliasStore(connection)
    aliases.record(107371, 3, {
        "candidate": AliasCandidate.plain(1, 106, 59, "剧集组第 3 段"),
        "state": "active",
        "reason": "对上了",
        "alternatives": [],
        "matches": [
            {"title": "名称：一念永恒 S03E49\n\n夸克：https://pan.quark.cn/s/abcdef",
             "publisherEpisode": 49, "days": 1},
            {"title": "一念永恒S03E59+遮天119", "publisherEpisode": 59, "days": 1},
        ],
    }, applied_by="user")
    before = connection.execute("SELECT applied_at FROM season_alias").fetchone()
    with connection:
        connection.execute(
            "DELETE FROM schema_migration WHERE version = ?", (V61_VERSION,)
        )
        apply_v61(connection)

    evidence = json.loads(connection.execute(
        "SELECT evidence_json FROM season_alias"
    ).fetchone()["evidence_json"])
    assert [match["title"] for match in evidence["matches"]] == [
        "一念永恒 S03E49", "一念永恒S03E59+遮天119",
    ]
    # 判定本身一个字不动，生效时间也不动。
    row = connection.execute(
        "SELECT state, episode_offset, applied_at FROM season_alias"
    ).fetchone()
    assert (row["state"], row["episode_offset"]) == ("active", 106)
    assert row["applied_at"] == before["applied_at"] is not None


def test_an_episode_number_past_the_end_of_the_tmdb_season_asks_for_a_mapping(tmp_path):
    """发布组写着 S01E20，TMDB 第 1 季只有 15 集——也是两套编号并存。

    这一档不占「季号超出季数」那个特征：季号写的就是 1。发现它靠的是集号
    ——发布组把整部剧当第一季，集号一路连续排了下去。
    """

    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    with connection:
        for season, count in ((1, 15), (2, 15)):
            for number in range(1, count + 1):
                connection.execute(
                    """INSERT INTO tmdb_episode_cache
                       (tmdb_id, season, episode, title, air_date, aired, fetched_at)
                       VALUES (259231, ?, ?, '', '2025-01-01', 1, '2026-09-06')""",
                    (season, number),
                )
    subscription = {
        "id": "sub-absolute", "tmdb_id": 259231, "kind": "tv",
        "title": "斩神之凡尘神域", "season": 1, "aliases": "", "enabled": True,
    }
    catalog.ingest(
        "pansou", "斩神之凡尘神域 S01E12", "https://115cdn.com/s/zhanshen-12",
        source_key="pansou:zhanshen-12",
    )
    # 还没越界：第 12 集在 TMDB 第 1 季里真的存在，没什么可翻译的。
    assert catalog.declared_season_reach(subscription) == {1: 12}
    assert catalog.unmapped_publisher_seasons(subscription) == []

    catalog.ingest(
        "pansou", "斩神之凡尘神域 S01E20", "https://115cdn.com/s/zhanshen-20",
        source_key="pansou:zhanshen-20",
    )
    assert catalog.declared_season_reach(subscription) == {1: 20}
    assert catalog.tmdb_season_lengths(259231) == {1: 15, 2: 15}
    assert catalog.unmapped_publisher_seasons(subscription) == [1]


def test_a_publisher_season_that_spans_two_tmdb_seasons_splits_the_coverage(tmp_path):
    """一份 S01E14–E17 的包，翻完之后一半算第 1 季、一半算第 2 季。"""

    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    catalog.ingest(
        "pansou", "斩神之凡尘神域 S01E14-E17", "https://115cdn.com/s/zhanshen-pack",
        source_key="pansou:zhanshen-pack",
    )
    subscription = {
        "id": "sub-split", "tmdb_id": 259231, "kind": "tv",
        "title": "斩神之凡尘神域", "season": 2, "aliases": "", "enabled": True,
    }
    store = SeasonAliasStore(connection)
    store.record(259231, 1, {
        "candidate": AliasCandidate(
            (AliasSegment(1, 15, 1, 0), AliasSegment(16, 15, 2, -15)),
            "集号是全剧连续编号",
        ),
        "state": "active", "reason": "日期逐条对上", "matches": [], "alternatives": [],
    }, applied_by="user")

    assert catalog.classify_for_subscription(subscription) == 1
    assert catalog.structured_search(259231, "tv", 2, 1)
    assert catalog.structured_search(259231, "tv", 2, 2)
    # E17 之后这份包里就没有了，别替第 3 集打包票。
    assert catalog.structured_search(259231, "tv", 2, 3) == []
    assert sorted(
        (row["season"], row["episode"]) for row in connection.execute(
            "SELECT season, episode FROM resource_episode_coverage"
        ).fetchall()
    ) == [(2, 1), (2, 2)]

    # 另外半截归第 1 季的订阅——同一份包，两边各拿各的。
    assert catalog.classify_for_subscription({
        **subscription, "id": "sub-split-s1", "season": 1,
    }) == 1
    assert catalog.structured_search(259231, "tv", 1, 14)
    assert catalog.structured_search(259231, "tv", 1, 15)
    assert catalog.structured_search(259231, "tv", 1, 13) == []


def _perfect_world(catalog):
    """《完美世界》和它那条重剪版《完美世界合集篇》，各发一份资源。"""

    catalog.ingest(
        "telegram", "完美世界 S01E01-E12 1080p",
        "https://115.com/s/perfect-main", source_key="tg:perfect-main",
    )
    # 重剪版自己也从第 1 集数起，季号拦不住它——只有名字能。
    catalog.ingest(
        "telegram", "完美世界合集篇 S01E01-E06 1080p",
        "https://115.com/s/perfect-omnibus", source_key="tg:perfect-omnibus",
    )
    return {
        "id": "sub-perfect", "tmdb_id": 124003, "kind": "tv", "title": "完美世界",
        "original_title": "Perfect World", "season": 1, "aliases": "", "enabled": True,
    }


def test_a_known_sibling_entry_does_not_get_absorbed_into_the_subscription(tmp_path):
    """「完美世界合集篇」是重剪版，它的集号不该记成正片的。

    ``_title_matches`` 是子串匹配，名单是空的时候两份资源都绑得上。名单一填，
    更具体的那个名字说明标题写的是兄弟那一条，默认不绑。
    """

    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    subscription = _perfect_world(catalog)
    assert catalog.classify_for_subscription(subscription) == 2

    SiblingStore(connection).upsert_many(124003, [
        {"sibling_tmdb_id": 292312, "title": "完美世界合集篇", "marker": "合集篇"},
    ])
    assert catalog.classify_for_subscription(subscription) == 1
    omnibus = connection.execute(
        "SELECT id FROM resource_item WHERE share_hash = ?",
        (resource_share_hash("https://115.com/s/perfect-omnibus"),),
    ).fetchone()["id"]
    detail = catalog.resource_detail(omnibus)
    assert any(
        "同族条目《完美世界合集篇》(292312)" in event["detail"]
        for event in detail["classificationEvents"]
    )

    # 人说这一条也算，就照绑。
    SiblingStore(connection).set_state(124003, 292312, "allowed")
    assert catalog.classify_for_subscription(subscription) == 2


def test_a_same_named_duplicate_entry_never_blocks_the_subscription_itself(tmp_path):
    """331477 的名字和订阅一模一样，拿它当判别器等于把订阅自己封死。"""

    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    catalog.ingest(
        "telegram", "一念永恒 S01E01-E12", "https://115.com/s/eternal-dup",
        source_key="tg:eternal-dup",
    )
    subscription = {
        "id": "sub-eternal", "tmdb_id": 107371, "kind": "tv", "title": "一念永恒",
        "original_title": None, "season": 1, "aliases": "", "enabled": True,
    }
    SiblingStore(connection).upsert_many(107371, [
        {"sibling_tmdb_id": 331477, "title": "一念永恒", "state": "duplicate"},
    ])
    assert catalog.classify_for_subscription(subscription) == 1


def test_the_sibling_list_leaves_ordinary_titles_exactly_where_they_were(tmp_path):
    """名单里的名字要整个出现在标题里才算数——别的写法一条都不能少绑。"""

    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    for index, title in enumerate((
        "动漫|仙逆",
        "Renegade Immortal - 仙逆 Xian Ni - 151",
        "仙逆 第151集",
    )):
        catalog.ingest(
            "telegram", title, f"https://115.com/s/xianni-{index}",
            source_key=f"tg:xianni-{index}",
        )
    subscription = {
        "id": "sub-xianni", "tmdb_id": 223911, "kind": "tv", "title": "仙逆",
        "original_title": None, "season": 1, "aliases": "", "enabled": True,
    }
    before = catalog.classify_for_subscription(subscription)
    SiblingStore(connection).upsert_many(223911, [
        {"sibling_tmdb_id": 292307, "title": "仙逆合集篇", "marker": "合集篇"},
    ])
    assert catalog.classify_for_subscription(subscription) == before


def test_a_sibling_release_never_gets_to_vouch_for_the_season_alias(tmp_path):
    """重剪版的发布日期和正片的播出日期差着十万八千里，混进证据就把评分带偏。"""

    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    subscription = _perfect_world(catalog)
    SiblingStore(connection).upsert_many(124003, [
        {"sibling_tmdb_id": 292312, "title": "完美世界合集篇", "marker": "合集篇"},
    ])
    titles = [row["title"] for row in catalog._alias_sources(subscription)]
    assert titles and all("合集篇" not in title for title in titles)


def test_v68_only_marks_the_guessed_seasons_and_writes_nothing_else(tmp_path):
    """回填是一次纯本地重读：只写 ``season_guessed`` 这一列，别的逐行未变。

    v64 的教训就在这儿——迁移顺手改了别的列，事后分不出哪一笔是谁写的。这条
    把整张 ``resource_origin`` 前后逐字段比一遍，允许变的只有那一列。
    """

    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    # 「更 N 集」不写季号，解析兜底当成第 1 季——8.5 GB 那份包正是这个形状。
    catalog.ingest(
        "pansou", "一念永恒 (2020) 更新至16集",
        "https://115cdn.com/s/v68-guessed?password=1234",
        source_key="pansou:v68-guessed", access_code="1234",
    )
    # 标题自己写着季号的，一个都不许标。
    catalog.ingest(
        "pansou", "测试剧 S02E01-E03", "https://115cdn.com/s/v68-explicit",
        source_key="pansou:v68-explicit",
    )
    catalog.ingest(
        "pansou", "沧元图 第二季 更65集", "https://115cdn.com/s/v68-chinese",
        source_key="pansou:v68-chinese",
    )

    def snapshot():
        return {
            row["source_key"]: dict(row)
            for row in connection.execute(
                "SELECT * FROM resource_origin ORDER BY source_key"
            )
        }

    before = snapshot()
    assert before["pansou:v68-guessed"]["season_guessed"] == 1

    with connection:
        connection.execute("ALTER TABLE resource_origin DROP COLUMN season_guessed")
        connection.execute(
            "DELETE FROM schema_migration WHERE version = ?", (V68_VERSION,)
        )
        apply_v68(connection)

    after = snapshot()
    assert {key: row["season_guessed"] for key, row in after.items()} == {
        "pansou:v68-guessed": 0,
        "pansou:v68-explicit": 0,
        "pansou:v68-chinese": 0,
    }
    for key, row in after.items():
        assert {name: value for name, value in row.items() if name != "season_guessed"} \
            == {name: value for name, value in before[key].items()
                if name != "season_guessed"}, key
    # 覆盖行和分类事件都不是这条迁移的事。
    assert connection.execute(
        "SELECT COUNT(*) AS total FROM resource_classification_event"
    ).fetchone()["total"] == 0


def test_search_keeps_all_fts_matches_before_sorting_filtering_and_paging(tmp_path):
    from datetime import timedelta, timezone
    connection = database(tmp_path)
    catalog = ResourceCatalog(connection)
    latest = None
    for index in range(2001):
        latest, _ = catalog.ingest('telegram', 'reviewneedle S01E01', f'https://115.com/s/search{index}',
            source_key=f'search:{index}', published_at=(datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=index)).isoformat())
    page = catalog.list_resources(query='reviewneedle', sort='latest_published', limit=100)
    assert page['total'] == 2001
    assert page['items'][0]['id'] == latest
    found = {item['id'] for item in page['items']}
    while page['nextCursor']:
        page = catalog.list_resources(query='reviewneedle', sort='latest_published', limit=100, cursor=page['nextCursor'])
        found.update(item['id'] for item in page['items'])
    assert len(found) == 2001
    connection.close()


def test_preferred_source_is_only_a_tie_breaker_and_survives_candidate_storage(tmp_path):
    connection = database(tmp_path)
    catalog, store = ResourceCatalog(connection), PipelineStore(connection)
    sub = {"id": "sub-rank", "tmdb_id": 9751, "kind": "movie", "title": "电影选源测试"}
    SubscriptionRepo(connection).add(sub)
    for provider, quality, token in (("telegram", "4K", "best"), ("telegram", "1080p", "plain"), ("rss", "1080p", "preferred")):
        catalog.ingest(provider, f"电影选源测试 {quality}", f"https://115.com/s/{token}", source_key=token)
    catalog.classify_for_subscription(sub)
    task, _ = store.create_task(sub, 0, 0)
    ranked = catalog.structured_search(9751, "movie", 0, 0, preferred_source="rss")
    assert [url.rsplit("/", 1)[-1] for url in (row["url"] for row in ranked)] == ["best", "preferred", "plain"]
    saved = store.replace_candidates(task["id"], ranked)
    assert [row["url"] for row in saved] == [row["url"] for row in ranked]
    assert not any(row.get("source_preferred") for row in saved)
    assert connection.execute("SELECT COUNT(*) FROM transfer_job").fetchone()[0] == 0
