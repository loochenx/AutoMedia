from dataclasses import replace

from app.application.transfer_recovery import historical_pack_member
from app.contracts.episode_identity import SourceClaim
from app.contracts.episode_source import ObservedFileMatch, OriginalFileObservation


def test_read_only_historical_pack_file_reuse_never_guesses_an_episode():
    original = SourceClaim("series","source","a"*64,(1,2,3),1)
    current = replace(original,episodes=(2,))
    matches = [
        ObservedFileMatch(OriginalFileObservation(f"file-{n}",f"work.S01E{n:02}.mkv",100),
                          (f"episode-{n}",),"resolved","resolved")
        for n in (1,2,3)
    ]
    assert historical_pack_member(original,current,matches,"episode-2").file_id=="file-2"
    assert historical_pack_member(original,replace(current,episodes=(4,)),matches,"episode-2") is None
    assert historical_pack_member(original,replace(current,season=2),matches,"episode-2") is None
    duplicate = replace(matches[1],file=replace(matches[1].file,file_id="another"))
    assert historical_pack_member(original,current,[*matches,duplicate],"episode-2") is None
    unresolved = replace(matches[2],state="ambiguous",reason="unknown_numbering")
    assert historical_pack_member(original,current,[*matches[:2],unresolved],"episode-2") is None
    weak = replace(matches[1],file=replace(matches[1].file,size=None))
    assert historical_pack_member(original,current,[matches[0],weak,matches[2]],"episode-2") is None


def test_shared_or_changed_historical_directory_is_not_batch_provenance():
    import json
    from app.application.acquisition import batch_path
    from app.application.transfer_recovery import isolated_historical_pack

    old = dict(id="old",drive_id="d",target_dir="/incoming/demo",provider_target_cid="42",
               submitted_at="2026-12-15T09:00:00+00:00")
    manifest = [dict(name="work.S01E01.mkv",size=100),dict(name="work.S01E02.mkv",size=101)]
    binding = dict(transfer_id="old",drive_id="d",work_root=old["target_dir"],cid="42",
                   path=batch_path(old["target_dir"],old["id"]),
                   expected_json=json.dumps([(f["name"],f["size"]) for f in manifest]),
                   created_at="2026-12-15T08:30:00+00:00")
    assert isolated_historical_pack(binding, old, manifest)
    assert not isolated_historical_pack({**binding,"path":old["target_dir"]},old,manifest)
    assert not isolated_historical_pack({**binding,"cid":"43"},old,manifest)
    assert not isolated_historical_pack({**binding,"created_at":"2026-12-15T09:01:00+00:00"},old,manifest)
    assert not isolated_historical_pack(binding,old,[*manifest,dict(name="unrelated.mkv",size=100)])


