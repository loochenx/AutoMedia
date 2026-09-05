"""发布组季号 → TMDB 坐标：候选从哪来，判据是什么，翻译怎么用。"""

import json
import sqlite3

from app.db import Database
from app.services.season_alias import (
    AliasCandidate,
    SeasonAliasStore,
    candidate_offsets,
    decide,
    score_candidates,
    translate,
    translate_groups,
    untranslate,
)


def database(tmp_path):
    connection = sqlite3.connect(tmp_path / "alias.sqlite", check_same_thread=False)
    connection.row_factory = sqlite3.Row
    Database.run_migrations(connection)
    return connection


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
    offsets = [item.episode_offset for item in candidates]
    assert offsets == [0, 52, 106, 165]
    # 段序号和发布组季号对得上时说一句，但它不是判据——日期才是。
    assert "段序号与发布组季号一致" in candidates[2].label
    assert candidates[2].episode_span == 59


def test_an_empty_episode_group_contributes_nothing():
    """沧元图有两组集数为 0。空组给不出首集，也就给不出候选。"""

    assert candidate_offsets([{"order": 1, "name": "人物篇", "episodes": []}], 2) == [
        AliasCandidate(1, 0, None, "季标签只是装饰，集号直接就是 TMDB 集号"),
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
    assert decision["candidate"].episode_offset == 106
    assert decision["candidate"].tmdb_season == 1
    assert [match["tmdbEpisode"] for match in decision["matches"]] == [122, 155, 165]
    assert all(match["days"] <= 7 for match in decision["matches"])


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
    assert decision["candidate"].episode_offset == 0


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

    aliases = {3: {"tmdb_season": 1, "episode_offset": 106, "episode_span": 59}}
    assert translate(aliases, 3, 1) == (1, 107)
    assert translate(aliases, 3, 59) == (1, 165)
    assert translate(aliases, 3, 60) is None
    assert translate(aliases, 2, 1) is None


def test_the_translation_reads_both_ways():
    """选文件时反着用一次：任务要 S01E107，包里写的是 S03E01。"""

    aliases = {3: {"tmdb_season": 1, "episode_offset": 106, "episode_span": 59}}
    assert untranslate(aliases, 1, 107) == [(3, 1)]
    assert untranslate(aliases, 1, 165) == [(3, 59)]
    # 出了这一段就不认领——第 106 集是传承篇的，不是质子篇的。
    assert untranslate(aliases, 1, 106) == []
    assert untranslate(aliases, 2, 107) == []


def test_a_whole_season_pack_does_not_claim_the_episodes_it_never_held():
    """发布组的「第 3 季整季」只是 TMDB 第 1 季里的 59 集，不是全部 200 集。"""

    aliases = {3: {"tmdb_season": 1, "episode_offset": 106, "episode_span": 59}}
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
        {3: {"tmdb_season": 1, "episode_offset": 106, "episode_span": None}},
    ) == []


def test_a_season_with_no_alias_passes_through_untouched():
    """翻译不了就保持现状，全程零回归。"""

    groups = [{"season": 2, "episodes": [4], "coverageKind": "episode"}]
    assert translate_groups(groups, {}) == groups
    assert translate_groups(groups, {3: {
        "tmdb_season": 1, "episode_offset": 106, "episode_span": 59,
    }}) == groups


def test_what_a_person_settled_is_not_overwritten_by_the_next_probe(tmp_path):
    """人点过的（应用或推翻）不再被自动判定覆盖——人说了算。"""

    connection = database(tmp_path)
    store = SeasonAliasStore(connection)
    decision = {
        "candidate": AliasCandidate(1, 106, 59, "剧集组第 3 段「质子篇」"),
        "state": "active",
        "reason": "发布日期与播出日期逐条对上",
        "matches": [{"days": 2}],
        "alternatives": [],
    }
    row = store.record(107371, 3, decision)
    assert row["state"] == "active"
    # 判定归判定：还没应用之前，翻译一处都不生效。
    assert store.applied_map(107371) == {}
    assert row["applied_at"] is None

    store.set_applied(row["id"], True)
    applied = store.applied_map(107371)
    assert applied[3]["episode_offset"] == 106

    # 换个偏移再判一次，应用过的那条纹丝不动。
    store.record(107371, 3, {**decision, "candidate": AliasCandidate(1, 0, None, "别的")})
    assert store.applied_map(107371)[3]["episode_offset"] == 106

    store.reject(row["id"])
    assert store.applied_map(107371) == {}
    store.record(107371, 3, decision)
    assert store.list_for(107371)[0]["state"] == "rejected"


def test_the_evidence_is_written_down_so_a_person_can_check_it(tmp_path):
    """界面上要能看见「凭什么这么判」。"""

    connection = database(tmp_path)
    store = SeasonAliasStore(connection)
    row = store.record(107371, 3, {
        "candidate": AliasCandidate(1, 106, 59, "剧集组第 3 段「质子篇」"),
        "state": "active",
        "reason": "发布日期与播出日期逐条对上，且没有第二个说得通的方案",
        "matches": [
            {"title": "一念永恒 (2020) 更新至16集", "days": 2,
             "publisherEpisode": 16, "tmdbEpisode": 122},
        ],
        "alternatives": [{"label": "剧集组第 2 段「传承篇」", "episodeOffset": 52, "best": 380}],
    })
    evidence = json.loads(row["evidence_json"])
    assert evidence["label"] == "剧集组第 3 段「质子篇」"
    assert evidence["matches"][0]["tmdbEpisode"] == 122
    assert evidence["alternatives"][0]["episodeOffset"] == 52
