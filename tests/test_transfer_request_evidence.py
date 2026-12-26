"""No provider/network access: three failure classes and the real SQLite writer."""
import asyncio

import pytest

from app.application.transfer_evidence import episode_facts, request_facts
from app.contracts.api_responses import EpisodeTransferFacts
from app.services.pan115 import Pan115ShareReceiveRejectedError, Pan115ShareUncertainError
from test_pipeline_delivery_transfer import _client, _context, _enable_new_policy, _engine, _install_provider, _ready_task


@pytest.mark.parametrize(("extra","submission","cloud","reason"), [
    ({"state":"completed","receive_phase":"submitted","provider_receive_id":"id"}, "unknown","unknown","unconfirmed"),
    ({"state":"failed","submit_result":{"result":{"accepted":True,"provider_state":"pending"}}},
     "accepted","unknown","response"),
    ({"state":"failed","failure_code":"share_receive_rejected"}, "rejected","unknown","refused"),
    ({"state":"failed","failure_code":"provider_target_mismatch","submit_result":{"result":{"accepted":True}}}, "unknown","unknown","target_conflict"),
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
    ({"type":"share","accepted":True,"provider_state":"completed","provider_target_cid":"alien","target_cid":"incoming"},"unknown","target_conflict"),
    (Pan115ShareReceiveRejectedError("refused","4200045"),"rejected","refused"),
    (Pan115ShareUncertainError("lost"),"unknown","unconfirmed"),
])
def test_sqlite_receipt_survives_restart_without_remote_call(monkeypatch,tmp_path,response,submission,reason):
    conn,engine=_engine(tmp_path)
    task=_ready_task(engine,"reference","https://example.invalid/s/reference")
    _enable_new_policy(engine,task["id"])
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
