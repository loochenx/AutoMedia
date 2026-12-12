"""Exercise native output through actual organize and delivery code."""
import asyncio
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
from unittest.mock import AsyncMock,Mock

import pytest

from app.application.pipeline_asset_delivery import deliver_pipeline_asset
from app.config import AppPaths
from app.contracts.episode_identity import EpisodeIdentityError
from app.services.episode_identity.execution_files import settle_received_files_async
from app.services.notify import format_ingest_batch
from app.services.pan115 import CloudFile
from app.services.pipeline_delivery import DeliveryDependencies,DeliveryStage
from test_episode_execution_files import received
from test_episode_identity_context import bound as bound
from test_pipeline_delivery_context import delivery as delivery


def ready(bound,monkeypatch, *, name="沧元图 S02E01.mkv"):
    conn,task,_,files=received(bound, names=(name,))
    asyncio.run(settle_received_files_async(conn,task['id'],lambda:None))
    engine=bound[1]
    file=files[0]
    state=[CloudFile(file['id'],file['name'],file['path'],file['size'],False,pickcode=file['pickcode'])]
    client=Mock()
    client.ensure_dir_id=AsyncMock(side_effect=lambda path:path)
    client.get_dir_id=AsyncMock(side_effect=lambda path:path)
    async def listing(path,**_kwargs):
        assert not conn.in_transaction
        return [file for file in state if str(Path(file.path).parent)==path]
    async def rename(identifier,name):
        assert not conn.in_transaction
        item=next(file for file in state if file.id==identifier)
        item.name=name;item.path=str(Path(item.path).with_name(name))
    async def move(identifier,path):
        assert not conn.in_transaction
        item=next(file for file in state if file.id==identifier);item.path=f'{path}/{item.name}'
    client.list=AsyncMock(side_effect=listing)
    client.rename_file=AsyncMock(side_effect=rename)
    client.move_file_id=AsyncMock(side_effect=move)
    client.delete_file_id=AsyncMock()
    stage=engine.organize
    stage=type(stage)(replace(stage.dependencies,drive=lambda _:({'id':'drive-a'},client)))
    return conn,engine,task,client,stage,state


def test_native_output_is_shared_by_filename_receipt_inventory_scrape_and_notice(bound,monkeypatch):
    conn,engine,task,client,stage,_=ready(bound,monkeypatch)
    asyncio.run(stage.run(engine.store.get_task(task['id'])))
    organized=engine.store.get_task(task['id'])
    assert organized['state']=='pending_strm'
    assert 'Season 1' in organized['cloud_path'] and 'S01E54' in organized['cloud_path']
    assert 'tmdb-229192' in organized['cloud_path']
    assert (organized['tmdb_id'],organized['season'],organized['episode'])==(987654,2,1)
    local=deliver_pipeline_asset(conn,task['id'],config_getter=lambda:engine.config,
        drives_getter=engine.drive_repo.fetch_all,signing_key_path=AppPaths.STRM_KEY)
    receipt=conn.execute('SELECT * FROM asset_delivery_receipt WHERE task_id=?',(task['id'],)).fetchone()
    version=conn.execute('SELECT * FROM asset_version WHERE id=?',(receipt['asset_version_id'],)).fetchone()
    identity=json.loads(version['observation_json'])['identity']
    assert identity=={'kind':'tv','tmdb_id':229192,'season':1,'episode':54}
    binding=conn.execute('SELECT * FROM episode_asset_identity').fetchone()
    assert binding['episode_id']==bound[-2] and binding['asset_version_id']==version['id']
    proof=conn.execute('SELECT * FROM episode_asset_identity_evidence').fetchone()
    assert proof['evidence_kind']=='delivery' and proof['evidence_id']==receipt['id']
    assert local.is_file()
    enqueue=Mock()
    delivery=DeliveryStage(DeliveryDependencies(conn,engine.store,engine.config,enqueue))
    completed=engine.store.get_task(task['id'])
    delivery.enqueue_metadata(completed,local)
    assert enqueue.call_args.kwargs['tmdb_id']==229192
    notice=format_ingest_batch([completed])
    assert 'S01E54' in notice and 'S02E01' not in notice and '第二季' not in notice
    client.delete_file_id.assert_not_awaited()


