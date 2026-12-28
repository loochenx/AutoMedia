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
    for t in (wanted,unrelated):
        engine.store._add_event_locked(t["id"],sub["id"],"resource_numbering","searching","waiting_resource","需核对编号")
    # The native work token is not authority for a different/changed task.
    # Force the test event to be newest, even if task creation shares a timestamp.
    conn.execute("UPDATE pipeline_event SET created_at='2099-12-31' WHERE stage='resource_numbering'")
    from app.job_center.decision_inbox import decision_page
    inbox = decision_page(conn, "", "all", 50, None)
    assert [item["id"] for item in inbox["items"]] == ["media:" + wanted["id"]]
    assert inbox["items"][0]["reason"] == "episode_mapping"
    from app.application.subscription_queries import SubscriptionQueries
    from app.services.episode_gap_query import gap_page
    from app.job_center.read_model import JobReadModel
    from app.job_center.store import JobStore
    from app.pipeline_store import iso
    jobs = JobReadModel(conn, JobStore(conn), tasks=engine.store)
    conn.executemany("""INSERT OR REPLACE INTO tmdb_episode_cache
        (tmdb_id,season,episode,air_date,aired,fetched_at) VALUES (229192,1,?,'2025-01-01',1,?)""",
        [(n, iso()) for n in (7, 31)])

    def check_views(expected):
        assert jobs.summary()["attentionCount"] == len(expected)
        assert {row["episode"] for row in jobs.list(states=["waiting_user"])["items"]} == expected
        page = gap_page(conn, engine.snapshots, limit=100, offset=0, group="all")
        gaps = {row["episode"]: row for row in page["items"]}
        detail = SubscriptionQueries(conn, lambda: engine.config).detail(
            sub["id"], jobs=jobs, prewarm_state=lambda *_: {}, refresh_state=lambda *_: {})
        episodes = {row["episode"]: row for row in detail["episodes"]}
        for task in (wanted, unrelated):
            number = task["episode"]
            actionable = number in expected
            key = "media:" + task["id"]
            assert decision_page(conn, "", "all", 1, None, decision_id=key)["total"] == int(actionable)
            assert gaps[number]["requiresDecision"] == actionable
            assert gaps[number]["decisionLabel"] == ("核对剧集编号" if actionable else None)
            reason = "source_numbering" if actionable else "no_verified_resource"
            assert jobs.detail(key)["resourceWait"]["reason"] == episodes[number]["resourceWait"]["reason"] == reason

    check_views({31})
    conn.execute("SAVEPOINT expire_evidence")
    conn.execute("UPDATE episode_provider_snapshot SET fetched_at='2000-01-01T00:00:00+00:00'")
    check_views(set())
    conn.execute("ROLLBACK TO expire_evidence")
    conn.execute("RELEASE expire_evidence")
    from app.services.episode_identity.resource_view import resource_resolution_page
    context=resource_resolution_page(conn,resource).items[0].pendingDecision
    assert context is not None and context.id=="media:"+wanted["id"] and context.proposalToken==token
    # Same release, but no pending task bound to that declared episode.
    assert resource_resolution_page(conn,resources[1][0]).items[0].pendingDecision is None
    revision=engine.store.get_task(wanted["id"])["updated_at"]
    for scope in ((wanted["id"],"old"),(unrelated["id"],engine.store.get_task(unrelated["id"])["updated_at"])):
        with pytest.raises(EpisodeIdentityError,match="numbering_review_changed"):
            approve(conn,resource,statement,token,decision=scope)
    assert conn.execute("SELECT count(*) FROM episode_numbering_review").fetchone()[0]==0
    result=approve(conn,resource,statement,token,decision=(wanted["id"],revision))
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


