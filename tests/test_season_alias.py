"""发布组季号 → TMDB 坐标：候选从哪来，判据是什么，翻译怎么用。"""

import json
import sqlite3
from datetime import date, timedelta

from alias_fixtures import record_evidence

from app.db import Database
from app.migrations.v66_tmdb_siblings import (
    VERSION as V66_VERSION,
    apply as apply_v66,
)
from app.migrations.v67_tmdb_sibling_artwork import (
    VERSION as V67_VERSION,
    apply as apply_v67,
)
from app.services.season_alias import (
    AliasCandidate,
    AliasSegment,
    counts_the_same_episodes,
    SeasonAliasStore,
    SiblingStore,
    alias_basis,
    alias_same_as,
    candidate_offsets,
    choose_group,
    decide,
    group_candidate,
    score_candidates,
    sibling_candidates,
    sibling_relation,
    sibling_season_candidates,
    sibling_seasons,
    seasons_json,
    translate,
    translate_groups,
    untranslate,
)


def database(tmp_path):
    connection = sqlite3.connect(tmp_path / "alias.sqlite", check_same_thread=False)
    connection.row_factory = sqlite3.Row
    Database.run_migrations(connection)
    return connection


def alias_rows(*segments):
    """把 ``AliasSegment`` 摆成 ``applied_map`` 那个形状，翻译三个函数都吃它。"""

    return [
        {
            "publisher_episode_from": segment.publisher_from,
            "episode_span": segment.episode_span,
            "tmdb_season": segment.tmdb_season,
            "episode_offset": segment.episode_offset,
        }
        for segment in segments
    ]


# 一念永恒 TMDB 只有一季 200 集，「分季（Seasons）」这一组把它切成四段。
ETERNAL_GROUPS = [
    {"order": 1, "name": "磨砺篇", "episodes": [
        {"season": 1, "episode": number} for number in range(1, 53)
    ]},
    {"order": 2, "name": "传承篇", "episodes": [
        {"season": 1, "episode": number} for number in range(53, 107)
    ]},
    {"order": 3, "name": "质子篇", "episodes": [
        {"season": 1, "episode": number} for number in range(107, 166)
    ]},
    {"order": 4, "name": "最终篇", "episodes": [
        {"season": 1, "episode": number} for number in range(166, 201)
    ]},
]

def _offsets(candidates):
    return [item.segments[0].episode_offset for item in candidates]


def _air_dates():
    """E107 排在 2024-09-10，之后每周一集——够把四个候选拉开好几年。"""

    from datetime import date, timedelta

    start = date(2024, 9, 10)
    return {
        (1, number): (start + timedelta(days=7 * (number - 107))).isoformat()
        for number in range(1, 201)
    }


def test_the_candidate_offsets_come_from_the_episode_groups():
    """每一段的首集减一就是偏移，外加一个「季标签只是装饰」。"""

    candidates = candidate_offsets(ETERNAL_GROUPS, 3)
    assert _offsets(candidates) == [0, 52, 106, 165]
    # 段序号和资源里写的季号对得上时说一句，但它不是判据——日期才是。
    assert "段序号与资源里的季号一致" in candidates[2].label
    assert candidates[2].segments[0].episode_span == 59


def test_an_empty_episode_group_contributes_nothing():
    """沧元图有两组集数为 0。空组给不出首集，也就给不出候选。"""

    assert candidate_offsets([{"order": 1, "name": "人物篇", "episodes": []}], 2) == [
        AliasCandidate.plain(1, 0, None, "季标签只是装饰，集号直接就是 TMDB 集号"),
    ]


def test_a_multi_season_show_gets_a_continuous_numbering_candidate():
    """TMDB 分了好几季时多一个候选：集号是全剧连续编号，顺着各季长度排下来。"""

    candidates = candidate_offsets([], 1, [(1, 15), (2, 15), (3, 12)])
    absolute = candidates[1]
    assert absolute.segments == (
        AliasSegment(1, 15, 1, 0),
        AliasSegment(16, 15, 2, -15),
        AliasSegment(31, 12, 3, -30),
    )
    assert absolute.to_tmdb(1) == (1, 1)
    assert absolute.to_tmdb(15) == (1, 15)
    assert absolute.to_tmdb(16) == (2, 1)
    assert absolute.to_tmdb(42) == (3, 12)
    # 排完就没了：第 43 集不在这部剧里，硬翻会指到别人身上。
    assert absolute.to_tmdb(43) is None


def test_a_single_season_show_has_no_continuous_numbering_candidate():
    """只有一季的剧，「连续编号」和「偏移 0」是同一件事，不必多一个候选。"""

    assert candidate_offsets([], 1, [(1, 200)]) == [
        AliasCandidate.plain(1, 0, None, "季标签只是装饰，集号直接就是 TMDB 集号"),
    ]


def test_the_dates_pick_the_offset_that_lines_up():
    """一念永恒：三份资源的发布日期把偏移 +106 挑了出来。"""

    air_dates = _air_dates()
    evidence = [
        {"title": "一念永恒 (2020) 更新至16集", "published_at": "2024-12-24T10:00:00",
         "episodes": list(range(1, 17))},
        {"title": "一念永恒 S03E49.4K", "published_at": "2025-08-19T10:00:00",
         "episodes": [49]},
        {"title": "一念永恒S03E59+遮天119", "published_at": "2025-10-28T10:00:00",
         "episodes": [59]},
    ]
    decision = decide(
        score_candidates(candidate_offsets(ETERNAL_GROUPS, 3), evidence, air_dates)
    )
    assert decision is not None
    assert decision["state"] == "active"
    assert decision["candidate"].segments == (AliasSegment(1, 59, 1, 106),)
    assert [match["tmdbEpisode"] for match in decision["matches"]] == [122, 155, 165]
    assert all(match["days"] <= 7 for match in decision["matches"])


