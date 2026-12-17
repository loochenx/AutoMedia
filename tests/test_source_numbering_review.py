from dataclasses import replace
from datetime import date, timedelta

import pytest

from app.contracts.episode_identity import EpisodeIdentityError
from app.resource_catalog import ResourceCatalog
from app.services.episode_identity import EpisodeResolver
from app.services.episode_identity.numbering_review import (
    approve, preview, revoke, work_preview,
)
from app.services.episode_identity.source_store import EpisodeSourceStore
from test_episode_provider_publication import observation,republish
from test_episode_provider_publication import published as published


def seed(published, *, offset=30, group="Example-Group", count=4):
    conn,series,_,_=published
    data = observation()
    days = [date(2026,6,18)+timedelta(days=7*i) for i in range(count)]
    episodes = tuple(replace(e,air_date=days[e.native.episode-offset-1].isoformat())
        if offset < e.native.episode <= offset+count else e for e in data.seasons[0].episodes)
    republish(conn,replace(data,seasons=(replace(data.seasons[0],episodes=episodes),)))
    resources = []
    catalog = ResourceCatalog(conn)
    for number,day in enumerate(days,1):
        resource,origin = catalog.ingest("rss",f"[{group}][国漫][沧元图 第2季][2026][{number:02}][GB][1080P]",
            f"https://115.com/s/{group}-{number}",published_at=day.isoformat())
        catalog.bind_resource_to_media(resource,tmdb_id=229192,media_kind="tv",title="沧元图",
            season=2,episodes=[number],coverage_kind="episode")
        conn.execute('BEGIN IMMEDIATE')
        statements = EpisodeSourceStore(conn).prepare(origin,series)
        conn.commit()
        assert len(statements)==1
        resources.append((resource,statements[0]))
    return resources


@pytest.mark.parametrize("offset",[30,53])
def test_review_is_scoped_bounded_and_does_not_enqueue(published, offset):
    conn,series,_,_=published
    resources=seed(published,offset=offset)
    conn.execute('BEGIN IMMEDIATE')
    resource,statement=resources[0]
    suggestions=work_preview(conn,229192)["proposals"]
    assert len(suggestions)==1
    token=preview(conn,resource,statement)["proposals"][0]["token"]
    assert conn.execute("SELECT count(*) FROM episode_numbering_review").fetchone()[0]==0
    assert approve(conn,resource,statement,token)=={"confirmed":4,"rematched":0,"transferAuthorized":False}
    assert conn.execute("SELECT count(*) FROM transfer_job").fetchone()[0]==0
    assert conn.execute("SELECT count(*) FROM pipeline_task").fetchone()[0]==0
    assert conn.execute("SELECT primary_tmdb_id FROM episode_series WHERE id=?",(series,)).fetchone()[0]==229192
    proofs=[EpisodeResolver(conn).resolve(EpisodeSourceStore(conn).claim(s)) for _,s in resources]
    assert [proof.matches[0].output.episode for proof in proofs]==list(range(1+offset,5+offset))
    assert all(p["alreadyConfirmed"] for p in preview(conn,resource,statement)["proposals"][0]["pairs"])
    with pytest.raises(EpisodeIdentityError,match="numbering_review_changed"):
        approve(conn,resource,statement,token)
    conn.rollback()


