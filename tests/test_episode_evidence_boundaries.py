"""Numbering evidence, schedule changes and repair must agree across stages."""

import json
import sqlite3
import threading
from datetime import date

import pytest

from app.contracts.episodes import AirState, schedule_state
from current_pipeline import configured_store
from app.db import Database, SubscriptionRepo
from app.episode_store import EpisodeCache
from app.pipeline_store import iso
from app.resource_catalog import ResourceCatalog
from app.services.episode_evidence import rule_digest
from app.services.episode_eligibility import EpisodeEligibility
from app.services.resource_parsing import parse_resource_structure
from app.services.resource_reparse import reparse_page
from app.services.season_alias import SeasonAliasStore, candidate_offsets, decide, score_candidates, translate, untranslate


@pytest.fixture
def conn(tmp_path):
    connection = sqlite3.connect(tmp_path / "evidence.sqlite")
    connection.row_factory = sqlite3.Row
    Database.run_migrations(connection)
    yield connection
    connection.close()


@pytest.fixture
def subscription(conn):
    sub = {"id": "series", "title": "沧元图", "tmdb_id": 229192, "kind": "tv", "enabled": True,
           "first_air_date": "2023-06-22", "aliases": ""}
    SubscriptionRepo(conn).add(sub)
    return sub


@pytest.mark.parametrize("raw,episodes,season", [
    ("沧元图 - S01E51 - 2160p - WEB-DL - H265 - AAC.mp4", (51,), 1),
    ("沧元图 S01E51 - 1080p", (51,), 1),
    ("沧元图 S01E51-E53 2160p", (51, 52, 53), 1),
    ("沧元图 S01E51\n频道: @E115\n投稿人: E116", (51,), 1),
    ("沧元图 S01E51\n简介: 第999集\n沧元图 S01E52.mp4", (51, 52), 1),
    ("沧元图 100集 1080P", (100,), None),
    ("沧元图 第100集", (100,), None),
    ("沧元图 EP100", (100,), None),
    ("沧元图 [100] 1080p", (100,), None),
])
def test_claim_tokens_do_not_invent_seasons_or_resolution_ranges(raw, episodes, season):
    result = parse_resource_structure(raw)
    assert result.episodes == episodes
    assert result.season == season
    assert all(group.season > 0 for group in result.coverage_groups)
    if season is None:
        assert result.coverage_groups == () and result.season_guessed


def test_bare_number_is_an_unqualified_claim_and_still_has_no_season():
    parsed = parse_resource_structure("沧元图100.2160p")
    assert parsed.episodes == (100,) and parsed.kind is None and parsed.season is None
    assert not parsed.coverage_groups and parsed.season_guessed
    assert not parse_resource_structure("沧元图2023").episodes


def test_unseasoned_candidate_does_not_write_canonical_coverage(conn, subscription):
    catalog = ResourceCatalog(conn)
    catalog.ingest("pansou", "沧元图100.2160p", "https://115.com/s/episode100")
    assert catalog.classify_for_subscription(subscription) == 0
    candidates = catalog.structured_search(229192, "tv", 1, 100)
    assert len(candidates) == 1
    assert not candidates[0]["season_matched"] and not candidates[0]["high_confidence"]
    assert candidates[0]["season_guessed"] and candidates[0]["coverage_kind"] == "unverified_episode"
    assert conn.execute("SELECT COUNT(*) FROM resource_episode_coverage").fetchone()[0] == 0


def scoped_rule(conn, subscription):
    catalog = ResourceCatalog(conn)
    for ep in (63, 65):
        catalog.ingest("telegram", f"沧元图 S02E{ep}", f"https://115.com/s/episode{ep}", published_at="2001-01-01")
    EpisodeCache(conn).replace_tmdb_episodes(229192, [
        {"season": 1, "episode": ep, "air_date": "2001-01-01"} for ep in (63, 65)])
    evidence = catalog.alias_evidence(subscription, 2)
    decision = decide(score_candidates(candidate_offsets([], 2), evidence, {(1, 63): "2001-01-01", (1, 65): "2001-01-01"}))
    assert decision["state"] == "active"
    decision["inputDigest"] = rule_digest(conn, 229192, evidence)
    store = SeasonAliasStore(conn)
    store.record(229192, 2, decision, source="pattern")
    return store, evidence