@pytest.mark.parametrize("inactive", [None, "pause", "scope", "archive"])
def test_explicit_selection_authorizes_only_the_current_reviewed_source(tmp_path, inactive):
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
    if inactive:
        from app.application.subscription_commands import SubscriptionCommands
        from app.job_center.decision_inbox import decision_page
        revision = engine.store.get_task(task_id)["updated_at"]
        commands = SubscriptionCommands(conn)
        if inactive == "archive":
            commands.archive(sub["id"])
        else:
            commands.update_native(sub["id"], {"enabled": False} if inactive == "pause" else {"startEpisode": 40})
        assert not decision_page(conn, "", "all", 10, None)["items"]
        for expected in [revision, None]:
            with pytest.raises(ValueError, match="订阅已暂停"):
                engine.store.select_candidate(task_id, candidate_id, confirm_reviewed_numbering=True,
                                              expected_decision_at=expected)
        assert engine.store.get_task(task_id)["updated_at"] != revision
        assert engine.store.selected_candidate(task_id) is None
        return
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
    revision = engine.store.get_task(task_id)["updated_at"]
    with pytest.raises(ValueError, match="这项待办已变化"):
        engine.store.select_candidate(task_id, candidate_id, confirm_reviewed_numbering=True, expected_decision_at="old")
    assert engine.store.selected_candidate(task_id) is None
    result = engine.store.select_candidate(task_id, candidate_id, confirm_reviewed_numbering=True, expected_decision_at=revision)
    with pytest.raises(ValueError, match="这项待办已变化"):
        engine.store.select_candidate(task_id, candidate_id, confirm_reviewed_numbering=True, expected_decision_at=revision)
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