def test_outdated_evidence_rejected_and_revoked_rule_invalidates_proof(published):
    conn,_,_,_=published
    resources=seed(published)
    resource,statement=resources[0]
    conn.execute("BEGIN IMMEDIATE")
    source=EpisodeSourceStore(conn)
    stale=preview(conn,resource,statement)["proposals"][0]["token"]
    conn.execute("UPDATE episode_source_statement_head SET revision=revision+1 WHERE statement_id=?",(statement,))
    with pytest.raises(EpisodeIdentityError,match="numbering_review_changed"):
        approve(conn,resource,statement,stale)
    actual=preview(conn,resource,statement)["proposals"][0]["token"]
    approve(conn,resource,statement,actual)
    claim=source.claim(statement)
    proof=EpisodeResolver(conn).resolve(claim)
    from app.contracts.episode_source import OriginalFileObservation
    from app.services.episode_identity.files import resolve_original_files
    good=OriginalFileObservation("one","[Example-Group][国漫][沧元图 第2季][2026][01][GB][1080P].mkv",100,None)
    wrong=replace(good,file_id="two",original_relative_path=good.original_relative_path.replace("Example-Group","Other-Group"))
    first,second=resolve_original_files(conn,claim,[good,wrong])
    assert first.state=="resolved" and first.episode_ids==proof.targets
    assert second.state=="conflict"
    assert revoke(conn,229192,actual) == {"revoked":4}
    assert not EpisodeResolver(conn).validate(proof)
    conn.rollback()


def test_approval_parks_the_actual_bound_task_without_dispatch(tmp_path):
    from current_pipeline import engine_for, movie_subscription
    from app.services.episode_identity.metadata_store import EpisodeMetadataStore
    from app.services.episode_identity.publication import publish_observations

    conn,engine=engine_for(tmp_path)
    sub={**movie_subscription("numbering-review"),"title":"沧元图","original_title":None,
         "kind":"tv","tmdb_id":229192,"category":"动漫","season":1}
    engine.subscription_repo.add(sub)
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        EpisodeMetadataStore(conn).save(observation(),expected_revision=0)
        publish_observations(conn,229192)
    series=conn.execute("SELECT id FROM episode_series").fetchone()[0]
    resources=seed((conn,series,None,None))
    wanted,_=engine.store.create_task(sub,1,31)
    unrelated,_=engine.store.create_task(sub,1,7)
    for t in (wanted,unrelated):
        engine.store.set_fields(t["id"],state="waiting_resource")
    conn.execute("BEGIN IMMEDIATE")
    resource,statement=resources[0]
    token=preview(conn,resource,statement)["proposals"][0]["token"]
    result=approve(conn,resource,statement,token)
    assert result["rematched"]==1 and not result["transferAuthorized"]
    candidate,=engine.store.candidates(wanted["id"])
    assert candidate["auto_excluded"]
    assert engine.store.get_task(wanted["id"])["state"]=="awaiting_selection"
    assert engine.store.get_task(unrelated["id"])["state"]=="waiting_resource"
    assert conn.execute("SELECT count(*) FROM transfer_job").fetchone()[0]==0
    assert revoke(conn,229192,token)=={"revoked":4}
    assert engine.store.get_task(wanted["id"])["state"]=="waiting_resource"
    assert not engine.store.candidates(wanted["id"])
    conn.rollback()
    assert engine.store.get_task(wanted["id"])["state"]=="waiting_resource"
    assert not engine.store.candidates(wanted["id"])