def test_the_dates_pick_continuous_numbering_over_a_season_label():
    """发布组写 S01E20，而 TMDB 第 1 季只有 15 集——那是全剧连续编号。"""

    from datetime import date, timedelta

    start = date(2025, 1, 1)
    air_dates = {}
    for season, count, base in ((1, 15, 0), (2, 15, 15)):
        for number in range(1, count + 1):
            air_dates[(season, number)] = (
                start + timedelta(days=7 * (base + number - 1))
            ).isoformat()
    evidence = [
        {"title": "斩神S01E18", "published_at": air_dates[(2, 3)], "episodes": [18]},
        {"title": "斩神S01E22", "published_at": air_dates[(2, 7)], "episodes": [22]},
    ]
    decision = decide(
        score_candidates(
            candidate_offsets([], 1, [(1, 15), (2, 15)]), evidence, air_dates,
        )
    )
    assert decision is not None
    assert decision["state"] == "active"
    assert decision["candidate"].segments == (
        AliasSegment(1, 15, 1, 0), AliasSegment(16, 15, 2, -15),
    )
    assert [match["tmdbSeason"] for match in decision["matches"]] == [2, 2]
    assert [match["tmdbEpisode"] for match in decision["matches"]] == [3, 7]


def test_a_season_label_that_is_only_decoration_scores_offset_zero():
    """沧元图写着 S02E63，TMDB 上就是第 63 集——偏移 0 也要能被选中。"""

    from datetime import date, timedelta

    start = date(2025, 1, 1)
    air_dates = {
        (1, number): (start + timedelta(days=7 * (number - 1))).isoformat()
        for number in range(1, 102)
    }
    groups = [
        {"order": 1, "name": "第一季", "episodes": [
            {"season": 1, "episode": number} for number in range(1, 31)
        ]},
        {"order": 2, "name": "第二季", "episodes": [
            {"season": 1, "episode": number} for number in range(31, 67)
        ]},
    ]
    evidence = [
        {"title": "沧元图S02E63", "published_at": air_dates[(1, 63)], "episodes": [63]},
        {"title": "沧元图S02E65", "published_at": air_dates[(1, 65)], "episodes": [65]},
    ]
    decision = decide(score_candidates(candidate_offsets(groups, 2), evidence, air_dates))
    assert decision is not None
    assert decision["state"] == "active"
    assert decision["candidate"].segments == (AliasSegment(1, None, 1, 0),)


def test_one_lonely_resource_is_not_enough_to_judge():
    """只有一条证据时摆出来等人看，别替人猜。"""

    evidence = [{
        "title": "一念永恒 S03E49.4K", "published_at": "2025-08-19T10:00:00",
        "episodes": [49],
    }]
    decision = decide(
        score_candidates(candidate_offsets(ETERNAL_GROUPS, 3), evidence, _air_dates())
    )
    assert decision is not None
    assert decision["state"] == "pending"
    assert "不足以判定" in decision["reason"]


def test_two_offsets_that_both_fit_are_left_to_a_person():
    """两个候选都落在一个月内就分不开——分不开就不判。"""

    from datetime import date, timedelta

    start = date(2025, 1, 1)
    air_dates = {
        (1, number): (start + timedelta(days=1 * (number - 1))).isoformat()
        for number in range(1, 60)
    }
    groups = [
        {"order": 1, "name": "上", "episodes": [
            {"season": 1, "episode": number} for number in range(1, 11)
        ]},
        {"order": 2, "name": "下", "episodes": [
            {"season": 1, "episode": number} for number in range(11, 21)
        ]},
    ]
    evidence = [
        {"title": "某剧S02E05", "published_at": air_dates[(1, 15)], "episodes": [5]},
        {"title": "某剧S02E06", "published_at": air_dates[(1, 16)], "episodes": [6]},
    ]
    decision = decide(score_candidates(candidate_offsets(groups, 2), evidence, air_dates))
    assert decision is not None
    assert decision["state"] == "pending"
    assert "两个都说得通" in decision["reason"]


def test_an_episode_past_the_end_of_a_segment_is_not_translated():
    """S03E60 已经出了质子篇的范围，硬翻会指到别人身上。"""

    aliases = {3: alias_rows(AliasSegment(1, 59, 1, 106))}
    assert translate(aliases, 3, 1) == (1, 107)
    assert translate(aliases, 3, 59) == (1, 165)
    assert translate(aliases, 3, 60) is None
    assert translate(aliases, 2, 1) is None


def test_one_publisher_season_can_land_in_several_tmdb_seasons():
    """S01E20 落在 TMDB 第 2 季：一个发布组季号分几段，各归各的季。"""

    aliases = {1: alias_rows(AliasSegment(1, 15, 1, 0), AliasSegment(16, 15, 2, -15))}
    assert translate(aliases, 1, 7) == (1, 7)
    assert translate(aliases, 1, 15) == (1, 15)
    assert translate(aliases, 1, 16) == (2, 1)
    assert translate(aliases, 1, 30) == (2, 15)
    assert translate(aliases, 1, 31) is None
    assert untranslate(aliases, 2, 1) == [(1, 16)]
    assert untranslate(aliases, 1, 7) == [(1, 7)]

    translated = translate_groups(
        [{"season": 1, "episodes": [14, 15, 16, 17], "coverageKind": "episode"}], aliases
    )
    assert sorted(
        (group["season"], tuple(group["episodes"])) for group in translated
    ) == [(1, (14, 15)), (2, (1, 2))]


def test_the_translation_reads_both_ways():
    """选文件时反着用一次：任务要 S01E107，包里写的是 S03E01。"""

    aliases = {3: alias_rows(AliasSegment(1, 59, 1, 106))}
    assert untranslate(aliases, 1, 107) == [(3, 1)]
    assert untranslate(aliases, 1, 165) == [(3, 59)]
    # 出了这一段就不认领——第 106 集是传承篇的，不是质子篇的。
    assert untranslate(aliases, 1, 106) == []
    assert untranslate(aliases, 2, 107) == []