def test_isolated_pack_identifies_two_files_without_accessing_provider_or_importing(tmp_path, monkeypatch):
    import asyncio
    import json
    from datetime import datetime, timedelta, timezone
    from dataclasses import asdict

    import pytest
    from app.application.acquisition import batch_path
    from app.application.delivery_reservation import DeliveryReservationError, DeliveryReservationService
    from app.application.transfer_recovery import PRIOR_ACQUISITION
    from app.contracts.delivery_reservation import ReservationRequest
    from app.contracts.episode_identity import digest
    from app.domain import resource_share_hash
    from app.repositories import write_transaction
    from app.services.episode_identity import EpisodeIdentityStore, EpisodeResolver
    from app.services.episode_identity.candidates import candidate_proof
    from app.services.episode_identity.metadata_store import EpisodeMetadataStore
    from app.services.episode_identity.publication import publish_observations
    from app.services.episode_identity.source_store import EpisodeSourceStore
    from app.services.episode_identity.submission import ProviderSubmission
    from app.services.pan115 import CloudFile
    from current_pipeline import engine_for, movie_subscription
    from test_episode_provider_publication import observation

    conn, engine = engine_for(tmp_path)
    sub = {**movie_subscription("old-pack"), "title":"沧元图", "original_title":None,
           "kind":"tv", "tmdb_id":229192, "category":"动漫", "season":1}
    engine.subscription_repo.add(sub)
    with write_transaction(conn):
        EpisodeMetadataStore(conn).save(observation(), expected_revision=0)
        publish_observations(conn,229192)
    url = "https://115.com/s/synthetic-pack"
    sha = resource_share_hash(url)
    resource, origin = engine.resources.ingest("rss", "沧元图 S01E54-E55 2160p", url)
    engine.resources.bind_resource_to_media(resource, tmdb_id=229192, media_kind="tv", title="沧元图",
                                             season=1, episodes=[54,55], coverage_kind="episode")
    with write_transaction(conn):
        series = conn.execute("SELECT id FROM episode_series").fetchone()[0]
        source = EpisodeSourceStore(conn)
        statement, = source.prepare(origin, series)
        claim = source.claim(statement)
        assert claim.episodes == (54,55)
        resolved = EpisodeResolver(conn).resolve(claim)
        assert len(resolved.targets) == 2
        EpisodeIdentityStore(conn).record_resolution(resolved)
    old, _ = engine.store.create_task(sub, 1, 1)
    context = engine._asset_delivery_context(old)
    transfer = engine.store.find_or_create_transfer(old["id"], url, context.drive_id, context.transfer_target_dir)
    folder = batch_path(context.transfer_target_dir,transfer["id"])
    stamp = "2026-12-15T09:00:00+00:00"
    items = {}
    for n in (54,55):
        name = f"沧元图.S01E{n}.mkv"
        items[n] = CloudFile(f"f{n}",name,folder+"/"+name,10,False,pickcode=f"pick{n}",parent_id="pack-cid")
    manifest = [dict(id=f.id,name=f.name,path=f.path,size=f.size,pickcode=f.pickcode) for f in items.values()]
    engine.store.update_transfer(
        transfer["id"], state="completed", receive_phase="completed", submitted_at=stamp,
        provider_target_cid="pack-cid", discovered_files=manifest, submit_result={"snapshotTruncated":False},
    )
    engine.store.set_fields(old["id"], state="cancelled")
    with write_transaction(conn):
        conn.execute(
            """INSERT INTO delivery_reservation(id,root_id,binding_version,drive_id,
                 identity_key,media_kind,tmdb_id,season,episode,version_intent,chosen_source_sha256,
                 owner_task_id,phase,transfer_job_id,submit_attempt_count,created_at,updated_at)
               VALUES ('old-res',?,?,?,'old-pack-key','tv',229192,1,1,'default',?,?,
                 'completed',?,1,?,?)""",
            (context.root_id,context.binding_version,context.drive_id,sha,old["id"],transfer["id"],stamp,stamp),
        )
        conn.execute("INSERT INTO delivery_transfer_submit_guard VALUES (?,'old-res',?)", (transfer["id"],stamp))
        frozen = ProviderSubmission(url,context.drive_id,context.transfer_target_dir,"share",())
        proof = {"claim":asdict(claim)}
        conn.execute("INSERT INTO episode_transfer_submission VALUES (?,?,?,?,?,1,?,?,?,NULL)",
                     (transfer["id"],old["id"],resource,context.drive_id,sha,
                      digest(asdict(frozen)),json.dumps(proof),digest(proof)))
        conn.execute("INSERT INTO transfer_target_binding VALUES(?,?,?,?,?,?,?)",
                     (transfer["id"],context.drive_id,context.transfer_target_dir,folder,"pack-cid",
                      json.dumps([(f.name,f.size) for f in items.values()]),stamp))

    monkeypatch.setattr(engine,"_drive",lambda _: pytest.fail("unexpected provider access"))
    service = DeliveryReservationService(conn)
    before = engine.store.get_transfer(transfer["id"])
    tasks = [(n,engine.store.create_task(sub,1,n)[0]) for n in (54,55)]
    for n, task in tasks:
        asyncio.run(engine.search.run(task))
        assert engine.store.get_task(task["id"])["state"] == "waiting_resource"
        assert engine.store.selected_candidate(task["id"]) is None
        # Construct a legacy placeholder whose original receipt appeared only
        # after selection. New selections must not create this state.
        with write_transaction(conn):
            conn.execute("UPDATE episode_transfer_submission SET no_effect_at=? WHERE transfer_job_id=?", (stamp, transfer["id"]))
        assert engine.store.wake_waiting_resources(229192,"tv",1) >= 1
        asyncio.run(engine.search.run(engine.store.get_task(task["id"])))
        with write_transaction(conn):
            conn.execute("UPDATE episode_transfer_submission SET no_effect_at=NULL WHERE transfer_job_id=?", (transfer["id"],))
        selected = engine.store.get_task(task["id"])
        candidate = engine.store.selected_candidate(task["id"])
        assert candidate is not None
        with write_transaction(conn):
            proof = candidate_proof(conn,selected,candidate)
        reservation = service.reserve(
            ReservationRequest(task["id"],context.root_id,context.binding_version,context.drive_id,
                               "tv",229192,1,n,sha),identity_proof=proof,
        ).reservation
        placeholder = engine.store.find_or_create_transfer(
            task["id"],url,context.drive_id,context.transfer_target_dir,reuse_completed=False,
        )
        service.bind_transfer(reservation.id,task["id"],placeholder["id"])
        with pytest.raises(DeliveryReservationError,match=PRIOR_ACQUISITION):
            service.authorize_submit(reservation.id,task["id"],"not-submitted",
                                      lease_until=datetime.now(timezone.utc)+timedelta(minutes=2))
        engine.store.set_fields(task["id"],state="failed",failure_stage="transfer",failure_code=PRIOR_ACQUISITION)
        changes = conn.total_changes
        found = engine.transfer_recovery.exact_prior_file_preflight(task["id"])
        assert found["localCandidate"] and not found["canImport"]
        # The second episode shares the still-pending legacy placeholder with the first.
        assert found["reasonCode"] == ("original_account_unproven" if n == 54 else "placeholder_changed"), n
        with pytest.raises(ValueError,match="仅可查看"):
            asyncio.run(engine.transfer_recovery.inspect_remote(task["id"]))
        with pytest.raises(ValueError,match="仅可查看"):
            asyncio.run(engine.transfer_recovery.confirm_prior_file(task["id"],f"reuse-{n}","a"*64))
        assert conn.total_changes == changes
        assert engine.store.get_transfer(placeholder["id"])["state"] == "pending"
        if n == 54:
            # Simulate an unstarted, already-authorized reuse persisted by a
            # previous version; normal organization must be fenced before I/O.
            from app.services.episode_identity.files import record_original_observation
            historical = engine.transfer_recovery._prior_file_snapshot(task["id"])
            assert historical is not None
            conn.execute("SAVEPOINT legacy_organizer")
            try:
                obs = record_original_observation(conn,historical.claim,(historical.original_file,),
                    stage="received",complete=False,transfer_job_id=historical.transfer_id)
                conn.execute("INSERT INTO episode_prior_download_reuse VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                             (task["id"], "fixture-old", "a"*64, placeholder["id"], transfer["id"],
                              transfer["updated_at"], historical.request_sha256, historical.drive_id,
                              historical.file["id"], obs, digest(asdict(historical.claim)),stamp))
                from app.application.transfer_recovery import require_prior_file_reader
                from app.application.pipeline_delivery_context import DeliveryContextError
                with pytest.raises(DeliveryContextError,match="identity_original_transfer_review"):
                    require_prior_file_reader(conn,engine.store.get_task(task["id"]))
            finally:
                conn.execute("ROLLBACK TO legacy_organizer")
                conn.execute("RELEASE legacy_organizer")
    assert engine.store.get_transfer(transfer["id"]) == before
    assert not conn.execute("SELECT 1 FROM episode_prior_download_reuse").fetchone()
    assert not conn.execute("SELECT 1 FROM asset_delivery_receipt").fetchone()