def test_identity_receipt_version_and_completion_rollback_on_binding_failure(bound,monkeypatch):
    conn,engine,task,_,stage,_=ready(bound,monkeypatch)
    asyncio.run(stage.run(engine.store.get_task(task['id'])))
    with conn:
        conn.execute("CREATE TRIGGER reject_identity BEFORE INSERT ON episode_asset_identity BEGIN SELECT RAISE(ABORT,'identity-write-failed'); END")
    with pytest.raises(sqlite3.IntegrityError,match='identity-write-failed'):
        deliver_pipeline_asset(conn,task['id'],config_getter=lambda:engine.config,
            drives_getter=engine.drive_repo.fetch_all,signing_key_path=AppPaths.STRM_KEY)
    assert conn.execute('SELECT count(*) FROM asset_delivery_receipt').fetchone()[0]==0
    assert conn.execute('SELECT count(*) FROM media_asset').fetchone()[0]==0
    assert conn.execute('SELECT count(*) FROM asset_version').fetchone()[0]==0
    assert conn.execute('SELECT count(*) FROM episode_asset_identity_evidence').fetchone()[0]==0
    assert engine.store.get_task(task['id'])['state']=='generating_strm'
    assert conn.execute('SELECT count(*) FROM delivery_transfer_submit_guard').fetchone()[0]==1
    # Reconcile the published STRM using the same intent and current DB.
    with conn:conn.execute('DROP TRIGGER reject_identity')
    deliver_pipeline_asset(conn,task['id'],config_getter=lambda:engine.config,
        drives_getter=engine.drive_repo.fetch_all,signing_key_path=AppPaths.STRM_KEY)
    assert engine.store.get_task(task['id'])['state']=='completed'
    assert conn.execute('SELECT count(*) FROM asset_delivery_receipt').fetchone()[0]==1
    assert conn.execute('SELECT count(*) FROM episode_asset_identity').fetchone()[0]==1


def test_replaced_received_file_stops_before_first_provider_write(bound,monkeypatch):
    conn,engine,task,client,stage,state=ready(bound,monkeypatch)
    state[0].size+=1
    with pytest.raises(EpisodeIdentityError,match='content_changed'):
        asyncio.run(stage.run(engine.store.get_task(task['id'])))
    client.ensure_dir_id.assert_not_awaited()
    client.rename_file.assert_not_awaited();client.delete_file_id.assert_not_awaited()
    assert engine.store.get_task(task['id'])['state']=='pending_organize'


def test_existing_name_does_not_authorize_deletion_without_current_asset_proof(bound,monkeypatch):
    conn,engine,task,client,stage,state=ready(bound,monkeypatch)
    path='/Media/动漫/沧元图 (2023) {tmdb-229192}/Season 1/沧元图.S01E54.mkv'
    state.append(CloudFile('old','沧元图.S01E54.mkv',path,200,False,pickcode='old-pick'))
    with pytest.raises(EpisodeIdentityError,match='library_asset_unconfirmed'):
        asyncio.run(stage.run(engine.store.get_task(task['id'])))
    client.delete_file_id.assert_not_awaited()
    client.rename_file.assert_not_awaited()
    assert conn.execute('SELECT organizer_intent_json FROM pipeline_task WHERE id=?',(task['id'],)).fetchone()[0] is None


def test_gap_outcomes_credit_only_selected_source_after_delivery(bound, monkeypatch):
    from app.services.episode_gaps import Evidence, save_round
    from app.services.gap_insights import source_outcomes

    conn, engine, task, _, stage, _ = ready(bound, monkeypatch)
    save_round(conn, [task], [Evidence("PanSou", "沧元图", "全剧", 12, "已检索")])
    assert source_outcomes(conn, []) == []
    asyncio.run(stage.run(engine.store.get_task(task["id"])))
    deliver_pipeline_asset(conn, task["id"], config_getter=lambda: engine.config,
                           drives_getter=engine.drive_repo.fetch_all, signing_key_path=AppPaths.STRM_KEY)
    assert source_outcomes(conn, []) == [
        {"source": "telegram", "name": None, "indexed": 0, "delivered": 1}
    ]


def test_numbering_audit_uses_received_proof_and_never_rewrites_delivery(bound, monkeypatch):
    from app.contracts.episode_identity import NativeCoordinate, IndexEntry, utc_stamp
    from app.repositories import write_transaction
    from app.services.episode_identity import EpisodeIdentityStore
    from app.services.gap_insights import numbering_audit

    conn, engine, task, _, stage, _ = ready(bound, monkeypatch, name="沧元图 S02E54.mkv")
    asyncio.run(stage.run(engine.store.get_task(task["id"])))
    local = deliver_pipeline_asset(conn, task["id"], config_getter=lambda: engine.config,
                                   drives_getter=engine.drive_repo.fetch_all, signing_key_path=AppPaths.STRM_KEY)
    assert numbering_audit(conn, limit=1, offset=0)["total"] == 0
    with write_transaction(conn):
        store = EpisodeIdentityStore(conn)
        series = conn.execute("SELECT * FROM episode_series WHERE primary_tmdb_id=229192").fetchone()
        first = store.register_native(NativeCoordinate(229192, 1, 1))
        store.publish(series["id"], series["revision"], [IndexEntry("seasonal", 2, 1, first)],
                      manifest={}, fetched_at=utc_stamp())
    before = conn.total_changes, local.read_bytes()
    assert numbering_audit(conn, limit=1, offset=0) == {"total": 1, "items": [
        {"taskId": task["id"], "title": task["title"], "declaredSeason": 2, "outputSeason": 1, "episode": 54},
    ]}
    assert numbering_audit(conn, limit=1, offset=1) == {"total": 1, "items": []}
    assert before == (conn.total_changes, local.read_bytes())
    assert not conn.in_transaction