def test_a_whole_season_pack_does_not_claim_the_episodes_it_never_held():
    """发布组的「第 3 季整季」只是 TMDB 第 1 季里的 59 集，不是全部 200 集。"""

    aliases = {3: alias_rows(AliasSegment(1, 59, 1, 106))}
    translated = translate_groups(
        [{"season": 3, "episodes": [], "coverageKind": "season_pack"}], aliases
    )
    assert len(translated) == 1
    assert translated[0]["season"] == 1
    assert translated[0]["episodes"] == list(range(107, 166))
    assert translated[0]["coverageKind"] == "episode"
    # 不知道这一段有多少集时宁可少认：整条丢掉，不虚报。
    assert translate_groups(
        [{"season": 3, "episodes": [], "coverageKind": "season_pack"}],
        {3: alias_rows(AliasSegment(1, None, 1, 106))},
    ) == []


def test_a_season_number_without_episodes_is_not_a_whole_season():
    """只读出季号不等于「这一季都在」——2026-09-11 拿它打过一次包票。

    那条资源是 ``[GM-Team][国漫][一念永恒 第4季][…][2026][08][…]``，一集而已。
    集号当时没被读出来，覆盖成了空，翻译时被摊成第 4 季的 166–195，于是 E175
    的任务照着它转存，回来只有一个 08。
    """

    aliases = {4: alias_rows(AliasSegment(1, 30, 1, 165))}
    assert translate_groups(
        [{"season": 4, "episodes": [], "coverageKind": "season"}], aliases
    ) == []
    # 同一份别名，标题真写了「全 30 集」的整季包照旧摊平。
    assert translate_groups(
        [{"season": 4, "episodes": [], "coverageKind": "season_pack"}], aliases
    )[0]["episodes"] == list(range(166, 196))
    # 集号读出来了就只认那一集。
    single = translate_groups(
        [{"season": 4, "episodes": [8], "coverageKind": "episode"}], aliases
    )
    assert single[0]["episodes"] == [173]


def test_a_season_with_no_alias_passes_through_untouched():
    """翻译不了就保持现状，全程零回归。"""

    groups = [{"season": 2, "episodes": [4], "coverageKind": "episode"}]
    assert translate_groups(groups, {}) == groups
    assert translate_groups(groups, {3: alias_rows(AliasSegment(1, 59, 1, 106))}) == groups


def test_a_judgement_that_holds_up_takes_effect_on_the_spot(tmp_path):
    """判得死就当场生效，不再等第二次点击。"""

    connection = database(tmp_path)
    store = SeasonAliasStore(connection)
    rows = record_evidence(store, 107371, 3, {
        "candidate": AliasCandidate.plain(1, 106, 59, "剧集组第 3 段「质子篇」"),
        "state": "active",
        "reason": "发布日期与播出日期逐条对上",
        "matches": [{"days": 2}],
        "alternatives": [],
    })
    assert [row["state"] for row in rows] == ["active"]
    assert rows[0]["applied_at"] is not None
    assert rows[0]["applied_by"] == "auto"
    assert store.applied_map(107371)[3][0]["episode_offset"] == 106


def test_a_judgement_that_does_not_hold_up_takes_the_coverage_back(tmp_path):
    """算不准就是映射失败：两列都空，连上一轮自动生效的覆盖也一起撤回。"""

    connection = database(tmp_path)
    store = SeasonAliasStore(connection)
    decision = {
        "candidate": AliasCandidate.plain(1, 106, 59, "剧集组第 3 段「质子篇」"),
        "state": "active",
        "reason": "发布日期与播出日期逐条对上",
        "matches": [{"days": 2}],
        "alternatives": [],
    }
    record_evidence(store, 107371, 3, decision)
    rows = record_evidence(store, 107371, 3, {
        **decision, "state": "pending", "reason": "另一个方案也只差 3 天",
    })
    assert rows[0]["applied_at"] is None
    assert rows[0]["applied_by"] is None
    assert store.applied_map(107371) == {}


def test_a_machine_judgement_gives_way_to_new_evidence(tmp_path):
    """自动判的能被重判刷新——否则「重新映射」在最需要它的时候失灵。"""

    connection = database(tmp_path)
    store = SeasonAliasStore(connection)
    decision = {
        "candidate": AliasCandidate.plain(1, 106, 59, "剧集组第 3 段「质子篇」"),
        "state": "active", "reason": "对上了", "matches": [], "alternatives": [],
    }
    record_evidence(store, 107371, 3, decision)
    record_evidence(store, 107371, 3, {
        **decision, "candidate": AliasCandidate.plain(1, 52, 59, "改判成第 2 段"),
    })
    assert store.applied_map(107371)[3][0]["episode_offset"] == 52


def test_what_a_person_settled_is_not_overwritten_by_the_next_probe(tmp_path):
    """人指的出处、人的否决，自动判定都盖不掉——人说了算。"""

    connection = database(tmp_path)
    store = SeasonAliasStore(connection)
    decision = {
        "candidate": AliasCandidate.plain(1, 106, 59, "剧集组第 3 段「质子篇」"),
        "state": "active",
        "reason": "发布日期与播出日期逐条对上",
        "matches": [{"days": 2}],
        "alternatives": [],
    }
    rows = record_evidence(store, 107371, 3, decision, applied_by="user")
    assert rows[0]["applied_by"] == "user"
    assert store.applied_map(107371)[3][0]["episode_offset"] == 106

    # 换个偏移再判一次，人指的那条纹丝不动。
    record_evidence(store, 107371, 3, {**decision, "candidate": AliasCandidate.plain(1, 0, None, "别的")})
    assert store.applied_map(107371)[3][0]["episode_offset"] == 106

    store.reject(107371, 3)
    assert store.applied_map(107371) == {}
    record_evidence(store, 107371, 3, decision)
    assert store.list_for(107371)[0]["state"] == "rejected"