@pytest.mark.parametrize("scenario", ["matched", "partial", "different_file", "changed_numbering", "stale_on_confirm"])
def test_original_acquisition_preview_uses_current_numbering_without_writes(
    tmp_path, monkeypatch, scenario,
):
    import asyncio
    from dataclasses import asdict
    import json
    from pathlib import PurePosixPath
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.application.delivery_reservation import DeliveryReservationError, DeliveryReservationService
    from app.application.transfer_recovery import PRIOR_ACQUISITION
    from app.contracts.delivery_reservation import ReservationRequest
    from app.services.episode_identity.candidates import candidate_proof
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
    if scenario == "partial":
        assert "S01E01" in candidate["prior_download_warning"]
        from app.job_center.decision_inbox import decision_page
        from app.application.subscription_attention import watch_reasons
        assert candidate["selection_block_reason"] == candidate["prior_download_warning"]
        assert watch_reasons(conn, [task_id]) == {task_id: "no_selectable_source"}
        assert not decision_page(conn, "", "all", 1, None, decision_id="media:" + task_id)["items"]
        # Stored ranking copy is only a hint; deleting it cannot make the original guard disappear.
        with conn:
            conn.execute("UPDATE resource_candidate SET match_reasons_json='[]' WHERE id=?", (candidate["id"],))
        assert engine.store.candidates(task_id)[0]["requires_numbering_confirmation"]
        assert watch_reasons(conn, [task_id]) == {task_id: "no_selectable_source"}
        with pytest.raises(ValueError, match="历史清单不完整"):
            engine.store.select_candidate(task_id, candidate["id"], confirm_reviewed_numbering=True)
        # Simulate a complete manifest at selection, later truncated during recovery.
        engine.store.update_transfer(transfer["id"], submit_result={"snapshotTruncated": False})
    selected = engine.store.select_candidate(task_id, candidate["id"], confirm_reviewed_numbering=True)
    if scenario == "partial":
        engine.store.update_transfer(transfer["id"], submit_result={"snapshotTruncated": True})
    with conn:
        conn.execute("BEGIN")
        needed = candidate_proof(conn, selected, engine.store.selected_candidate(task_id))
    service = DeliveryReservationService(conn)
    reservation = service.reserve(
        ReservationRequest(task_id, context.root_id, context.binding_version, context.drive_id,
                           "tv", 229192, 1, 54, source_hash),
        identity_proof=needed,
    ).reservation
    placeholder = engine.store.find_or_create_transfer(
        task_id, url, context.drive_id, context.transfer_target_dir, reuse_completed=False,
    )
    service.bind_transfer(reservation.id, task_id, placeholder["id"])
    from datetime import datetime, timezone
    with pytest.raises(DeliveryReservationError, match=PRIOR_ACQUISITION):
        service.authorize_submit(
            reservation.id, task_id, "fixture-no-submit",
            lease_until=datetime.now(timezone.utc) + timedelta(minutes=2),
        )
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
    # The daily/exact-only route must never use the ordinary directory verification
    # path, including on refresh or when a client mistakenly POSTs to it.
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.routes.tasks import create_router

    exact_app = FastAPI()
    exact_app.include_router(create_router(SimpleNamespace(api_pipeline=engine)))
    endpoint = f"/tasks/{task_id}/prior-file-preflight"
    changes = conn.total_changes
    with TestClient(exact_app) as http:
        view = http.get(endpoint)
        assert view.status_code == 200
        assert http.get(endpoint).json() == view.json()
        assert view.json()["canImport"] is False
        assert view.json()["localCandidate"] is (scenario != "partial")
        assert view.json()["reasonCode"] == (
            "no_local_candidate" if scenario == "partial" else "original_account_unproven"
        )
        assert "reuseToken" not in view.json() and "mock-pc" not in view.text
        assert http.post(endpoint, json={"operationId": "unexpected"}).status_code == 405
    fake_drive.list.assert_not_awaited()
    fake_drive.offload.assert_not_awaited()
    assert conn.total_changes == changes
    if scenario == "matched":
        from app.application.transfer_evidence import receipt, save_receipt
        # Even excellent local provenance must not activate the directory reader.
        account, cid = "a" * 64, "10101"
        original_selection = conn.execute("SELECT selected_file_ids_json FROM transfer_job WHERE id=?",
                                          (transfer["id"],)).fetchone()[0]

        def preflight(code):
            changes = conn.total_changes
            with TestClient(exact_app) as http:
                response = http.get(endpoint)
                assert response.status_code == 200
                assert response.json() == http.get(endpoint).json()
                assert response.json()["localCandidate"] is True
                assert response.json()["canImport"] is False
                assert response.json()["reasonCode"] == code
                assert set(response.json()) == {"localCandidate", "canImport", "reasonCode", "reason"}
                for secret in (account, cid, "mock-pc", "synthetic-file", "different-selection"):
                    assert secret not in response.text
            assert conn.total_changes == changes

        conn.execute("SAVEPOINT test_bound_attempt")
        try:
            conn.execute("UPDATE transfer_job SET provider_target_cid=? WHERE id=?", (cid, transfer["id"]))
            # The request can be accepted for the same transfer ID and attempt
            # but a different file selection. Restoring the original local file
            # proof must not transplant that other operation's account binding.
            conn.execute("UPDATE transfer_job SET selected_file_ids_json=? WHERE id=?",
                         ('["different-selection"]', transfer["id"]))
            save_receipt(conn, transfer["id"], timing, cid,
                         receipt("prepared", reason="prepared"), timing, account)
            save_receipt(conn, transfer["id"], timing, cid, receipt("accepted"), timing)
            conn.execute("UPDATE transfer_job SET selected_file_ids_json=? WHERE id=?",
                         (original_selection, transfer["id"]))
            preflight("original_account_unproven")

            # Build a correctly frozen receipt in this synthetic fixture only.
            conn.execute("DELETE FROM transfer_request_evidence WHERE transfer_id=?", (transfer["id"],))
            save_receipt(conn, transfer["id"], timing, cid,
                         receipt("prepared", reason="prepared"), timing, account)
            save_receipt(conn, transfer["id"], timing, cid, receipt("accepted"), timing)
            preflight("exact_reader_unavailable")
            for statement, args in (
                ("UPDATE transfer_request_evidence SET operation_sha256=? WHERE transfer_id=?", ("f" * 64, transfer["id"])),
                ("UPDATE transfer_request_evidence SET target_cid=? WHERE transfer_id=?", ("99999", transfer["id"])),
                ("UPDATE transfer_job SET provider_target_cid=? WHERE id=?", ("99999", transfer["id"])),
                ("UPDATE transfer_job SET provider_target_cid=NULL WHERE id=?", (transfer["id"],)),
                ("UPDATE transfer_request_evidence SET account_key=NULL WHERE transfer_id=?", (transfer["id"],)),
            ):
                conn.execute("SAVEPOINT altered_frozen_scope")
                try:
                    conn.execute(statement, args)
                    preflight("original_account_unproven")
                finally:
                    conn.execute("ROLLBACK TO altered_frozen_scope")
                    conn.execute("RELEASE altered_frozen_scope")
                preflight("exact_reader_unavailable")
            # The original accepted response must not be assigned to a later attempt.
            conn.execute("UPDATE transfer_request_evidence SET attempt_at='other-attempt' WHERE transfer_id=?",
                         (transfer["id"],))
            preflight("original_account_unproven")
            conn.execute("UPDATE delivery_reservation SET submit_attempt_count=1 WHERE id=?", (reservation.id,))
            preflight("placeholder_changed")
        finally:
            conn.execute("ROLLBACK TO test_bound_attempt")
            conn.execute("RELEASE test_bound_attempt")
        fake_drive.list.assert_not_awaited()
        fake_drive.offload.assert_not_awaited()
    if scenario in {"different_file", "changed_numbering"}:
        with pytest.raises(ValueError):
            asyncio.run(recovery.inspect_remote(task_id))
    else:
        result = asyncio.run(recovery.inspect_remote(task_id))
        should_match = scenario in {"matched", "stale_on_confirm"}
        assert result.status == ("matched" if should_match else "unmatched")
        assert result.matched_file_name == (filename if should_match else None)
        assert bool(result.reuse_token) is should_match
    if scenario in {"matched", "stale_on_confirm"}:
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from app.routes.tasks import create_router

        api = FastAPI()
        api.include_router(create_router(SimpleNamespace(api_pipeline=engine)))
        with TestClient(api) as client:
            response = client.get(f"/tasks/{task_id}/transfer-files?verify=true")
            assert response.status_code == 200, response.text
            assert response.json()["remoteCheck"]["matchedFileName"] == filename
            assert response.json()["remoteCheck"]["reuseToken"] == result.reuse_token
            assert not response.json()["files"]
            assert "mock-pc" not in response.text
            endpoint = f"/tasks/{task_id}/confirm-prior-file"
            body = dict(operationId="fixture-reuse-a", reuseToken=result.reuse_token)
            if scenario == "stale_on_confirm":
                with conn:
                    conn.execute("BEGIN IMMEDIATE")
                    revoke(conn, 229192, token)
                assert client.post(endpoint, json=body).status_code == 409
            else:
                assert client.post(endpoint, json={**body, "reuseToken": "e" * 64}).status_code == 409
                accepted = client.post(endpoint, json=body)
                assert accepted.status_code == 202, accepted.text
                assert accepted.json()["state"] == "pending_organize"
                assert client.post(endpoint, json=body).json() == accepted.json()
                assert client.post(endpoint, json={**body, "operationId": "different-id"}).status_code == 409
        if scenario == "matched":
            assert engine.store.get_transfer(placeholder["id"])["state"] == "cancelled"
            assert engine.store.get_task(task_id)["transfer_job_id"] == transfer["id"]
            after = service.get(reservation.id)
            assert after.phase == "completed" and after.submit_attempt_count == 0
            with conn:
                conn.execute("BEGIN")
                from app.services.episode_identity.execution_files import validated_output_task
                queued = engine.store.get_task(task_id)
                assert validated_output_task(conn, queued)["episode"] == 54
    assert fake_drive.list.await_count == int(scenario != "partial") + int(scenario in {"matched", "stale_on_confirm"}) + int(scenario == "matched")
    fake_drive.offload.assert_not_awaited()
    assert engine.store.get_task(original["id"]) == history
    assert engine.store.get_transfer(transfer["id"]) == old_evidence
    assert (conn.execute("SELECT count(*) FROM episode_prior_download_reuse").fetchone()[0]
            == int(scenario == "matched"))
    assert not conn.execute("SELECT 1 FROM asset_delivery_receipt").fetchone()

    if scenario == "matched":
        from pathlib import Path
        from app.application.pipeline_asset_delivery import deliver_pipeline_asset
        from app.config import AppPaths

        # Resume through a fresh application stage using the persisted reuse
        # proof, not the preview object or the HTTP request's connection state.
        item = CloudFile(file["id"], filename, file["path"], 10, False, pickcode="mock-pc")

        async def browse(directory, **_):
            assert not conn.in_transaction
            return [item] if str(PurePosixPath(item.path).parent) == directory else []

        async def move(fid, directory):
            assert fid == item.id and not conn.in_transaction
            item.path = str(PurePosixPath(directory) / item.name)

        async def rename(fid, name):
            assert fid == item.id and not conn.in_transaction
            item.name = name
            item.path = str(PurePosixPath(item.path).with_name(name))

        organizer_drive = SimpleNamespace(
            list=AsyncMock(side_effect=browse),
            ensure_dir_id=AsyncMock(side_effect=lambda path: path),
            get_dir_id=AsyncMock(side_effect=lambda path: path),
            invalidate_directory_cache=lambda _cid: None,
            rename_file=AsyncMock(side_effect=rename),
            move_file_id=AsyncMock(side_effect=move),
            delete_file_id=AsyncMock(),
            offload=AsyncMock(),
        )
        old_stage = engine.organize
        resumed = type(old_stage)(replace(
            old_stage.dependencies, drive=lambda _: ({"id": context.drive_id}, organizer_drive),
        ))
        asyncio.run(resumed.run(engine.store.get_task(task_id)))
        assert engine.store.get_task(task_id)["state"] == "pending_strm"
        local = deliver_pipeline_asset(
            conn, task_id, config_getter=lambda: engine.config,
            drives_getter=engine.drive_repo.fetch_all, signing_key_path=AppPaths.STRM_KEY,
        )
        assert Path(local).is_file()
        receipt = conn.execute(
            "SELECT * FROM asset_delivery_receipt WHERE task_id=?", (task_id,),
        ).fetchone()
        assert receipt["cloud_file_id"] == file["id"]
        assert engine.store.get_task(task_id)["state"] == "completed"
        assert "S01E54" in item.name and "S02E01" not in item.name
        assert engine.store.get_task(original["id"]) == history
        assert engine.store.get_transfer(transfer["id"]) == old_evidence
        organizer_drive.offload.assert_not_awaited()
        organizer_drive.delete_file_id.assert_not_awaited()