def test_pattern_maps_only_observed_numbers_and_their_own_origins(conn, subscription):
    store, evidence = scoped_rule(conn, subscription)
    origin = evidence[0]["origin_id"]
    number = evidence[0]["episodes"][0]
    applied = store.applied_map(229192)
    assert translate(applied, 2, number, origin_id=origin) == (1, number)
    assert translate(applied, 2, number, origin_id="other-publisher") is None
    assert translate(applied, 2, number) is None
    assert untranslate(applied, 1, 100, aggregate=True) == []
    assert untranslate(applied, 1, 64, aggregate=True) == []
    assert all(row["episode_span"] is not None for row in store.list_for(229192))


def test_changed_origin_or_air_date_revokes_scoped_proof(conn, subscription):
    store, evidence = scoped_rule(conn, subscription)
    origin = evidence[0]["origin_id"]
    ep = evidence[0]["episodes"][0]
    with conn:
        conn.execute("UPDATE resource_origin SET title=title || ' revised' WHERE id=?", (origin,))
    assert translate(store.applied_map(229192), 2, ep, origin_id=origin) is None
    other = evidence[1]
    with conn:
        conn.execute("UPDATE tmdb_episode_cache SET air_date='2099-01-01' WHERE episode=?", (other["episodes"][0],))
    assert not store.applied_map(229192)


def test_reparse_is_bounded_resumable_and_does_not_rewrite_user_binding(conn, subscription):
    catalog = ResourceCatalog(conn)
    rid, oid = catalog.ingest("telegram", "沧元图 S01E51 - 2160p\n频道: @E115", "https://115.com/s/old")
    catalog.classify_for_subscription(subscription)
    catalog.bind_resource_to_media(rid, tmdb_id=229192, media_kind="tv", title="沧元图", season=1, episodes=[51], coverage_kind="episode")
    before = [tuple(r) for r in conn.execute("SELECT * FROM resource_episode_coverage")]
    with conn:
        conn.execute("UPDATE resource_origin SET structured_episodes_json=?,parser_version=0 WHERE id=?",
                     (json.dumps(list(range(51, 217))), oid))
    assert reparse_page(conn, threading.Event(), limit=1) == 1
    after = conn.execute("SELECT * FROM resource_origin WHERE id=?", (oid,)).fetchone()
    assert json.loads(after["structured_episodes_json"]) == [51] and after["parser_version"] == 2
    assert [tuple(r) for r in conn.execute("SELECT * FROM resource_episode_coverage")] == before
    assert conn.execute("SELECT COUNT(*) FROM resource_parse_audit").fetchone()[0] == 1
    assert reparse_page(conn, threading.Event(), limit=1) == 0


def task_for(conn, subscription, air_date):
    store = configured_store(conn)
    task, _ = store.create_task(subscription, 1, 100)
    task = store.set_fields(task["id"], state="waiting_resource", completion_policy="asset_delivery_v1")
    EpisodeCache(conn).replace_tmdb_episodes(229192, [{"season": 1, "episode": 100, "air_date": air_date, "aired": True}])
    return store, task


@pytest.mark.parametrize("air_date,reason", [(None, "unknown"), ("2099-01-01", "scheduled")])
def test_revised_schedule_pauses_and_later_resumes_same_task(conn, subscription, air_date, reason):
    store, task = task_for(conn, subscription, air_date)
    eligibility = EpisodeEligibility(conn)
    eligibility.reconcile(subscription["id"])
    held = store.get_task(task["id"])
    assert held["episode_hold_reason"] == reason and held["state"] == "waiting_resource"
    assert store.acquire_next() is None
    assert not store.wake_waiting_resources(229192, "tv")
    count = conn.execute("SELECT COUNT(*) FROM pipeline_event").fetchone()[0]
    eligibility.reconcile(subscription["id"])
    assert conn.execute("SELECT COUNT(*) FROM pipeline_event").fetchone()[0] == count
    EpisodeCache(conn).replace_tmdb_episodes(229192, [{"season": 1, "episode": 100, "air_date": "2001-01-01"}])
    eligibility.reconcile(subscription["id"])
    resumed = store.get_task(task["id"])
    assert resumed["episode_hold_reason"] is None and resumed["state"] == "pending_search"
    assert conn.execute("SELECT COUNT(*) FROM pipeline_task").fetchone()[0] == 1


