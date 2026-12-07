"""Run inside the selected historical checkout, using that checkout's own fixtures."""

import asyncio
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pytest import MonkeyPatch
from test_pipeline_delivery_context import delivery
from test_episode_identity_context import bound
from app.application.delivery_reservation import DeliveryReservationService
from app.contracts.delivery_reservation import ReservationRequest
from app.domain import resource_share_hash

directory = Path(sys.argv[1]).resolve()
directory.mkdir(parents=True, exist_ok=True)
patch = MonkeyPatch()
fixture = delivery.__wrapped__(directory, patch)
context = next(fixture)
conn, engine, root, movie = context
cross = bound.__wrapped__(context)
ordinary = dict(cross[4], id="ordinary", title="普通剧集", tmdb_id=123456, season=1)
engine.subscription_repo.add(ordinary)
from app.services.season_alias import AliasCandidate, SeasonAliasStore

SeasonAliasStore(conn).record(
    123456,
    3,
    {
        "candidate": AliasCandidate.plain(1, 4, 2, "历史确认的分季"),
        "state": "active",
        "reason": "用户确认",
        "matches": [],
        "alternatives": [],
    },
    applied_by="user",
)
for episode in (1, 2, 3, 4, 5, 6):
    gap, _ = engine.store.create_task(ordinary, 1, episode)
    if episode == 1:
        continue
    base = engine._asset_delivery_context(gap)
    if episode in (5, 6):
        title = "普通剧集 S03E01" if episode == 5 else "普通剧集 合集"
        url = f"https://115.com/s/selected{episode}"
        item, origin = engine.resources.ingest("telegram", title, url, source_key=url)
        engine.resources.bind_work_identity(item, ordinary)
        (candidate,) = engine.store.replace_candidates(
            gap["id"],
            [
                {
                    "title": title,
                    "url": url,
                    "resource_id": item,
                    "origin_id": origin,
                    "title_matched": True,
                    "season_matched": True,
                    "episode_matched": True,
                    "high_confidence": True,
                }
            ],
        )
        engine.store.set_fields(
            gap["id"], state="pending_transfer", selected_candidate_id=candidate["id"]
        )
        if episode == 5:
            with conn:
                conn.execute(
                    """INSERT OR REPLACE INTO tmdb_episode_cache(tmdb_id,season,episode,air_date,aired,fetched_at)
                    VALUES(?,?,?,'2020-01-01',1,?)""",
                    (ordinary["tmdb_id"], 1, episode, datetime.now(timezone.utc).isoformat()),
                )
            service = DeliveryReservationService(conn)
            request = ReservationRequest(
                gap["id"],
                root["id"],
                root["binding_version"],
                base.drive_id,
                "tv",
                gap["tmdb_id"],
                1,
                episode,
                resource_share_hash(url),
            )
            decision = service.reserve(request)
            pending = engine.store.find_or_create_transfer(
                gap["id"], url, base.drive_id, base.transfer_target_dir
            )
            service.bind_transfer(decision.reservation.id, gap["id"], pending["id"])
        continue
    if episode == 4:
        from app.contracts.episode_identity import NativeCoordinate
        from app.services.episode_identity import EpisodeIdentityStore

        with conn:
            conn.execute("BEGIN IMMEDIATE")
            EpisodeIdentityStore(conn).register_native(NativeCoordinate(123456, 1, 4))
            conn.execute(
                "UPDATE episode_external_alias SET state='withdrawn' WHERE tmdb_id=123456 AND episode=4"
            )
        continue
    if episode == 3:
        tx = engine.store.find_or_create_transfer(
            gap["id"], "https://115.com/s/archived", base.drive_id, base.transfer_target_dir
        )
        engine.store.update_transfer(
            tx["id"],
            state="completed",
            receive_phase="completed",
            discovered_files_json='[{"id":"archive-file"}]',
        )
        completed = engine.store.set_fields(
            gap["id"],
            state="pending_strm",
            cloud_file_id="archive-file",
            transferred_cloud_file_id="archive-file",
            pickcode="archive-pc",
            cloud_path="/Media/普通剧集/S01E03.mkv",
        )
        continue
    engine.store.set_fields(gap["id"], state="pending_transfer")
    service = DeliveryReservationService(conn)
    url = "https://115.com/s/cutover-fixture"
    decision = service.reserve(
        ReservationRequest(
            gap["id"],
            root["id"],
            root["binding_version"],
            base.drive_id,
            "tv",
            gap["tmdb_id"],
            1,
            episode,
            resource_share_hash(url),
        )
    )
    transfer = engine.store.find_or_create_transfer(
        gap["id"], url, base.drive_id, base.transfer_target_dir
    )
    service.bind_transfer(decision.reservation.id, gap["id"], transfer["id"])
    assert (
        service.authorize_submit(
            decision.reservation.id,
            gap["id"],
            "fixture-worker",
            lease_until=datetime.now(timezone.utc) + timedelta(minutes=2),
        ).action
        == "submit_once"
    )
    engine.store.set_fields(
        gap["id"],
        state="transferring",
        lease_until=(datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(),
    )
if sys.argv[2] == "preview":
    from test_episode_task_creation import enable

    conn, engine, old, sub, _ = enable(cross, patch)
    engine.store.set_fields(old["id"], state="cancelled")
    preview, created = engine.store.create_task(sub, 2, 1)
    assert created and json.loads(preview["delivery_context_json"])["schema"] == 2
asyncio.run(engine.process(completed))
archived = engine.store.get_task(completed["id"])
assert archived["state"] == "completed" and Path(archived["local_strm_path"]).is_file()
(directory / "archive.sha256").write_text(
    hashlib.sha256(Path(archived["local_strm_path"]).read_bytes()).hexdigest()
)
stamp = datetime.now(timezone.utc).isoformat()
conn.executemany(
    """INSERT INTO job_run(id,module,kind,title,source,dedupe_key,state,failure_code,
       created_at,updated_at,completed_at) VALUES (?,'system','strm_video_size_maintain',
       '历史大小维护作业','acceptance',?,?,?,?,?,?)""",
    [
        ("fixture-retired-running", "fixture-retired-running", "running", None, stamp, stamp, None),
        ("fixture-retired-failed", "fixture-retired-failed", "failed", "fixture-failure", stamp, stamp, stamp),
    ],
)
conn.commit()
with sqlite3.connect(directory / "copy.sqlite") as copy:
    conn.backup(copy)
fixture.close()
patch.undo()