def test_reviewed_numbering_is_revalidated_through_organize_boundary(tmp_path):
    from datetime import datetime, timezone

    from app.application.delivery_reservation import DeliveryReservationService
    from app.contracts.delivery_reservation import ReservationRequest
    from app.domain import resource_share_hash
    from app.services.episode_identity.candidates import candidate_proof
    from app.services.episode_identity.execution_files import settle_received_files, validated_output_task
    from app.services.episode_identity.metadata_store import EpisodeMetadataStore
    from app.services.episode_identity.publication import publish_observations
    from current_pipeline import engine_for, movie_subscription

    conn, engine = engine_for(tmp_path)
    sub = {
        **movie_subscription("organize-reviewed"), "title": "沧元图", "original_title": None,
        "kind": "tv", "tmdb_id": 229192, "category": "动漫", "season": 1,
    }
    engine.subscription_repo.add(sub)
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        EpisodeMetadataStore(conn).save(observation(), expected_revision=0)
        publish_observations(conn, 229192)
    series = conn.execute("SELECT id FROM episode_series").fetchone()[0]
    resource, statement = seed((conn, series, None, None), offset=53)[0]
    task, _ = engine.store.create_task(sub, 1, 54)
    task_id = task["id"]
    engine.store.set_fields(task_id, state="waiting_resource")
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        token = preview(conn, resource, statement)["proposals"][0]["token"]
        assert approve(conn, resource, statement, token)["rematched"] == 1
    candidate, = engine.store.candidates(task_id)
    task = engine.store.select_candidate(task_id, candidate["id"], confirm_reviewed_numbering=True)
    assert task["state"] == "pending_transfer"
    context = engine._asset_delivery_context(task)
    stored = engine.store.selected_candidate(task_id)
    with conn:
        conn.execute("BEGIN")
        proof = candidate_proof(conn, task, stored)
    url = stored["transfer_url"]
    service = DeliveryReservationService(conn)
    decision = service.reserve(
        ReservationRequest(task_id, context.root_id, context.binding_version, context.drive_id,
                           "tv", 229192, 1, 54, resource_share_hash(url)),
        identity_proof=proof,
    )
    tid = engine.store.find_or_create_transfer(task_id, url, context.drive_id, context.transfer_target_dir)["id"]
    service.bind_transfer(decision.reservation.id, task_id, tid)
    deadline = datetime.now(timezone.utc) + timedelta(minutes=3)
    assert service.authorize_submit(decision.reservation.id, task_id, "mock-worker", lease_until=deadline).action == "submit_once"
    filename = "[Example-Group][国漫][沧元图 第2季][2026][01][GB][1080P].mkv"
    engine.store.update_transfer(
        tid, state="completed", receive_phase="completed", submit_result={"snapshotTruncated": False},
        discovered_files=[dict(id="file", name=filename, path=context.transfer_target_dir + "/" + filename,
                               size=10, pickcode="synthetic")],
    )
    service.record_outcome(decision.reservation.id, tid, "2d0d3b78-11fe-44d8-a16f-bcc5f3405ad1", "completed")
    engine.store.set_fields(task_id, state="transferring")
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        assert settle_received_files(conn, task_id, checkpoint=lambda: None)
    task = engine.store.get_task(task_id)
    assert task["state"] == "pending_organize"
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        output = validated_output_task(conn, task)
        assert (output["tmdb_id"], output["season"], output["episode"]) == (229192, 1, 54)
        revoke(conn, 229192, token)
        with pytest.raises(EpisodeIdentityError, match="original_file_mapping_changed"):
            validated_output_task(conn, task)


