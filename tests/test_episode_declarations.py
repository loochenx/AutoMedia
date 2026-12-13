"""S00, unknown and each work in a bundle keep their original scope."""
import pytest

from app.contracts.episode_identity import EpisodeIdentityError
from app.services.episode_identity.declarations import parse_declarations
from app.services.resource_parsing import parse_resource_structure


def coordinates(text):
    return [(d.title,d.season,d.episodes) for d in parse_declarations(text)]


def test_explicit_s00_and_unknown_season_do_not_share_a_sentinel():
    assert coordinates('沧元图S00E01') == [('沧元图',0,(1,))]
    assert coordinates('沧元图 EP100') == [('沧元图',None,(100,))]
    assert coordinates('沧元图100') == [('沧元图100',None,(100,))]


def test_bundle_keeps_each_work_and_scope_instead_of_pooling_episode_numbers():
    declarations=parse_declarations('沧元图S02E01+灵笼S03E02+遮天119')
    assert [(d.title,d.season,d.episodes) for d in declarations] == [
        ('沧元图',2,(1,)),('灵笼',3,(2,)),('遮天',None,(119,))]
    assert len({d.work_scope for d in declarations}) == 3


def test_mixed_explicit_season_and_unseasoned_number_are_both_retained():
    result=parse_declarations('沧元图S02E01 EP100')
    assert [(d.season,d.episodes) for d in result] == [(2,(1,)),(None,(100,))]
    assert result[0].work_scope == result[1].work_scope


def test_explicit_special_range_is_finite_and_never_enters_main_season():
    assert [(d.season,d.episodes) for d in parse_declarations('沧元图 S00E01-E03')] == [(0,(1,2,3))]
    assert [(d.season,len(d.episodes)) for d in parse_declarations('沧元图 更新至100集')] == [(None,100)]


def test_urls_and_metadata_lines_cannot_supply_false_episode_numbers():
    assert coordinates('沧元图S02E01\n链接: https://example.test/S03E100\n简介: S04E99') == [('沧元图',2,(1,))]


def test_legacy_projection_is_preserved_without_the_identity_boundary():
    before=parse_resource_structure('沧元图S00E01')
    assert before.season is None and before.works[0].unseasoned_episodes == (1,)
    with pytest.raises(EpisodeIdentityError,match='oversized'):
        parse_declarations('剧'*50000)


@pytest.mark.parametrize("label", ["Episode 198 1080p HEVC AAC", "episode.0198.2160p", "Episode 198"])
def test_original_english_episode_keeps_season_unknown(label):
    name = f"[Group] A Record of a Mortal’s Journey to Immortality {label}.mkv"
    parsed = parse_declarations(name, file_name=True)
    assert [(d.season, d.episodes) for d in parsed] == [(None, (198,))]
    assert not parse_declarations(name)


@pytest.mark.parametrize("label", ["Episode 198-199", "Episode 198.5", "Episode 1080p", "Episode 198 & 199"])
def test_english_episode_does_not_truncate_ambiguous_numbers(label):
    assert not parse_declarations(f"Show {label}.mkv", file_name=True)


def test_english_episode_preserves_contradictory_coordinates():
    parsed = parse_declarations("Show S01E197 Episode 198 1080p.mkv", file_name=True)
    assert {n for d in parsed for n in d.episodes} == {197, 198}
