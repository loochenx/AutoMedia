"""Candidate ranking cannot reinvent numbering or multiply SQL per source."""

from app.contracts.episode_identity import ResolutionStatus
from app.resource_catalog import ResourceCatalog
from app.services.episode_identity import EpisodeIdentityStore,EpisodeResolver
from app.services.episode_identity.candidates import proofs_for_target
from app.services.episode_identity.source_store import EpisodeSourceStore
from test_episode_provider_publication import published as published,observation,republish


def source(conn,series,title,url, *, mode='auto',variant=None):
    catalog=ResourceCatalog(conn)
    resource,origin=catalog.ingest('telegram',title,url)
    catalog.bind_resource_to_media(resource,tmdb_id=229192,media_kind='tv',title='沧元图',season=3,episodes=[999],coverage_kind='episode')
    conn.execute('BEGIN IMMEDIATE')
    store=EpisodeSourceStore(conn);identifier=store.prepare(origin,series)[0]
    if mode!='auto':store.confirm(identifier,expected_revision=1,mode=mode,variant_id=variant)
    claim=store.claim(identifier)
    proof=EpisodeResolver(conn).resolve(claim)
    EpisodeIdentityStore(conn).record_resolution(proof,confirmed_by='user' if mode!='auto' else 'resolver')
    conn.commit()
    return claim


def episode(conn,number):
    return conn.execute('SELECT episode_id FROM episode_external_alias WHERE tmdb_id=229192 AND season=1 AND episode=?',(number,)).fetchone()[0]


def test_identity_search_ignores_legacy_coverage_and_does_not_choose_an_ambiguous_source(published):
    conn,series,_,_=published
    confirmed=source(conn,series,'沧元图 S02E01 1080p','https://115.com/s/chosen',mode='seasonal',variant='group:split')
    ambiguous=source(conn,series,'沧元图 S02E01 2160p','https://115.com/s/ambiguous')
    ranked=ResourceCatalog(conn).structured_search(229192,'tv',1,54,episode_identity_id=episode(conn,54))
    assert len(ranked)==1 and ranked[0]['origin_id']==confirmed.origin_id
    assert ranked[0]['origin_evidence_sha256']==confirmed.source_sha256
    assert not ranked[0]['season_guessed'] and ranked[0]['high_confidence']
    assert ranked[0]['coverage_kind']=='episode' and ranked[0]['coverage_episode_count']==1
    assert ambiguous.origin_id not in {row['origin_id'] for row in ranked}


def test_no_season_offline_candidate_resolves_only_from_complete_finite_metadata(published):
    conn,series,_,_=published
    claim=source(conn,series,'沧元图100','magnet:?xt=urn:btih:'+'a'*40+'&dn=沧元图100.mkv')
    ranked=ResourceCatalog(conn).structured_search(229192,'tv',1,100,episode_identity_id=episode(conn,100))
    assert len(ranked)==1 and ranked[0]['origin_id']==claim.origin_id
    assert ranked[0]['transfer_type']=='magnet' and not ranked[0]['link_check_applicable']
    assert claim.season is None
    row=conn.execute('SELECT * FROM episode_index_snapshot WHERE id=(SELECT active_snapshot_id FROM episode_series WHERE id=?)',(series,)).fetchone()
    # The saved target cannot mask expiration or incomplete current metadata.
    with conn:conn.execute('UPDATE episode_index_snapshot SET fetched_at=? WHERE id=?',('2000-01-01T00:00:00+00:00',row['id']))
    assert ResourceCatalog(conn).structured_search(229192,'tv',1,100,episode_identity_id=episode(conn,100))==[]


def test_bulk_resolution_matches_single_resolution_and_retains_fingerprint_conflicts(published):
    conn,series,_,_=published
    claims=[source(conn,series,title,f'https://115.com/s/batch-{offset}',mode=mode,variant=variant) for offset,(title,mode,variant) in enumerate([
        ('沧元图100','auto',None),('沧元图 S02E01','seasonal','group:split'),('沧元图 S03E01','auto',None)])]
    with conn:conn.execute("UPDATE resource_origin SET title='另一个作品 100' WHERE id=?",(claims[0].origin_id,))
    conn.execute('BEGIN')
    try:
        resolver=EpisodeResolver(conn)
        assert resolver.resolve_many(claims)==[resolver.resolve(claim) for claim in claims]
    finally:conn.rollback()


def test_unrelated_growth_keeps_source_target_but_source_change_or_reinterpretation_withdraws_it(published):
    conn,series,_,_=published
    claim=source(conn,series,'沧元图 S02E01','https://115.com/s/current-target',mode='seasonal',variant='group:split')
    ep=episode(conn,54)
    republish(conn,observation(count=101))
    conn.execute('BEGIN')
    assert proofs_for_target(conn,ep)[0].claim==claim
    conn.rollback()
    conn.execute('BEGIN IMMEDIATE')
    store=EpisodeSourceStore(conn)
    store.confirm(claim.declaration_id,expected_revision=2,mode='auto')
    assert conn.execute('SELECT count(*) FROM episode_statement_target WHERE statement_id=?',(claim.declaration_id,)).fetchone()[0]==0
    assert proofs_for_target(conn,ep)==[]
    conn.rollback()
    with conn:conn.execute("UPDATE resource_origin SET title='沧元图 S03E01' WHERE id=?",(claim.origin_id,))
    conn.execute('BEGIN');assert proofs_for_target(conn,ep)==[];conn.rollback()


def test_bulk_sql_work_is_independent_of_source_count_within_the_batch(published):
    conn,series,_,_=published
    claims=[source(conn,series,'沧元图100',f'https://115.com/s/bulk-{n}') for n in range(40)]
    def measure(count):
        queries=[];conn.execute('BEGIN');conn.set_trace_callback(queries.append)
        try:result=EpisodeResolver(conn).resolve_many(claims[:count])
        finally:conn.set_trace_callback(None);conn.rollback()
        assert len(result)==count and all(proof.status==ResolutionStatus.RESOLVED for proof in result)
        return sum(query.lstrip().upper().startswith('SELECT') for query in queries)
    assert measure(40)==measure(10)
    # The candidate lookup starts with the stable-content covering index.
    plan=conn.execute('EXPLAIN QUERY PLAN SELECT * FROM episode_statement_target WHERE episode_id=?',(episode(conn,100),)).fetchall()
    assert any('episode_statement_content' in row['detail'] for row in plan)
    assert not any('SCAN episode_statement_target' in row['detail'] for row in plan)