def test_tv_upgrade_proof_pins_unique_manifest_file_without_subscription(published):
    from app.application.upgrade_episode_proof import exact_episode_file

    conn, _, _, _ = published
    resource, statement = seed(published)[0]
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        token = preview(conn, resource, statement)["proposals"][0]["token"]
        approve(conn, resource, statement, token)
        claim = EpisodeSourceStore(conn).claim(statement)
        resolution = EpisodeResolver(conn).resolve(claim)
        episode_id, = resolution.targets
        manifest = {"files": [
            {"fileId":"e31", "name":"[Example-Group][国漫][沧元图 第2季][2026][01][GB][1080P].mkv", "size":100, "parents":[]},
            {"fileId":"s31", "name":"沧元图.srt", "size":3, "parents":[]},
        ]}
        proof = exact_episode_file(conn, episode_id, claim.origin_id, claim.source_sha256, manifest)
        assert proof.fid == "e31" and proof.size == 100 and proof.dependency_sha256 == resolution.dependency_sha256
        with pytest.raises(ValueError, match="清单不完整"):
            exact_episode_file(conn, episode_id, claim.origin_id, claim.source_sha256, {**manifest,"truncated":"budget"})
        ambiguous = {"files":[*manifest["files"], {**manifest["files"][0],"fileId":"other"}]}
        with pytest.raises(ValueError, match="唯一"):
            exact_episode_file(conn, episode_id, claim.origin_id, claim.source_sha256, ambiguous)
        revoke(conn, 229192, token)
        with pytest.raises(ValueError, match="编号"):
            exact_episode_file(conn, episode_id, claim.origin_id, claim.source_sha256, manifest)
    assert not conn.execute("SELECT 1 FROM pipeline_task").fetchone()
    assert not conn.execute("SELECT 1 FROM transfer_job").fetchone()