def test_a_person_mapping_again_only_yields_to_their_decisions_on_other_entries(tmp_path):
    """人点「映射到订阅 / 重新映射」：机器判的、这个条目自己被否决过的都推得翻，
    只让着人对别的条目做过的决定。"""

    connection = database(tmp_path)
    store = SeasonAliasStore(connection)
    base = {"state": "active", "reason": "人工指定", "matches": [], "alternatives": []}
    group = AliasCandidate.plain(1, 100, 59, "规律算的，落点和人要的不一样")
    sibling = AliasCandidate.plain(1, 106, 59, "同族条目《一念永恒》(331477)", 331477)
    other = AliasCandidate.plain(1, 100, 59, "同族条目《一念永恒》(261597)", 261597)

    # 生产上《一念永恒》S03 就是这样卡住的：机器先判给了本订阅，人再按 331477 映射。
    # （落点一样的不算推翻，见下一条测试；这里机器判的落点不同。）
    record_evidence(store, 107371, 3, {**base, "candidate": group})
    rows = record_evidence(store, 107371, 3, {**base, "candidate": sibling}, applied_by="user")
    assert [(row["source_tmdb_id"], row["applied_by"]) for row in rows] == [(331477, "user")]

    # 人否决了 331477 的这一季，再点一次 331477 的「重新映射」：推得翻。
    store.reject(107371, 3)
    rows = record_evidence(store, 107371, 3, {**base, "candidate": sibling}, applied_by="user")
    assert (rows[0]["state"], rows[0]["applied_by"]) == ("active", "user")

    # 按 261597 映射同一季：331477 那条是人对别的条目做过的决定，让着。
    rows = record_evidence(store, 107371, 3, {**base, "candidate": other}, applied_by="user")
    assert (rows[0]["source_tmdb_id"], rows[0]["episode_offset"]) == (331477, 106)

    # 别的条目上的否决同样让着；机器照旧谁的决定都推不翻。
    store.reject(107371, 3)
    rows = record_evidence(store, 107371, 3, {**base, "candidate": other}, applied_by="user")
    assert (rows[0]["state"], rows[0]["source_tmdb_id"]) == ("rejected", 331477)
    assert record_evidence(store, 107371, 3, {**base, "candidate": group})[0]["state"] == "rejected"


def test_a_reprobe_can_change_how_many_segments_a_season_has(tmp_path):
    """原来一段，重判之后跨了两季——整季重写，不留下半截旧行。"""

    connection = database(tmp_path)
    store = SeasonAliasStore(connection)
    base = {
        "state": "active", "reason": "先这样", "matches": [], "alternatives": [],
    }
    record_evidence(store, 259231, 1, {**base, "candidate": AliasCandidate.plain(1, 0, None, "一段")})
    assert len(store.segments_for(259231, 1)) == 1

    record_evidence(store, 259231, 1, {**base, "candidate": AliasCandidate(
        (AliasSegment(1, 15, 1, 0), AliasSegment(16, 15, 2, -15)), "两段",
    )})
    rows = store.segments_for(259231, 1)
    assert [(row["publisher_episode_from"], row["tmdb_season"]) for row in rows] == [
        (1, 1), (16, 2),
    ]

    # 生效是整季一起的：半截生效等于把覆盖写成一半。
    assert len({(row["publisher_episode_from"], row["tmdb_season"]) for row in store.applied_map(259231)[1]}) == 2


def test_the_evidence_is_written_down_so_a_person_can_check_it(tmp_path):
    """界面上要能看见「凭什么这么判」。"""

    connection = database(tmp_path)
    store = SeasonAliasStore(connection)
    rows = record_evidence(store, 107371, 3, {
        "candidate": AliasCandidate.plain(1, 106, 59, "剧集组第 3 段「质子篇」"),
        "state": "active",
        "reason": "发布日期与播出日期逐条对上，且没有第二个说得通的方案",
        "matches": [
            {"title": "一念永恒 (2020) 更新至16集", "days": 2,
             "publisherEpisode": 16, "tmdbEpisode": 122},
        ],
        "alternatives": [{"label": "剧集组第 2 段「传承篇」", "best": 380}],
    })
    evidence = json.loads(rows[0]["evidence_json"])
    assert evidence["label"] == "剧集组第 3 段「质子篇」"
    assert evidence["matches"][0]["tmdbEpisode"] == 122
    assert evidence["alternatives"][0]["best"] == 380


def test_v63_moves_the_old_rows_in_as_segments_that_start_at_episode_one(tmp_path):
    """v60 的一行就是「从第 1 集数起」的一段，语义一个字没变。"""

    from app.migrations.v63_season_alias_episode_ranges import apply as apply_v63

    connection = sqlite3.connect(tmp_path / "v63.sqlite", check_same_thread=False)
    connection.row_factory = sqlite3.Row
    with connection:
        connection.execute(
            """CREATE TABLE schema_migration (
                   version TEXT PRIMARY KEY, applied_at TEXT NOT NULL)"""
        )
        connection.execute(
            """CREATE TABLE season_alias (
                   id TEXT PRIMARY KEY, tmdb_id INTEGER NOT NULL,
                   media_kind TEXT NOT NULL DEFAULT 'tv',
                   publisher_season INTEGER NOT NULL, tmdb_season INTEGER NOT NULL,
                   episode_offset INTEGER NOT NULL, episode_span INTEGER,
                   state TEXT NOT NULL DEFAULT 'pending',
                   source TEXT NOT NULL DEFAULT 'tmdb_group',
                   evidence_json TEXT, applied_at TEXT,
                   created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                   UNIQUE(tmdb_id, media_kind, publisher_season))"""
        )
        connection.execute(
            """INSERT INTO season_alias
               (id, tmdb_id, media_kind, publisher_season, tmdb_season,
                episode_offset, episode_span, state, source, applied_at,
                created_at, updated_at)
               VALUES ('a1', 107371, 'tv', 3, 1, 106, 59, 'active', 'tmdb_group',
                       '2026-09-05T00:00:00', '2026-09-05T00:00:00',
                       '2026-09-05T00:00:00')"""
        )
        apply_v63(connection)

    row = connection.execute("SELECT * FROM season_alias").fetchone()
    assert row["publisher_episode_from"] == 1
    assert (row["episode_offset"], row["episode_span"]) == (106, 59)
    # 应用状态是人点出来的，迁移不许碰。
    assert (row["state"], row["applied_at"]) == ("active", "2026-09-05T00:00:00")
    # 同一个季号现在放得下第二段了——唯一键扩到了四列。
    with connection:
        connection.execute(
            """INSERT INTO season_alias
               (id, tmdb_id, media_kind, publisher_season, publisher_episode_from,
                tmdb_season, episode_offset, episode_span, state, source,
                created_at, updated_at)
               VALUES ('a2', 107371, 'tv', 3, 60, 2, -59, 40, 'active',
                       'tmdb_group', 'now', 'now')"""
        )
    assert connection.execute("SELECT COUNT(*) FROM season_alias").fetchone()[0] == 2


