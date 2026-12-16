from datetime import date, timedelta

from app.services.episode_identity.numbering_segments import (
    NativeAnchor, ReleaseAnchor, suggest_segments,
)


def anchors(offset, *, source_start=12, count=4):
    days = [date(2026, 6, 18) + timedelta(days=7*i) for i in range(count)]
    return (
        [ReleaseAnchor(source_start+i, day) for i, day in enumerate(days)],
        [NativeAnchor(1, source_start+i+offset, day, str(i)) for i, day in enumerate(days)],
    )


def test_two_works_can_have_different_offsets():
    for offset in (30, 53):
        source, native = anchors(offset)
        groups = suggest_segments(source, native)
        assert len(groups) == 1
        assert [pair[1].number for pair in groups[0].pairs] == list(range(12+offset,16+offset))


def test_mirrors_do_not_supply_extra_anchors():
    source, native = anchors(30, count=2)
    assert not suggest_segments(source*8, native)


def test_multi_episode_airday_and_contradictory_release_are_not_guessed():
    source, native = anchors(30, count=3)
    other = NativeAnchor(1, 98, source[1].day, 'extra')
    assert not suggest_segments(source, [*native, other])
    assert not suggest_segments([*source, ReleaseAnchor(13, source[0].day)], native)


def test_no_interpolation_across_missing_dates_and_no_specials():
    source, native = anchors(53, count=7)
    groups = suggest_segments(source, native[:3]+native[4:])
    assert [[source.number for source, _ in span.pairs] for span in groups] == [[12, 13, 14], [16, 17, 18]]
    assert not suggest_segments(source, [NativeAnchor(0,n.number,n.day,n.identity) for n in native])


def test_reused_target_is_ambiguous_even_with_matching_order():
    source, native = anchors(30, count=3)
    assert not suggest_segments([*source, ReleaseAnchor(99, source[1].day)], native)


def test_delayed_posts_agree_across_mirrors_but_late_reposts_do_not_anchor():
    source, native = anchors(30, count=3)
    primary = [ReleaseAnchor(a.number,a.day+timedelta(days=2)) for a in source]
    mirror = [ReleaseAnchor(a.number,a.day+timedelta(days=3)) for a in source]
    assert [n.number for _,n in suggest_segments(primary+mirror,native)[0].pairs] == [42,43,44]
    assert not suggest_segments(primary+[ReleaseAnchor(13,source[1].day+timedelta(days=4))],native)


def test_delayed_post_with_two_possible_airdays_remains_ambiguous():
    source, native = anchors(30, count=3)
    extra = NativeAnchor(1,93,source[1].day-timedelta(days=2),'extra')
    assert not suggest_segments(source,[*native,extra])