@pytest.mark.parametrize("blocker", [None,"lease","selected","remote_link","write_intent","neighbor"])
def test_additive_upgrade_keeps_confirmed_numbering_on_quiescent_source_review(tmp_path, monkeypatch, blocker):
    from contextlib import closing
    from pathlib import Path
    import sqlite3
    from unittest.mock import Mock

    from app import migrations
    from app.db import Database
    from app.repositories import write_transaction
    from app.services.episode_identity.metadata_store import EpisodeMetadataStore
    from app.services.episode_identity.publication import publish_observations
    from current_pipeline import engine_for, movie_subscription

    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / "tools"))
    from nas_migration import migrate, preflight
    from nas_release import ReleaseBusy, require_idle

    with monkeypatch.context() as baseline:
        versions = [version for version in migrations.discover() if version[0] <= 124]
        baseline.setattr(migrations, "discover", lambda: versions)
        conn,engine=engine_for(tmp_path)
    drive=Mock(side_effect=AssertionError("此验收不访问真实提供方"))
    monkeypatch.setattr(engine,"_drive",drive)
    sub={**movie_subscription("review-upgrade"),"kind":"tv","tmdb_id":229192,
         "title":"沧元图","original_title":None,"category":"动漫","season":1}
    engine.subscription_repo.add(sub)
    with write_transaction(conn):
        EpisodeMetadataStore(conn).save(observation(),expected_revision=0)
        publish_observations(conn,229192)
    series=conn.execute("SELECT id FROM episode_series").fetchone()[0]
    sources=seed((conn,series,None,None),offset=53)
    task,_=engine.store.create_task(sub,1,54)
    engine.store.set_fields(task["id"],state="waiting_resource")
    resource,statement=sources[0]
    with write_transaction(conn):
        token=preview(conn,resource,statement)["proposals"][0]["token"]
        assert approve(conn,resource,statement,token)["rematched"]==1
    candidate,=engine.store.candidates(task["id"])
    assert not candidate["selected"]
    assert engine.store.get_task(task["id"])["state"]=="awaiting_selection"
    blocked_id=task["id"]
    if blocker=="lease":
        engine.store.set_fields(task["id"],lease_until="2099-01-01T00:00:00+00:00")
    elif blocker=="selected":
        with write_transaction(conn):
            conn.execute("UPDATE resource_candidate SET selected=1 WHERE id=?",(candidate["id"],))
    elif blocker=="remote_link":
        context=engine._asset_delivery_context(task)
        transfer=engine.store.find_or_create_transfer(task["id"],"https://115.com/s/historical",
                                                    context.drive_id,context.transfer_target_dir)
        engine.store.update_transfer(transfer["id"],state="transferring",submitted_at="2026-12-16T00:00:00+00:00")
        engine.store.set_fields(task["id"],transfer_job_id=None)
    elif blocker=="write_intent":
        engine.store.set_fields(task["id"],organizer_intent_json="{}")
    elif blocker=="neighbor":
        other,_=engine.store.create_task(sub,1,55)
        engine.store.set_fields(other["id"],state="transferring",lease_until="2099-01-01T00:00:00+00:00")
        blocked_id=other["id"]
    tables=("pipeline_task","resource_candidate","episode_numbering_review","episode_statement_choice",
            "episode_statement_resolution","transfer_job","transfer_job_task","asset_delivery_receipt")
    before={table:tuple(map(tuple,conn.execute(f"SELECT * FROM {table}"))) for table in tables}
    signing = Path(tmp_path/"strm-sign.key").read_bytes()
    local = Path(engine.config.localMediaRoot)/"synthetic-existing.strm"
    local.write_bytes(b"https://invalid.example/keep-unchanged")
    if blocker:
        with pytest.raises(ReleaseBusy) as raised:
            require_idle(conn)
        assert raised.value.task_ids==[blocked_id]
    else:
        require_idle(conn)
    Database.close_connection()
    checked=preflight(tmp_path,"a"*40,"v6.0.0")
    assert checked.state==("blocked" if blocker else "ready"),checked.model_dump()
    assert checked.blockers.taskIds==([blocked_id] if blocker else [])
    applied=migrate(tmp_path,"a"*40,"v6.0.0")
    assert applied.state==("blocked" if blocker else "succeeded"),applied.model_dump()
    if not blocker:
        assert migrate(tmp_path,"a"*40,"v6.0.0").state=="succeeded"
    with closing(sqlite3.connect(tmp_path/"automedia.sqlite")) as opened:
        for table,rows in before.items():
            assert tuple(map(tuple,opened.execute(f"SELECT * FROM {table}")))==rows
    assert local.read_bytes()==b"https://invalid.example/keep-unchanged"
    assert Path(tmp_path/"strm-sign.key").read_bytes()==signing
    drive.assert_not_called()