def air_dates(count, season=1, start=None):
    """一季按周播，(季, 集) → 播出日。"""

    first = start or date(2026, 1, 4)
    return {
        (season, number): (first + timedelta(days=7 * (number - 1))).isoformat()
        for number in range(1, count + 1)
    }


def test_a_sibling_entry_turns_its_air_dates_into_an_offset():
    """《斩神 第2季》是本号 S01E16 起的那 12 集——日期对撞就能算出来。

    TMDB 把这部剧拆成了好几条，发布组按兄弟条目的集号写「第2季 E03」。兄弟的
    第 1 集和本号 S01E16 同一天播，偏移就是 +15。
    """

    own = air_dates(27)
    sibling = [
        {"season": 1, "episode": number, "air_date": own[(1, 15 + number)]}
        for number in range(1, 13)
    ]
    candidates = sibling_candidates(sibling, own, "斩神 第2季", 326935)
    assert len(candidates) == 1
    assert candidates[0].segments == (AliasSegment(1, 12, 1, 15),)
    assert candidates[0].source_tmdb_id == 326935
    assert "《斩神 第2季》(326935)" in candidates[0].label
    assert "S01E16" in candidates[0].label


def test_a_flat_sibling_lands_across_the_seasons_the_subscription_actually_has():
    """兄弟条目把整部剧平铺成 179 集，本号分了两季——一条对照要跨季分段。"""

    own = air_dates(100)
    own.update(air_dates(79, season=2, start=date(2026, 1, 4) + timedelta(days=700)))
    flat = [
        {"season": 1, "episode": number,
         "air_date": own[(1, number)] if number <= 100 else own[(2, number - 100)]}
        for number in range(1, 180)
    ]
    candidates = sibling_candidates(flat, own, "遮天 年番", 303820)
    assert candidates[0].segments == (
        AliasSegment(1, 100, 1, 0), AliasSegment(101, 79, 2, -100),
    )


def test_a_sibling_whose_dates_land_nowhere_gives_no_candidate():
    """兄弟条目有而本号没有的集，对不上就是对不上。

    「只当翻译词典」这条边界落在这里：不硬造一个本号根本没有的坐标。
    """

    unrelated = [
        {"season": 1, "episode": number, "air_date": f"2019-01-{number:02d}"}
        for number in range(1, 13)
    ]
    assert sibling_candidates(unrelated, air_dates(27), "别的剧", 999) == []
    # 只对上一集是巧合，两集同季同偏移才算数。
    own = air_dates(27)
    lone = [{"season": 1, "episode": 1, "air_date": own[(1, 16)]}]
    assert sibling_candidates(lone, own, "斩神 第2季", 326935) == []


def test_the_sibling_keeps_the_landing_when_an_episode_group_says_the_same_thing():
    """落点一样时留下同族条目那一条——它的说法更能解释这条对照凭什么成立。"""

    sibling = AliasCandidate.plain(1, 15, 12, "同族条目《斩神 第2季》(326935)…", 326935)
    groups = [{
        "order": 2, "name": "分季", "episodes": [
            {"season": 1, "episode": number} for number in range(16, 28)
        ],
    }]
    candidates = candidate_offsets(groups, 2, [(1, 27)], [sibling])
    landings = [
        (segment.tmdb_season, segment.episode_offset)
        for item in candidates for segment in item.segments
    ]
    assert landings.count((1, 15)) == 1
    kept = next(item for item in candidates if (1, 15) in [
        (segment.tmdb_season, segment.episode_offset) for segment in item.segments
    ])
    assert kept.source_tmdb_id == 326935


def test_the_season_number_travels_with_the_candidate(tmp_path):
    """人工「映射到订阅」要拿同族的季号当 ``publisher_season``，得单独交出来。

    自动探测把所有候选丢进 ``score_candidates`` 一起排名次，季号在那里没用（它
    只编在 label 里）。两个口子分开，对撞的算法只有一份。
    """

    own = air_dates(120)
    sibling = []
    for season, (first, count) in enumerate([(1, 52), (53, 54)], start=1):
        sibling.extend(
            {"season": season, "episode": number,
             "air_date": own[(1, first + number - 1)]}
            for number in range(1, count + 1)
        )
    pairs = sibling_season_candidates(sibling, own, "一念永恒", 331477)
    assert [season for season, _ in pairs] == [1, 2]
    assert pairs[0][1].segments == (AliasSegment(1, 52, 1, 0),)
    assert pairs[1][1].segments == (AliasSegment(1, 54, 1, 52),)
    # 薄封装给出的还是同一批候选，只是把季号扔了。
    assert [candidate for _, candidate in pairs] == sibling_candidates(
        sibling, own, "一念永恒", 331477
    )


def test_a_continuously_numbered_season_does_not_swallow_the_one_before_it():
    """连续编号的那一季，往回接不许越过它自己的头一集。

    331477《一念永恒》在 TMDB 上就是这个形状：第 1 季 E1–E52，第 2 季**接着**编
    E53–E106，第 3 季又从 E1 重来。第 2 季的偏移恰好是 0，「头几集日期缺了不算断
    档」那条往回接会一路数到第 1 集，段变成 E1–E106——等于宣称「发布组第 2 季第 5
    集 = 本订阅第 5 集」，而那是第 1 季的地盘。

    翻不动只是任务停下等人；翻错了是再转一次 8.5 GB 回来。所以宁可让这一季只认
    自己那 54 集。
    """

    own = air_dates(200)
    sibling = [
        {"season": 1, "episode": number, "air_date": own[(1, number)]}
        for number in range(1, 53)
    ] + [
        {"season": 2, "episode": number, "air_date": own[(1, number)]}
        for number in range(53, 107)
    ] + [
        {"season": 3, "episode": number, "air_date": own[(1, 106 + number)]}
        for number in range(1, 60)
    ]
    pairs = dict(sibling_season_candidates(sibling, own, "一念永恒", 331477))
    assert pairs[2].segments == (AliasSegment(53, 54, 1, 0),)
    # 从 E1 重新编号的那些季照旧接得回第 1 集。
    assert pairs[3].segments == (AliasSegment(1, 59, 1, 106),)