def test_explicit_selection_authorizes_only_the_current_reviewed_source(tmp_path):
    from current_pipeline import engine_for, movie_subscription
    from app.services.episode_identity.candidates import candidate_proof
    from app.services.episode_identity.metadata_store import EpisodeMetadataStore
    from app.services.episode_identity.publication import publish_observations

    conn, engine = engine_for(tmp_path)
    sub = {**movie_subscription("numbering-select"), "title": "沧元图", "original_title": None,
           "kind": "tv", "tmdb_id": 229192, "category": "动漫", "season": 1}
    engine.subscription_repo.add(sub)
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        EpisodeMetadataStore(conn).save(observation(), expected_revision=0)
        publish_observations(conn, 229192)
    series = conn.execute("SELECT id FROM episode_series").fetchone()[0]
    resources = seed((conn, series, None, None))
    task, _ = engine.store.create_task(sub, 1, 31)
    task_id = task["id"]
    engine.store.set_fields(task_id, state="waiting_resource")
    resource, statement = resources[0]
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        token = preview(conn, resource, statement)["proposals"][0]["token"]
        assert approve(conn, resource, statement, token)["rematched"] == 1
    candidate, = engine.store.candidates(task_id)
    candidate_id = candidate["id"]
    assert candidate["requires_numbering_confirmation"]
    for force in (False, True):
        with pytest.raises(ValueError, match="请单独确认提交"):
            engine.store.select_candidate(task_id, candidate_id, force=force)
    assert engine.store.get_task(task_id)["state"] == "awaiting_selection"
    assert engine.store.selected_candidate(task_id) is None
    digest = conn.execute("SELECT origin_evidence_sha256 FROM resource_candidate WHERE id=?", (candidate_id,)).fetchone()[0]
    with conn:
        conn.execute("UPDATE resource_candidate SET origin_evidence_sha256=? WHERE id=?", ("changed", candidate_id))
    with pytest.raises(ValueError, match="资源编号尚未对应"):
        engine.store.select_candidate(task_id, candidate_id, confirm_reviewed_numbering=True)
    assert engine.store.selected_candidate(task_id) is None
    with conn:
        conn.execute("UPDATE resource_candidate SET origin_evidence_sha256=? WHERE id=?", (digest, candidate_id))
    result = engine.store.select_candidate(task_id, candidate_id, confirm_reviewed_numbering=True)
    assert result["state"] == "pending_transfer"
    assert result["selected_candidate_id"] == result["forced_candidate_id"] == candidate_id
    assert conn.execute("SELECT count(*) FROM transfer_job").fetchone()[0] == 0
    raw_candidate = dict(conn.execute("SELECT * FROM resource_candidate WHERE id=?", (candidate_id,)).fetchone())
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        assert candidate_proof(conn, result, raw_candidate).matches[0].output.episode == 31
        unpinned = {**result, "forced_candidate_id": None}
        with pytest.raises(EpisodeIdentityError, match="requires_explicit_source"):
            candidate_proof(conn, unpinned, raw_candidate)


