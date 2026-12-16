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