def test_the_seasons_shape_survives_a_round_trip(tmp_path):
    """季集结构写进去读回来还是那个形状；写坏了当没查过，别让弹窗打不开。"""

    payload = seasons_json([
        {"season": 2, "episodeCount": 54}, {"season": 1, "episodeCount": 52},
        {"season": 0, "episodeCount": 3},
    ])
    assert sibling_seasons(payload) == [
        {"season": 1, "episodeCount": 52}, {"season": 2, "episodeCount": 54},
    ]
    # 拿不到就是 None，不是空列表：「一季都没有」和「还没查过」是两回事。
    assert seasons_json([]) is None
    assert sibling_seasons(None) == []
    assert sibling_seasons("{不是 JSON") == []

    connection = database(tmp_path)
    store = SiblingStore(connection)
    store.upsert_many(107371, [{
        "sibling_tmdb_id": 331477, "title": "一念永恒",
        "poster_path": "/one.jpg",
        "seasons": [{"season": 1, "episodeCount": 52}],
    }])
    row = store.list_for(107371)[0]
    assert row["poster_path"] == "/one.jpg"
    assert sibling_seasons(row["seasons_json"]) == [{"season": 1, "episodeCount": 52}]

    # 搜索那一路给得出海报给不出季集结构，直接写 excluded 会把上一轮补拉的
    # seasons_json 冲成 NULL。
    store.upsert_many(107371, [{
        "sibling_tmdb_id": 331477, "title": "一念永恒", "poster_path": "/one.jpg",
    }])
    assert sibling_seasons(store.list_for(107371)[0]["seasons_json"]) == [
        {"season": 1, "episodeCount": 52},
    ]
    assert store.set_seasons(107371, 331477, [
        {"season": 1, "episodeCount": 52}, {"season": 2, "episodeCount": 54},
    ])
    assert len(sibling_seasons(store.list_for(107371)[0]["seasons_json"])) == 2


def test_a_same_named_tmdb_entry_is_a_duplicate_not_a_sibling():
    """331477《一念永恒》和订阅同名——拿它当已知兄弟等于把订阅自己封死。"""

    assert sibling_relation(["一念永恒"], "一念永恒") == "duplicate"
    assert sibling_relation(["完美世界"], "完美世界合集篇") == "sibling"
    assert sibling_relation(["凡人修仙传"], "凡人修仙传：虚天战纪") == "sibling"
    # 换了主名的兄弟只剩「共享前缀 + 同族标记」这一条判据。
    assert sibling_relation(["斩神之凡尘神域"], "斩神 第2季") == "sibling"
    assert sibling_relation(["斩神之凡尘神域"], "斗罗大陆") is None
    # 前缀对得上但没有同族标记的，是另一部剧，不是兄弟。
    assert sibling_relation(["斩神之凡尘神域"], "斩神传说") is None


def test_a_show_that_merely_ends_with_the_same_word_is_not_a_sibling():
    """真拿「遮天」去搜 TMDB，14 条里 6 条是名字凑巧结尾相同的别的剧。"""

    for decoy in ("素手遮天", "黑手遮天", "豪气遮天", "弹指遮天", "一叶遮天", "重生之医手遮天"):
        assert sibling_relation(["遮天"], decoy) is None, decoy
    assert sibling_relation(["完美世界"], "丈夫的完美世界") is None
    assert sibling_relation(["九门"], "老九门") is None
    # 同一批搜索结果里真正的兄弟，一条都不能被这条规则误伤。
    assert sibling_relation(["遮天"], "遮天 年番") == "sibling"
    assert sibling_relation(["遮天"], "遮天合集篇") == "sibling"


def test_only_the_entries_that_say_what_they_are_get_asked_for_dates(tmp_path):
    """名单当黑名单要宽，当日期表要准——「遮天大帝」「遮天合集篇」只占前一个身份。"""

    connection = database(tmp_path)
    store = SiblingStore(connection)
    store.upsert_many(224839, [
        {"sibling_tmdb_id": 288500, "title": "遮天大帝", "marker": ""},
        {"sibling_tmdb_id": 292317, "title": "遮天合集篇", "marker": "合集篇"},
        {"sibling_tmdb_id": 303820, "title": "遮天 年番", "marker": "年番"},
    ])
    store.upsert_many(224839, [{"sibling_tmdb_id": 225373, "title": "遮天"}], source="manual")
    store.set_state(224839, 225373, "duplicate")
    assert {item["tmdbId"] for item in store.blocking_titles(224839)} == {288500, 292317, 303820}
    assert [row["sibling_tmdb_id"] for row in store.date_sources(224839, 8)] == [225373, 303820]
    # 配额有限时，人手工粘进来的那条排在启发式前面。
    assert [row["sibling_tmdb_id"] for row in store.date_sources(224839, 1)] == [225373]
    # 粘一个已经在名单里的 ID，是人在推翻「它够不够格当日期表」的判断。
    store.upsert_many(224839, [{"sibling_tmdb_id": 292317, "title": "遮天合集篇"}], source="manual")
    assert 292317 in [row["sibling_tmdb_id"] for row in store.date_sources(224839, 8)]
    assert store.list_for(224839)[0]["state"] != "allowed"
    # 番外和前传是真兄弟，但讲的是另一个故事，集号对不进来。
    assert counts_the_same_episodes("第2季") and counts_the_same_episodes("Ⅱ")
    assert not counts_the_same_episodes("番外") and not counts_the_same_episodes("前传")
    assert not counts_the_same_episodes("剧场版") and not counts_the_same_episodes("")