def test_inflight_transfer_is_not_cancelled_by_schedule_change(conn, subscription):
    store, task = task_for(conn, subscription, "2099-01-01")
    task = store.set_fields(task["id"], state="transferring")
    assert EpisodeEligibility(conn).allow(task)
    assert store.get_task(task["id"])["state"] == "transferring"


def test_schedule_calendar_is_explicit_and_does_not_trust_cached_boolean(conn):
    assert schedule_state("2026-10-31", today=date(2026, 10, 30)) == AirState.SCHEDULED
    assert schedule_state("2026-10-30", today=date(2026, 10, 30)) == AirState.DUE
    assert schedule_state(None) == AirState.UNKNOWN
    with conn:
        conn.execute("INSERT INTO tmdb_episode_cache VALUES (229192,1,100,NULL,NULL,1,?)", (iso(),))
    assert EpisodeCache(conn).aired_episodes(229192) == set()


def selected_task(conn, subscription):
    catalog = ResourceCatalog(conn)
    rid, oid = catalog.ingest("telegram", "沧元图 S01E100", "https://115.com/s/current")
    catalog.classify_for_subscription(subscription)
    store, task = task_for(conn, subscription, "2001-01-01")
    candidates = catalog.structured_search(229192, "tv", 1, 100)
    store.replace_candidates(task["id"], candidates)
    candidate = store.candidates(task["id"], internal=True)[0]
    task = store.set_fields(task["id"], state="pending_transfer", selected_candidate_id=candidate["id"])
    return store, task, candidate, rid, oid


@pytest.mark.parametrize("has_external_work", [False, True])
def test_selected_evidence_change_requeues_only_work_without_external_facts(conn, subscription, has_external_work):
    from app.services.candidate_evidence import require_candidate_evidence
    store, task, candidate, _, oid = selected_task(conn, subscription)
    if has_external_work:
        # Association is a protected fact even when no provider response is known.
        task = {**task, "transfer_job_id": "unknown-provider-submission"}
    with conn:
        conn.execute("UPDATE resource_origin SET structured_episodes_json='[99]' WHERE id=?", (oid,))
    assert not require_candidate_evidence(store, task, candidate)
    actual = store.get_task(task["id"])
    if has_external_work:
        assert actual["state"] == "pending_transfer"
        assert actual["delivery_hold_reason"] == "resource_evidence_changed"
        assert actual["selected_candidate_id"] == candidate["id"]
    else:
        assert actual["state"] == "pending_search" and actual["selected_candidate_id"] is None


def test_one_source_cannot_borrow_another_sources_verified_episode(conn, subscription):
    from app.services.candidate_evidence import require_candidate_evidence, current_origin_fingerprint
    store, task, candidate, rid, _ = selected_task(conn, subscription)
    _, other = ResourceCatalog(conn).ingest("pansou", "沧元图 S01E99", "https://115.com/s/current", source_key="other")
    assert not require_candidate_evidence(store, task, {
        **candidate, "resource_id": rid, "origin_id": other,
        "origin_evidence_sha256": current_origin_fingerprint(conn, other),
    })