def test_six_unproven_episodes_do_not_mask_independent_actions(tmp_path):
    from current_pipeline import engine_for, movie_subscription
    from app.application.subscription_queries import SubscriptionQueries
    from app.job_center.decision_inbox import decision_page
    from app.job_center.read_model import JobReadModel
    from app.job_center.store import JobStore
    from app.pipeline_store import iso
    from app.services.episode_gap_query import gap_page
    from app.services.episode_identity.metadata_store import EpisodeMetadataStore
    from app.services.episode_identity.publication import publish_observations

    conn, engine = engine_for(tmp_path)
    sub = {**movie_subscription("episode-review"), "title": "沧元图", "original_title": None,
           "kind": "tv", "tmdb_id": 229192, "category": "动漫", "season": 1}
    engine.subscription_repo.add(sub)
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        EpisodeMetadataStore(conn).save(observation(), expected_revision=0)
        publish_observations(conn, 229192)
    tasks = {n: engine.store.create_task(sub, 1, n)[0]["id"] for n in range(60, 69)}
    with conn:
        for n, task_id in tasks.items():
            conn.execute("""INSERT OR REPLACE INTO tmdb_episode_cache
                (tmdb_id,season,episode,air_date,aired,fetched_at) VALUES (229192,1,?,'2025-01-01',1,?)""", (n, iso()))
            state = "waiting_resource" if n <= 65 else "failed" if n == 67 else "awaiting_selection"
            conn.execute("UPDATE pipeline_task SET state=?, failure_code=? WHERE id=?",
                         (state, "transfer_timeout" if n == 67 else None, task_id))
            if n <= 65:
                engine.store._add_event_locked(task_id, sub["id"], "resource_numbering", "searching", state, "需核对编号")
        conn.execute("UPDATE pipeline_event SET created_at='2099-12-31' WHERE stage='resource_numbering'")
    jobs = JobReadModel(conn, JobStore(conn), tasks=engine.store)
    inbox = decision_page(conn, "", "all", 50, None)
    assert {item["episode"]: item["reason"] for item in inbox["items"]} == {
        66: "source_choice", 67: "original_transfer", 68: "source_choice",
    }
    assert jobs.summary()["attentionCount"] == inbox["total"] == 3
    assert {item["episode"] for item in jobs.list(states=["waiting_user", "failed"])["items"]} == {66, 67, 68}
    assert {item["episode"] for item in jobs.notifications()["items"]} == {67}
    gaps = gap_page(conn, engine.snapshots, limit=100, offset=0, group="all")
    detail = SubscriptionQueries(conn, lambda: engine.config).detail(
        sub["id"], jobs=jobs, prewarm_state=lambda *_: {}, refresh_state=lambda *_: {})
    by_episode = {item["episode"]: item for item in detail["episodes"]}
    for n in range(60, 66):
        row = next(item for item in gaps["items"] if item["episode"] == n)
        assert not row["requiresDecision"] and not row["decisionLabel"] and row["group"] != "review"
        assert by_episode[n]["resourceWait"] == {"reason": "no_verified_resource"}
        assert not by_episode[n]["canRetry"] and not by_episode[n]["canSelectCandidate"]
        assert not decision_page(conn, "", "all", 1, None, decision_id="media:" + tasks[n])["items"]
    assert conn.execute("SELECT count(*) FROM transfer_job").fetchone()[0] == 0
    conn.close()