def test_the_sibling_list_is_written_blocked_and_stays_that_way(tmp_path):
    """发现一个兄弟不等于授权它往订阅里塞集号；重探也不许把人的决定刷掉。"""

    connection = database(tmp_path)
    store = SiblingStore(connection)
    assert store.upsert_many(124003, [
        {"sibling_tmdb_id": 292312, "title": "完美世界合集篇", "marker": "合集篇"},
        {"sibling_tmdb_id": 271413, "title": "完美世界剧场版", "marker": "剧场版"},
    ]) == 2
    assert [row["state"] for row in store.list_for(124003)] == ["blocked", "blocked"]
    store.set_state(124003, 292312, "allowed")
    # 重探：名字刷新，状态原样。
    store.upsert_many(124003, [
        {"sibling_tmdb_id": 292312, "title": "完美世界·合集篇", "marker": "合集篇"},
    ])
    rows = {int(row["sibling_tmdb_id"]): row for row in store.list_for(124003)}
    assert rows[292312]["state"] == "allowed"
    assert rows[292312]["title"] == "完美世界·合集篇"
    # 拦截名单里只有默认不绑的那些。
    assert [item["tmdbId"] for item in store.blocking_titles(124003)] == [271413]


def test_v66_adds_the_two_things_and_touches_nothing_else(tmp_path):
    """迁移是纯增量：老对照一个字不变，新列是空的，名单是空表。"""

    connection = database(tmp_path)
    store = SeasonAliasStore(connection)
    record_evidence(store, 107371, 3, {
        "candidate": AliasCandidate.plain(1, 106, 59, "剧集组第 3 段「质子篇」"),
        "state": "active", "reason": "逐条对上", "matches": [], "alternatives": [],
    })
    before = store.list_for(107371)
    assert before and before[0]["source_tmdb_id"] is None

    # 退回 v66 之前的样子再跑一遍，看它是不是只补了那两样东西。
    connection.execute("ALTER TABLE season_alias DROP COLUMN source_tmdb_id")
    connection.execute("DROP TABLE tmdb_sibling")
    connection.execute("DELETE FROM schema_migration WHERE version = ?", (V66_VERSION,))
    apply_v66(connection)

    after = store.list_for(107371)
    assert [dict(row) for row in after] == [dict(row) for row in before]
    assert SiblingStore(connection).list_for(107371) == []


def test_v67_only_hangs_two_empty_columns_on_the_sibling_list(tmp_path):
    """海报和季集结构是纯增量：老名单一个字不变，两列是空的等探测来填。

    迁移**不回填**——海报要 ``search_tv``、季集结构要 ``media_details``，都得打
    TMDB。那是作业的事，不是迁移的事。所以这条测的就是「什么都没发生」。
    """

    connection = database(tmp_path)
    store = SiblingStore(connection)
    store.upsert_many(107371, [
        {
            "sibling_tmdb_id": 331477, "title": "一念永恒",
            "first_air_date": "2020-08-12", "marker": "同名重复条目",
            "seasons": [{"season": 1, "episodeCount": 52}],
            "poster_path": "/eternal.jpg",
        },
    ])
    store.set_state(107371, 331477, "allowed")
    before = store.list_for(107371)
    assert before[0]["poster_path"] == "/eternal.jpg"

    # 退回 v67 之前的样子再跑一遍。列一掉，那两个值也跟着没了——正好看清楚
    # 迁移自己补不回来，也不该补。
    connection.execute("ALTER TABLE tmdb_sibling DROP COLUMN seasons_json")
    connection.execute("ALTER TABLE tmdb_sibling DROP COLUMN poster_path")
    connection.execute("DELETE FROM schema_migration WHERE version = ?", (V67_VERSION,))
    apply_v67(connection)

    after = store.list_for(107371)
    assert after[0]["seasons_json"] is None
    assert after[0]["poster_path"] is None
    untouched = {key: value for key, value in after[0].items()
                 if key not in {"seasons_json", "poster_path"}}
    assert untouched == {key: value for key, value in before[0].items()
                         if key not in {"seasons_json", "poster_path"}}
    # 状态是人点出来的，迁移不许把它冲回默认的 blocked。
    assert after[0]["state"] == "allowed"


def _eternal_evidence():
    return [
        {"title": "一念永恒 (2020) 更新至16集", "published_at": "2024-12-24T10:00:00",
         "episodes": list(range(1, 17))},
        {"title": "一念永恒 S03E49.4K", "published_at": "2025-08-19T10:00:00",
         "episodes": [49]},
        {"title": "一念永恒S03E59+遮天119", "published_at": "2025-10-28T10:00:00",
         "episodes": [59]},
    ]


def test_a_show_uses_one_episode_group_and_the_dates_pick_it_among_several():
    """剧集组整组用、整部剧只认一个。只有一个非空组就是它；好几个时按资源日期挑
    那个逐条对得上的，挑不出来就不用——不替人猜。"""

    seasons = {"id": "grp-seasons", "name": "分季", "segments": ETERNAL_GROUPS}
    empty = {"id": "grp-empty", "name": "人物篇", "segments": [
        {"order": 1, "name": "人物", "episodes": []},
    ]}
    far = {"id": "grp-far", "name": "形式分季", "segments": [
        {"order": 3, "name": "第三部", "episodes": [
            {"season": 1, "episode": number} for number in range(53, 107)
        ]},
    ]}
    twin = {**seasons, "id": "grp-twin", "name": "分季（IMDB）"}
    shifted = {"id": "grp-shift", "name": "错一集", "segments": [
        {"order": 3, "name": "质子篇", "episodes": [
            {"season": 1, "episode": number} for number in range(108, 167)
        ]},
    ]}
    air = _air_dates()
    evidence = {3: _eternal_evidence()}

    assert choose_group([empty, seasons], [3], {}, air) == (seasons, "只有这一个剧集组")
    assert choose_group([empty], [3], evidence, air) == (None, "")

    group, reason = choose_group([far, seasons], [3], evidence, air)
    assert group is seasons and reason == "资源的发布日期和剧集组「分季」逐条对上"
    # 在这些季号上翻出来一模一样的两个组算一个。
    assert choose_group([seasons, twin, far], [3], evidence, air)[0] is seasons
    # 真正分得开、又都对得上：分不开。
    assert choose_group([seasons, shifted], [3], evidence, air) == (
        None, "剧集组「分季」和「错一集」都对得上资源的发布日期，分不开",
    )
    assert choose_group([far, seasons], [3], {}, air) == (
        None, "没有哪个剧集组对得上资源的发布日期",
    )

    candidate = group_candidate(seasons, 3)
    assert candidate is not None
    assert candidate.segments == (AliasSegment(1, 59, 1, 106),)
    assert candidate.label == "剧集组「分季」第 3 段「质子篇」"
    assert candidate.basis == "TMDB 剧集组「分季」"
    # 组里没有这一段，这个组就管不到这个季号。
    assert group_candidate(seasons, 5) is None