@pytest.mark.parametrize("scenario", ["matched", "partial", "different_file", "changed_numbering"])
def test_original_acquisition_preview_uses_current_numbering_without_writes(
    tmp_path, monkeypatch, scenario,
):
    import asyncio
    from dataclasses import asdict
    import json
    from pathlib import PurePosixPath
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.application.transfer_recovery import PRIOR_ACQUISITION
    from app.contracts.episode_identity import digest
    from app.domain import resource_share_hash
    from app.services.episode_identity.metadata_store import EpisodeMetadataStore
    from app.services.episode_identity.publication import publish_observations
    from app.services.episode_identity.submission import ProviderSubmission
    from app.services.pan115 import CloudFile
    from current_pipeline import engine_for, movie_subscription

    conn, engine = engine_for(tmp_path)
    sub = {
        **movie_subscription("old-download"), "title": "沧元图", "original_title": None,
        "kind": "tv", "tmdb_id": 229192, "category": "动漫", "season": 1,
    }
    engine.subscription_repo.add(sub)
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        EpisodeMetadataStore(conn).save(observation(), expected_revision=0)
        publish_observations(conn, 229192)
    series = conn.execute("SELECT id FROM episode_series").fetchone()[0]
    resources = seed((conn, series, None, None), offset=53)
    task, _ = engine.store.create_task(sub, 1, 54)
    original, _ = engine.store.create_task(sub, 1, 1)
    task_id = task["id"]
    engine.store.set_fields(task_id, state="waiting_resource")
    resource, statement = resources[0]
    timing = "2026-12-15T09:00:00+00:00"
    context = engine._asset_delivery_context(original)
    url = "https://115.com/s/Example-Group-1"
    source_hash = resource_share_hash(url)
    transfer = engine.store.find_or_create_transfer(
        original["id"], url, context.drive_id, context.transfer_target_dir,
    )
    filename = "[Example-Group][国漫][沧元图 第2季][2026][01][GB][1080P].mkv"
    folder = str(PurePosixPath(context.transfer_target_dir) / "attempt-a")
    file = dict(id="synthetic-file", name=filename, path=folder + "/" + filename, size=10, pickcode="mock-pc")
    engine.store.update_transfer(
        transfer["id"], state="completed", receive_phase="completed", submitted_at=timing,
        discovered_files=[file], submit_result={"snapshotTruncated": scenario == "partial"},
    )
    engine.store.set_fields(original["id"], state="cancelled")
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        claim = EpisodeSourceStore(conn).claim(statement)
        original_proof = {"claim": asdict(claim)}
        frozen = ProviderSubmission(url, context.drive_id, context.transfer_target_dir, "share", ())
        conn.execute(
            """INSERT INTO delivery_reservation
                (id,root_id,binding_version,drive_id,identity_key,media_kind,tmdb_id,season,episode,
                 version_intent,chosen_source_sha256,owner_task_id,phase,transfer_job_id,
                 submit_attempt_count,created_at,updated_at)
               VALUES ('old-reservation',?,?,?,'historical-fixture','tv',229192,1,1,'default',?,?,
                       'completed',?,1,?,?)""",
            (context.root_id, context.binding_version, context.drive_id, source_hash,
             original["id"], transfer["id"], timing, timing),
        )
        conn.execute(
            "INSERT INTO delivery_transfer_submit_guard VALUES (?,'old-reservation',?)",
            (transfer["id"], timing),
        )
        conn.execute(
            """INSERT INTO episode_transfer_submission VALUES (?,?,?,?,?,1,?,?,?,NULL)""",
            (transfer["id"], original["id"], resource, context.drive_id, source_hash,
             digest(asdict(frozen)), json.dumps(original_proof), digest(original_proof)),
        )
        token = preview(conn, resource, statement)["proposals"][0]["token"]
        assert approve(conn, resource, statement, token)["rematched"] == 1
    candidate, = engine.store.candidates(task_id)
    engine.store.select_candidate(task_id, candidate["id"], confirm_reviewed_numbering=True)
    engine.store.set_fields(task_id, state="failed", failure_stage="transfer", failure_code=PRIOR_ACQUISITION)

    async def listing(path, **kwargs):
        assert path == folder
        assert kwargs["fresh"] and kwargs["strict"]
        if scenario == "changed_numbering":
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                revoke(conn, 229192, token)
        return [
            CloudFile(file["id"], filename, file["path"], 11 if scenario == "different_file" else 10,
                      False, pickcode="mock-pc"),
        ]

    fake_drive = SimpleNamespace(list=AsyncMock(side_effect=listing), offload=AsyncMock())
    monkeypatch.setattr(engine, "_drive", lambda identifier: ({}, fake_drive))
    recovery = engine.transfer_recovery
    assert recovery.review(task_id).reason_code == PRIOR_ACQUISITION
    history = engine.store.get_task(original["id"])
    old_evidence = engine.store.get_transfer(transfer["id"])
    if scenario in {"different_file", "changed_numbering"}:
        with pytest.raises(ValueError):
            asyncio.run(recovery.inspect_remote(task_id))
    else:
        result = asyncio.run(recovery.inspect_remote(task_id))
        assert result.status == ("matched" if scenario == "matched" else "unmatched")
        assert result.matched_file_name == (filename if scenario == "matched" else None)
    if scenario == "matched":
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from app.routes.tasks import create_router

        api = FastAPI()
        api.include_router(create_router(SimpleNamespace(api_pipeline=engine)))
        with TestClient(api) as client:
            response = client.get(f"/tasks/{task_id}/transfer-files?verify=true")
        assert response.status_code == 200, response.text
        assert response.json()["remoteCheck"]["matchedFileName"] == filename
        assert not response.json()["files"]
        assert "mock-pc" not in response.text
    assert fake_drive.list.await_count == int(scenario != "partial") + int(scenario == "matched")
    fake_drive.offload.assert_not_awaited()
    assert engine.store.get_task(original["id"]) == history
    assert engine.store.get_transfer(transfer["id"]) == old_evidence
    assert not conn.execute("SELECT 1 FROM asset_delivery_receipt").fetchone()
