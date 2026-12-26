"""No provider/network access: three failure classes and the real SQLite writer."""
import asyncio

import pytest

from app.application.transfer_evidence import episode_facts, request_facts
from app.contracts.api_responses import EpisodeTransferFacts
from app.services.pan115 import Pan115AccessCodeError, Pan115ShareInvalidError, Pan115ShareReceiveRejectedError, Pan115ShareUncertainError
from test_pipeline_delivery_transfer import _client, _context, _enable_new_policy, _engine, _install_provider, _ready_task


@pytest.mark.parametrize(("extra","submission","cloud","reason"), [
    ({"state":"completed","receive_phase":"submitted","provider_receive_id":"id"}, "unknown","unknown","unconfirmed"),
    ({"state":"failed","submit_result":{"result":{"accepted":True,"provider_state":"pending"}}},
     "accepted","unknown","response"),
    ({"state":"failed","failure_code":"share_receive_rejected"}, "rejected","unknown","refused"),
    ({"state":"failed","failure_code":"provider_target_mismatch","submit_result":{"result":{"accepted":True}}}, "accepted","unknown","target_conflict"),
    ({"state":"completed","submit_result":{"result":{"accepted":True,"duplicate":True,"provider_receive_id":"old"}}},
     "unknown","unknown","duplicate"),
    ({"state":"failed","submit_result":{"result":{"accepted":True,"provider_state":"completed"}}},
     "accepted","completed","response"),
    ({"state":"failed","submit_result":{"result":{"accepted":True,"provider_state":"failed"}}},
     "accepted","failed","response"),
    ({"state":"failed","submit_result":{"result":{"accepted":False,"provider_receive_id":"orphan"}}},
     "unknown","unknown","unconfirmed"),
    ({"state":"submitting","submitted_at":"2026-12-23T00:00:00Z"},"prepared","unknown","prepared"),
    ({"state":"failed","receive_phase":"failed","failure_code":"offline_unconfirmed"},"unknown","unknown","unconfirmed"),
])
def test_request_is_not_state_phase_or_naked_id(extra, submission, cloud, reason):
    facts = request_facts(extra, None)
    assert (facts["submission"], facts["cloud"], facts["reason"]) == (submission, cloud, reason)


@pytest.mark.parametrize(("response","submission","reason"), [
    ({"type":"share","accepted":True,"provider_state":"pending","target_cid":"incoming"},"accepted","response"),
    ({"type":"share","accepted":True,"duplicate":True,"provider_state":"already_received","target_cid":"incoming"},"unknown","duplicate"),
    ({"type":"share","accepted":True,"provider_state":"completed","provider_target_cid":"alien","target_cid":"incoming"},"accepted","target_conflict"),
    (Pan115ShareReceiveRejectedError("refused","4200045"),"rejected","refused"),
    (Pan115ShareUncertainError("lost"),"unknown","unconfirmed"),
    (Pan115AccessCodeError("snap refused"),"unknown","unconfirmed"),
    (Pan115ShareInvalidError("expired at snap"),"unknown","unconfirmed"),
    (Pan115AccessCodeError("receive refused",receive_rejected=True),"rejected","refused"),
    (Pan115ShareInvalidError("expired at receive",receive_rejected=True),"rejected","refused"),
])
def test_sqlite_receipt_survives_restart_without_remote_call(monkeypatch,tmp_path,response,submission,reason):
    conn,engine=_engine(tmp_path)
    task=_ready_task(engine,"reference","https://example.invalid/s/reference")
    _enable_new_policy(engine,task["id"])
    from unittest.mock import AsyncMock
    monkeypatch.setattr(engine,"_pansou_check",AsyncMock(return_value={}))
    client=_client()
    _install_provider(monkeypatch,engine,client,_context())
    if isinstance(response,Exception):
        client.offload.side_effect=response
    else:
        client.offload.return_value=response
    asyncio.run(engine._submit_transfer(engine.store.get_task(task["id"])))
    assert client.offload.await_count==1
    row=conn.execute("SELECT * FROM transfer_request_evidence").fetchone()
    assert (row["submission"],row["reason"],row["target_cid"])==(submission,reason,"incoming")
    assert all("example.invalid" not in str(v) for v in row)
    from app.file_work import catalog_connection
    with catalog_connection(str(tmp_path/"automedia.sqlite")) as reader:
        reader.execute("PRAGMA query_only=1")
        reader.execute("BEGIN")
        facts=episode_facts(reader,task["id"],root_id=None,binding_version=None,local_path=None)
        assert EpisodeTransferFacts(**facts).inventory=="unverified"
        assert facts["submission"]==submission and facts["cloud"]=="unknown"
    assert client.offload.await_count==1
    conn.close()

@pytest.mark.parametrize("change", ["attempt","account","origin","selection","target","target_cid","kind","membership","task_account"])
def test_rebound_request_never_inherits_previous_ack(monkeypatch,tmp_path,change):
    conn,engine=_engine(tmp_path)
    task=_ready_task(engine,"isolated","https://example.invalid/s/r1")
    _enable_new_policy(engine,task["id"])
    client=_client()
    _install_provider(monkeypatch,engine,client,_context())
    client.offload.return_value={"type":"share","accepted":True,"provider_state":"completed","target_cid":"incoming","provider_receive_id":"safe-id"}
    asyncio.run(engine._submit_transfer(engine.store.get_task(task["id"])))
    from app.file_work import catalog_connection
    def read():
        with catalog_connection(str(tmp_path/"automedia.sqlite")) as r:
            r.execute("PRAGMA query_only=1")
            r.execute("BEGIN")
            return episode_facts(r,task["id"],root_id=None,binding_version=None,local_path=None)
    assert read()["cloud"]=="completed"
    assert conn.execute("SELECT provider_ref FROM transfer_request_evidence").fetchone()[0]=="safe-id"
    with conn:
        if change=="membership":
            conn.execute("DELETE FROM transfer_job_task WHERE task_id=?",(task["id"],))
        elif change=="task_account":
            conn.execute("UPDATE pipeline_task SET cloud_drive_id=? WHERE id=?",("other",task["id"]))
        else:
            column,value={"attempt":("submitted_at","2026-12-26T03:03:00Z"),"account":("drive_id","other"),
              "origin":("url_hash","another"),"selection":("selected_file_ids_json",'["other"]'),
              "target":("target_dir","/other"),"target_cid":("provider_target_cid","another"),
              "kind":("transfer_type","magnet")}[change]
            conn.execute(f"UPDATE transfer_job SET {column}=?",(value,))
    facts=read()
    if change=="target_cid":
        assert (facts["submission"],facts["cloud"],facts["reason"],facts["lastProviderState"])==("accepted","unknown","target_conflict",None)
    else:
        assert (facts["submission"],facts["cloud"],facts["receiptAt"],facts["lastProviderState"])==("unknown","unknown",None,None)
    assert client.offload.await_count==1
    conn.close()