def test_the_same_numbering_stays_under_this_subscription_and_goes_back_on_release(tmp_path):
    """同一套编号记在本订阅名下，人按同族条目的那次映射记进 ``sameAs``，不丢；剧集组
    不再管这一季时还给那个条目。"""

    store = SeasonAliasStore(database(tmp_path))
    base = {"state": "active", "reason": "只有这一个剧集组", "matches": [], "alternatives": []}
    seasons = {"id": "grp-seasons", "name": "分季", "segments": ETERNAL_GROUPS}
    sibling = AliasCandidate.plain(1, 52, 54, "同族条目《一念永恒》(331477)", 331477)

    # 人先按 331477 映射，本订阅的剧集组后算出一模一样的：接过来。
    record_evidence(store, 107371, 2, {**base, "candidate": sibling}, applied_by="user")
    rows = record_evidence(store, 107371, 2, {
        **base, "candidate": group_candidate(seasons, 2), "groupId": "grp-seasons",
    }, source="tmdb_group")
    assert (rows[0]["source"], rows[0]["source_tmdb_id"]) == ("tmdb_group", None)
    assert alias_same_as(rows[0]) == [331477]
    assert alias_basis(rows[0]) == "TMDB 剧集组「分季」"

    # 再点一次 331477 的「重新映射」：落点一样，一行不写，sameAs 也不重复记。
    again = record_evidence(store, 107371, 2, {**base, "candidate": sibling}, applied_by="user")
    assert (again[0]["source_tmdb_id"], alias_same_as(again[0])) == (None, [331477])
    # 机器按别的落点重判推不翻：sameAs 里是人的决定。
    record_evidence(store, 107371, 2, {
        **base, "candidate": AliasCandidate.plain(1, 0, None, "季标签只是装饰"),
    }, source="pattern")
    assert store.applied_map(107371)[2][0]["episode_offset"] == 52

    # 反过来，本订阅先有、人再按落点一样的同族条目映射：还是本订阅的，条目记进 sameAs。
    record_evidence(store, 107371, 4, {**base, "candidate": group_candidate(seasons, 4)},
                 source="tmdb_group")
    rows = record_evidence(store, 107371, 4, {
        **base, "candidate": AliasCandidate.plain(1, 165, 35, "同族条目", 331477),
    }, applied_by="user")
    assert (rows[0]["source_tmdb_id"], alias_same_as(rows[0])) == (None, [331477])

    # 剧集组不管这一季了：还给 331477，仍算人的决定。
    rows = store.release(107371, 2)
    assert [(row["source"], row["source_tmdb_id"], row["applied_by"]) for row in rows] == [
        ("tmdb_sibling", 331477, "user"),
    ]
    assert alias_same_as(rows[0]) == [] and alias_basis(rows[0]) is None
    # 同族条目名下的行不归 release 管。
    assert store.release(107371, 2)[0]["source_tmdb_id"] == 331477
    # 没人映射过的，撤下就是删掉，让后备重新去判。
    record_evidence(store, 107371, 3, {**base, "candidate": group_candidate(seasons, 3)},
                 source="tmdb_group")
    assert store.release(107371, 3) == []


def test_v71_tells_the_pattern_rows_apart_from_the_episode_group_rows(tmp_path):
    """旧代码把规律算出的行也记成 ``tmdb_group``；按 label 改回 ``pattern``，别的不碰。"""

    from app.migrations import v71_season_alias_group_rule as v71

    connection = database(tmp_path)
    store = SeasonAliasStore(connection)
    base = {"state": "active", "reason": "对上了", "matches": [], "alternatives": []}
    record_evidence(store, 107371, 3, {**base, "candidate": AliasCandidate.plain(
        1, 106, 59, "剧集组第 3 段「质子篇」",
    )})
    record_evidence(store, 107371, 5, {**base, "candidate": AliasCandidate.plain(
        1, 0, None, "季标签只是装饰，集号直接就是 TMDB 集号",
    )})
    record_evidence(store, 107371, 6, {**base, "candidate": AliasCandidate.plain(
        1, 0, None, "坏掉的证据",
    )})
    record_evidence(store, 107371, 2, {**base, "candidate": AliasCandidate.plain(
        1, 52, 54, "同族条目", 331477,
    )}, applied_by="user")
    with connection:
        connection.execute(
            "UPDATE season_alias SET source = 'tmdb_group' WHERE publisher_season IN (5, 6)"
        )
        connection.execute(
            "UPDATE season_alias SET evidence_json = 'not json' WHERE publisher_season = 6"
        )
        connection.execute("DELETE FROM schema_migration WHERE version = ?", (v71.VERSION,))
    before = {
        row["publisher_season"]: (row["applied_at"], row["episode_offset"])
        for row in store.list_for(107371)
    }

    with connection:
        v71.apply(connection)

    rows = {row["publisher_season"]: row for row in store.list_for(107371)}
    assert {season: row["source"] for season, row in rows.items()} == {
        2: "tmdb_sibling", 3: "tmdb_group", 5: "pattern", 6: "pattern",
    }
    assert {
        season: (row["applied_at"], row["episode_offset"]) for season, row in rows.items()
    } == before