def test_reparse_cancellation_checkpoint_does_not_mark_unvisited_sources_current(conn, subscription):
    catalog = ResourceCatalog(conn)
    for number in range(3):
        catalog.ingest("telegram", f"沧元图 S01E{number + 1}", f"https://115.com/s/cancel{number}")
    with conn:
        conn.execute("UPDATE resource_origin SET parser_version=0")
    stop = threading.Event()
    stop.set()
    assert reparse_page(conn, stop, limit=1) == 0
    assert conn.execute("SELECT COUNT(*) FROM resource_parse_audit").fetchone()[0] == 0
    stop.clear()
    assert reparse_page(conn, stop, limit=1) == 1
    # A new thread/connection resumes from the durable per-origin checkpoint.
    path = conn.execute("PRAGMA database_list").fetchone()[2]
    def resume():
        from app.file_work import catalog_connection
        other = catalog_connection(path)
        try:
            return reparse_page(other, stop)
        finally:
            other.close()
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=1) as pool:
        assert pool.submit(resume).result() == 2
    assert conn.execute("SELECT COUNT(*) FROM resource_parse_audit").fetchone()[0] == 3


def test_repair_failure_backoff_and_explicit_cancellation_survive_new_owner(conn):
    from app.job_center.center import JobCenter
    from app.job_center.store import JobStore
    from types import SimpleNamespace
    store = JobStore(conn)
    owner = SimpleNamespace(store=store, _public=lambda result: result)
    first = JobCenter.enqueue_resource_reparse(owner)["job"]
    store.finish(first["id"], "failed", "parse failed")
    assert JobCenter.enqueue_resource_reparse(owner)["job"]["id"] == first["id"]
    with conn:
        conn.execute("UPDATE job_run SET updated_at='2001-01-01T00:00:00+00:00' WHERE id=?", (first["id"],))
    second = JobCenter.enqueue_resource_reparse(owner)["job"]
    assert second["id"] != first["id"]
    store.finish(second["id"], "cancelled", "cancelled by user")
    assert JobCenter.enqueue_resource_reparse(owner)["job"]["id"] == second["id"]


def test_offline_filename_keeps_unknown_season_instead_of_borrowing_caption_season():
    from app.services.resource_parsing import parse_download_link_structure
    parsed = parse_download_link_structure("沧元图 S03E99", "magnet:?xt=urn:btih:" + "f" * 40 + "&dn=沧元图.EP100.mkv")
    assert parsed.season is None and parsed.episodes == (100,) and parsed.season_guessed
    assert parsed.coverage_groups == ()


def test_offline_bare_claim_is_retained_but_never_automatically_submitted(conn, subscription):
    catalog = ResourceCatalog(conn)
    _, oid = catalog.ingest("pansou", "沧元图100.2160p", "magnet:?xt=urn:btih:" + "e" * 40)
    with conn:
        conn.execute("UPDATE resource_origin SET parser_version=0,structured_episodes_json='[]' WHERE id=?", (oid,))
    assert reparse_page(conn, threading.Event()) == 1
    source = conn.execute("SELECT * FROM resource_origin WHERE id=?", (oid,)).fetchone()
    assert source['structured_season'] is None and json.loads(source['structured_episodes_json']) == [100]
    catalog.classify_for_subscription(subscription)
    assert catalog.structured_search(229192, 'tv', 1, 100) == []


@pytest.mark.parametrize('title', ['沧元图 S01E100 预告', '沧元图 EP100 trailer'])
def test_structured_and_unknown_season_candidates_share_preview_exclusion(conn, subscription, title):
    catalog = ResourceCatalog(conn)
    catalog.ingest('telegram', title, 'https://115.com/s/preview')
    catalog.classify_for_subscription(subscription)
    candidates = catalog.structured_search(229192, 'tv', 1, 100)
    assert len(candidates) == 1
    assert candidates[0]['auto_excluded'] and not candidates[0]['high_confidence']


def test_previews_do_not_supply_automatic_numbering_date_evidence(conn, subscription):
    catalog = ResourceCatalog(conn)
    for ep in (63, 65):
        catalog.ingest('telegram', f'沧元图 S02E{ep} 预告', f'https://115.com/s/trailer{ep}', published_at='2001-01-01')
    assert catalog.alias_evidence(subscription, 2) == []


