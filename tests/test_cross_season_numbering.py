"""A duplicated season start must not authorize automatic cross-season delivery."""
import asyncio
from dataclasses import replace

import pytest

from app.contracts.episode_identity import IndexEntry, resolution_leaf, utc_stamp
from app.contracts.episode_metadata import ProviderGroup, ProviderSegment
from app.contracts.episode_source import OriginalFileObservation
from app.repositories import write_transaction
from app.services.episode_identity import EpisodeIdentityStore, EpisodeResolver
from app.services.episode_identity.candidates import proofs_for_target
from app.services.episode_identity.files import resolve_original_files
from app.services.episode_identity.source_store import EpisodeSourceStore
from app.services.gap_insights import alternate_numbers, numbering_audit
from test_episode_provider_publication import observation, published as published, republish, resolve
from test_episode_source_replacement import mismatch as mismatch
from test_episode_source_store import prepare


def publish_split(conn):
    value = observation()
    group = ProviderGroup("split", 7, 1, 10, (ProviderSegment("two", 1, tuple(
        replace(ep, order=i) for i, ep in enumerate(value.seasons[0].episodes[:10])
    )),), utc_stamp(), None)
    republish(conn, replace(value, groups=(group,)))


def test_group_overlap_and_continuous_tail_are_both_ambiguous(published):
    conn, _, claim, _ = published
    before = resolve(conn, claim)
    publish_split(conn)
    result = resolve(conn, replace(claim, episodes=(1, 10, 11, 22, 37)))
    assert result.status == "ambiguous" and not result.targets
    for number in result.claim.episodes:
        leaf = resolution_leaf(result, number)
        assert leaf.status == "ambiguous" and leaf.reason == "cross_season_numbering"
        assert not leaf.targets
    conn.execute("BEGIN")
    assert not EpisodeResolver(conn).validate(before)
    conn.rollback()
    for choice in (replace(claim, season=None, episodes=(53,)), replace(claim, season=1), replace(claim, mode="continuous")):
        assert resolve(conn, choice).status == "resolved"


def test_stale_target_and_original_files_require_an_exact_confirmation(published):
    conn, _, _, _ = published
    _, _, ids = prepare(published)
    store = EpisodeSourceStore(conn)
    with write_transaction(conn):
        original = store.claim(ids[0], episodes=(2,))
        proof = EpisodeResolver(conn).resolve(original)
        EpisodeIdentityStore(conn).record_resolution(proof)
        assert proofs_for_target(conn, proof.targets[0])
    publish_split(conn)
    with write_transaction(conn):
        assert not proofs_for_target(conn, proof.targets[0])
        claims = [store.claim(ids[0], episodes=(n,)) for n in (1, 2)]
        assert all(r.status == "ambiguous" and not r.targets for r in EpisodeResolver(conn).resolve_many(claims))
        files = [OriginalFileObservation(str(i), name, 100) for i, name in enumerate((
            "[GM-Team][国漫][沧元图 第2季][2026][01][HEVC][GB][4K].mp4",
            "沧元图 S02E02.mkv", "沧元图 EP02.mkv", "沧元图 S01E02.mkv",
        ))]
        results = resolve_original_files(conn, store.claim(ids[0]), files)
        assert [m.reason for m in results] == ["cross_season_numbering"] * 3 + ["resolved"]
        store.confirm(ids[0], expected_revision=1, mode="continuous", episodes=(2,))
        source = store.claim(ids[0], episodes=(2,))
        assert [m.state for m in resolve_original_files(conn, source, files[:2])] == ["ambiguous", "resolved"]


def cross_season_transfer(mismatch):
    r = mismatch
    with write_transaction(r.conn):
        series = r.conn.execute("SELECT * FROM episode_series WHERE primary_tmdb_id=901").fetchone()
        entries = [IndexEntry(scheme, season, a["episode"], a["episode_id"]) for a in r.conn.execute(
            "SELECT * FROM episode_external_alias WHERE tmdb_id=901 AND season=1"
        ) for scheme, season in (("seasonal", 2), ("continuous", 1))]
        manifest = {"sources": [{"tmdbId": 901, "expectedSeasons": [1], "receivedSeasons": [1],
                     "groupsComplete": True, "expectedEpisodeCounts": {"1": 2}, "receivedEpisodeCounts": {"1": 2}}],
                    "continuousComplete": True, "seasonalComplete": True}
        EpisodeIdentityStore(r.conn).publish(series["id"], series["revision"], entries, manifest=manifest, fetched_at=utc_stamp())
    assert alternate_numbers(r.conn, r.task) == []
    original = r.transfer["discovered_files"][0]
    name = "沧元图 S02E02.mkv"
    transfer = r.engine.store.update_transfer(r.transfer["id"], discovered_files=[
        {**original, "name": name, "path": r.transfer["target_dir"] + "/" + name},
    ])
    return transfer