def test_invalid_legacy_alias_is_pending_in_projection_without_rewriting_history(conn, subscription):
    from app.routes.subscriptions import _alias_view
    from app.services.season_alias import AliasCandidate
    aliases = SeasonAliasStore(conn)
    aliases.record(229192, 2, {'candidate': AliasCandidate.plain(1, 0, None, 'old rule'),
        'state': 'active', 'reason': 'old evidence', 'matches': [], 'alternatives': []}, applied_by='user')
    with conn:
        conn.execute("UPDATE season_alias SET applied_by='auto',evidence_json='{}'")
    rows = aliases.list_for(229192)
    assert rows[0]['state'] == 'active' and rows[0]['applied_at']
    view = _alias_view(rows, effective=set(aliases.applied_map(229192)))
    assert not view['applied'] and view['state'] == 'pending'
    assert aliases.list_for(229192) == rows


def test_bare_claim_collected_before_subscription_is_later_qualified_without_reingest(conn):
    catalog = ResourceCatalog(conn)
    catalog.ingest('telegram', '沧元图100.2160p', 'https://115.com/s/before-subscription')
    assert catalog.structured_search(229192, 'tv', 1, 100) == []
    sub = {'id': 'later-subscription', 'title': '沧元图', 'tmdb_id': 229192, 'kind': 'tv', 'enabled': True}
    SubscriptionRepo(conn).add(sub)
    assert catalog.classify_for_subscription(sub) == 0
    candidates = catalog.structured_search(229192, 'tv', 1, 100)
    assert len(candidates) == 1 and candidates[0]['coverage_kind'] == 'unverified_episode'
    assert not candidates[0]['high_confidence']


def test_a_numeric_movie_title_is_not_changed_into_a_tv_identity(conn):
    catalog = ResourceCatalog(conn)
    catalog.ingest('telegram', '流浪地球2 2160p', 'https://115.com/s/numeric-movie')
    sub = {'id': 'movie2', 'title': '流浪地球2', 'tmdb_id': 101, 'kind': 'movie', 'enabled': True}
    assert catalog.classify_for_subscription(sub) == 1
    assert catalog.structured_search(101, 'movie', 0, 0)


def test_file_observation_qualifies_raw_claim_for_numbering_probe(conn, subscription):
    catalog = ResourceCatalog(conn)
    rid, oid = catalog.ingest('telegram', '沧元图100.2160p', 'https://115.com/s/observed-bare')
    from app.domain import resource_share_hash
    assert catalog.record_observed_season(resource_share_hash('https://115.com/s/observed-bare'), {3: [1]}, '真实视频文件', source='share_names')
    origin = conn.execute('SELECT structured_kind,structured_season FROM resource_origin WHERE id=?', (oid,)).fetchone()
    assert tuple(origin) == ('tv', 3)
    assert catalog.declared_seasons(subscription) == {3: 1}
    assert conn.execute('SELECT COUNT(*) FROM resource_episode_coverage').fetchone()[0] == 0


def test_media_detail_does_not_infer_an_air_date_from_a_task_or_a_file():
    from types import SimpleNamespace
    from app.contracts.api_console import LibraryEpisode
    from app.routes.library import _episode_rows

    # Deliberately stale legacy flags demonstrate that current dated evidence wins.
    cached = [
        {"season":1,"episode":1,"air_date":None,"aired":True},
        {"season":1,"episode":2,"air_date":"2099-01-01","aired":True},
        {"season":1,"episode":3,"air_date":"2000-01-01","aired":False},
    ]
    inventory = SimpleNamespace(episodes_for_item=lambda item:[{"season":1,"episode":5}])
    services = SimpleNamespace(library=lambda:inventory)
    result = _episode_rows(services, {"kind":"tv","tmdb_id":42}, {
        "cached":cached,
        "tasks":[{"id":"t4","season":1,"episode":4,"state":"transferring"}],
    })
    rows = {r["episode"]:LibraryEpisode.model_validate(r) for r in result}
    assert [(rows[i].airState,rows[i].aired) for i in range(1,6)] == [
        ("unknown",False), ("scheduled",False), ("due",True), ("unknown",False), ("unknown",False)]
    assert rows[1].status == "air_date_unknown"
    assert rows[4].status == "transferring" and rows[4].taskId == "t4"
    assert rows[5].status == "completed"