def test_recovery_blocks_old_confirmation_before_contacting_drive(mismatch):
    r = mismatch
    transfer = cross_season_transfer(r)
    original = r.transfer["discovered_files"][0]
    recovery = r.engine.transfer_recovery
    review = recovery.review(r.task["id"])
    assert review.status == "blocked" and review.reason_code == "cross_season_numbering"
    assert not review.suggested_file_id and not review.can_replace_source
    with pytest.raises(ValueError, match="季号"):
        asyncio.run(recovery.confirm(r.task["id"], original["id"], task_version=r.task["updated_at"],
                                     transfer_version=transfer["updated_at"]))
    # A valid first-season file in the same pack still wins. The other
    # file cannot be adopted by submitting a stale suggestion directly.
    valid = "沧元图 S01E02.mkv"
    mixed = r.engine.store.update_transfer(transfer["id"], discovered_files=[
        *transfer["discovered_files"],
        {**original, "id": "valid", "name": valid, "path": transfer["target_dir"] + "/" + valid},
    ])
    assert recovery.review(r.task["id"]).suggested_file_id == "valid"
    with pytest.raises(ValueError, match="季号"):
        asyncio.run(recovery.local_adoption.adopt(r.task["id"], original["id"], task_version=r.task["updated_at"],
            transfer_version=mixed["updated_at"], asset_id="old", asset_version_id="old-version"))
    r.drive.assert_not_called()
    assert numbering_audit(r.conn, limit=1, offset=0) == {"total": 0, "items": []}


def test_pack_confirmation_only_extends_to_confirmed_siblings(published):
    conn, _, _, _ = published
    _, _, ids = prepare(published, "沧元图 [01-03 Fin]", url="magnet:?xt=urn:btih:" + "a"*40)
    store = EpisodeSourceStore(conn)
    files = [OriginalFileObservation(str(n), f"沧元图 [{n:02d}].mkv", 100) for n in (1, 2, 3, 4)]
    with write_transaction(conn):
        store.confirm(ids[0], expected_revision=1, mode="continuous")
        source = store.claim(ids[0], episodes=(2,))
        assert store.confirmed_coordinates(source) == {1, 2, 3}
        matches = resolve_original_files(conn, source, files)
        assert [m.state for m in matches[:3]] == ["resolved"] * 3
        assert matches[3].query.mode == "auto"
        assert len({m.episode_ids for m in matches[:3]}) == 3
        store.confirm(ids[0], expected_revision=2, mode="auto", episodes=(1,))
        assert store.confirmed_coordinates(source) == {2}
        assert resolve_original_files(conn, source, files)[0].state != "resolved"


def test_explicit_pack_replacement_stays_pinned(mismatch):
    from app.services.episode_identity.candidates import candidate_proof
    from test_episode_source_replacement import ALTERNATE

    r = mismatch
    transfer = cross_season_transfer(r)
    r.task = r.engine.store.set_fields(r.task["id"], failure_code="file_identity_unconfirmed")
    resource, origin = r.engine.resources.ingest("pansou", "沧元图 [01-02 Fin] 1080p", ALTERNATE)
    r.engine.resources.bind_work_identity(resource, r.sub)
    with write_transaction(r.conn):
        series = r.conn.execute("SELECT id FROM episode_series WHERE primary_tmdb_id=901").fetchone()[0]
        sources = EpisodeSourceStore(r.conn)
        statement, = sources.prepare(origin, series)
    recovery = r.engine.transfer_recovery
    versions = dict(task_version=r.task["updated_at"], transfer_version=transfer["updated_at"])
    assert recovery.review(r.task["id"]).confirmed_packs == []
    for selected in (None, "missing", resource):
        with pytest.raises(ValueError):
            recovery.replace_source(r.task["id"], confirmed_pack=selected, **versions)
    assert not r.conn.execute("SELECT 1 FROM pipeline_task WHERE replaces_task_id IS NOT NULL").fetchone()
    with write_transaction(r.conn):
        sources.confirm(statement, expected_revision=1, mode="continuous")
    review = recovery.review(r.task["id"])
    assert review.reason_code == "cross_season_numbering" and not review.can_replace_source
    assert review.confirmed_packs == [{"resource_id": resource, "title": "沧元图 [01-02 Fin] 1080p", "can_reuse": False}]
    with pytest.raises(ValueError, match="未找到可唯一复用"):
        recovery.replace_source(r.task["id"], confirmed_pack=resource, reuse_only=True, **versions)
    assert not r.conn.execute("SELECT 1 FROM pipeline_task WHERE replaces_task_id IS NOT NULL").fetchone()
    r.drive.assert_not_called()
    child = recovery.replace_source(r.task["id"], confirmed_pack=resource, **versions)
    assert recovery.review(r.task["id"]).confirmed_packs == []
    assert recovery.replace_source(r.task["id"], confirmed_pack=resource, **versions)["id"] == child["id"]
    with pytest.raises(ValueError):
        recovery.replace_source(r.task["id"], confirmed_pack="other", **versions)
    r.engine.resources.ingest("pansou", "沧元图 S01E02 4K", "magnet:?xt=urn:btih:" + "3"*40)
    asyncio.run(r.engine.search.run(child))
    candidate = r.engine.store.selected_candidate(child["id"])
    assert candidate["resource_id"] == resource
    with write_transaction(r.conn):
        candidate_proof(r.conn, child, candidate)
        sources.confirm(statement, expected_revision=2, mode="auto", episodes=(1,))
        with pytest.raises(ValueError):
            candidate_proof(r.conn, child, candidate)
    r.drive.assert_not_called()


@pytest.mark.parametrize("evidence_changed", [False, True])
def test_confirmed_sibling_reuses_single_completed_download(mismatch, evidence_changed):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from app.services.episode_identity.execution_files import settle_received_files, strictly_reusable_pack
    from test_episode_source_replacement import ALTERNATE

    r = mismatch
    transfer = cross_season_transfer(r)
    r.task = r.engine.store.set_fields(r.task["id"], failure_code="file_identity_unconfirmed")
    resource, origin = r.engine.resources.ingest("pansou", "沧元图 [01-02 Fin] 1080p", ALTERNATE)
    r.engine.resources.bind_work_identity(resource, r.sub)
    with write_transaction(r.conn):
        series = r.conn.execute("SELECT id FROM episode_series WHERE primary_tmdb_id=901").fetchone()[0]
        sources = EpisodeSourceStore(r.conn)
        statement, = sources.prepare(origin, series)
        sources.confirm(statement, expected_revision=1, mode="continuous")
    child = r.engine.transfer_recovery.replace_source(
        r.task["id"], task_version=r.task["updated_at"], transfer_version=transfer["updated_at"],
        confirmed_pack=resource,
    )
    client = SimpleNamespace(
        ensure_dir_id=AsyncMock(return_value="staging"), list=AsyncMock(return_value=[]),
        offload=AsyncMock(return_value={"provider_state": "pending", "provider_receive_id": "pack",
                                       "target_cid": "staging"}),
    )
    r.drive.return_value = ({"id": r.request.drive_id}, client)
    store = r.engine.store
    asyncio.run(r.engine.search.run(child))
    asyncio.run(r.engine._submit_transfer(store.get_task(child["id"])))
    job = store.get_transfer(store.get_task(child["id"])["transfer_job_id"])
    files = []
    for n in (1, 2):
        name = f"沧元图 [{n:02d}].mp4"
        files.append({"id": str(n), "name": name, "path": job["target_dir"] + "/" + name,
                      "size": 50000000, "pickcode": f"p{n}"})
    store.update_transfer(job["id"], state="completed", receive_phase="completed",
                          discovered_files=files, submit_result={"snapshotTruncated": False})
    r.engine.transfer._sync_reservation_outcome(child["id"])
    with write_transaction(r.conn):
        assert settle_received_files(r.conn, child["id"], checkpoint=lambda: None)
    old_sibling, _ = store.create_task(r.sub, 1, 1)
    context = r.engine._asset_delivery_context(old_sibling)
    from app.domain import TaskState
    store.transition(old_sibling["id"], TaskState.CANCELLED, "transfer", "测试等待替代任务")
    sibling, created = store.create_task(r.sub, 1, 1, replaces=(old_sibling["id"], context))
    assert created
    completed = store.get_transfer(job["id"])
    with write_transaction(r.conn):
        exact = strictly_reusable_pack(r.conn, sibling, completed["share_hash"], completed["drive_id"], completed["target_dir"])
        assert exact == (completed["id"], completed["updated_at"])
        # Simulate the durable pin written atomically by the scheduling API.
        binding = r.conn.execute(
            "SELECT e.series_id,b.episode_id FROM episode_task_binding b JOIN episode_identity e ON e.id=b.episode_id WHERE b.task_id=?",
            (sibling["id"],),
        ).fetchone()
        EpisodeIdentityStore(r.conn).record_event(binding["series_id"], "confirmed_pack_replacement", {
            "resource": resource, "share": completed["share_hash"], "replacement": sibling["id"],
            "episode": binding["episode_id"], "reuse": {"id": exact[0], "version": exact[1]},
        })
    sibling = store.get_task(sibling["id"])
    asyncio.run(r.engine.search.run(sibling))
    if evidence_changed:
        store.update_transfer(job["id"], discovered_files=[files[1]])
    count_before = r.conn.execute("SELECT count(*) FROM transfer_job").fetchone()[0]
    asyncio.run(r.engine._submit_transfer(store.get_task(sibling["id"])))
    assert r.conn.execute("SELECT count(*) FROM transfer_job").fetchone()[0] == count_before
    client.offload.assert_awaited_once()
    if evidence_changed:
        assert store.get_task(sibling["id"])["failure_code"] == "reuse_evidence_changed"
        return
    assert store.get_task(sibling["id"])["transfer_job_id"] == job["id"]
    with write_transaction(r.conn):
        assert settle_received_files(r.conn, sibling["id"], checkpoint=lambda: None)
    assert store.get_task(sibling["id"])["cloud_file_id"] == "1"
    assert store.get_task(child["id"])["cloud_file_id"] == "2"
    client.offload.assert_awaited_once()
