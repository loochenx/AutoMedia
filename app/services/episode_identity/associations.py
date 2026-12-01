"""Explicit work associations preserve IDs, native output and side-effect facts.

Titles, dates and durations never enter the matching decision. A caller must
choose the existing primary TMDB and supply finite coordinate pairs; identical
provider episode IDs are the only additional pairs inferred automatically.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict,dataclass
import json
import sqlite3
from uuid import UUID,uuid4

from app.application.pipeline_delivery_context import DeliveryContextError,FrozenDeliveryContextV2,validate_episode_binding
from app.contracts.episode_identity import EpisodeIdentityError,NativeCoordinate,SourceClaim,canonical_json,digest,utc_stamp
from .publication import publish_observations
from .resolver import EpisodeResolver
from .store import EpisodeIdentityStore,identity_id

MAX_ASSOCIATED_EPISODES=10000


@dataclass(frozen=True)
class EpisodePair:
    source: NativeCoordinate
    target: NativeCoordinate


def canonical_episode(conn: sqlite3.Connection,episode_id: str) -> str:
    visited: set[str]=set()
    while True:
        if episode_id in visited or len(visited)>=32:
            raise EpisodeIdentityError('identity_redirect_cycle')
        visited.add(episode_id)
        row=conn.execute("SELECT canonical_episode_id FROM episode_content_redirect WHERE episode_id=? AND state='active'",(episode_id,)).fetchone()
        if row is None:return episode_id
        episode_id=row['canonical_episode_id']


def _aliases(conn: sqlite3.Connection,tmdb_id: int) -> list[dict]:
    rows=conn.execute('SELECT * FROM episode_external_alias WHERE tmdb_id=? ORDER BY season,episode LIMIT ?',
                      (tmdb_id,MAX_ASSOCIATED_EPISODES+1)).fetchall()
    if len(rows)>MAX_ASSOCIATED_EPISODES:raise EpisodeIdentityError('identity_association_limit')
    return [dict(row) for row in rows]


def _observed_aliases(conn: sqlite3.Connection,aliases: Sequence[dict]) -> dict[NativeCoordinate,int | None]:
    coordinates=list({(a['tmdb_id'],a['season'],a['episode']) for a in aliases})
    result={}
    for offset in range(0,len(coordinates),400):
        raw=canonical_json(coordinates[offset:offset+400])
        for row in conn.execute('''WITH requested AS(SELECT json_extract(value,'$[0]') tmdb_id,
            json_extract(value,'$[1]') season,json_extract(value,'$[2]') episode FROM json_each(?))
            SELECT p.tmdb_id,p.season,p.episode,p.provider_id FROM requested r
            JOIN episode_provider_head h ON h.tmdb_id=r.tmdb_id JOIN episode_provider_episode p
            ON p.snapshot_id=h.snapshot_id AND p.tmdb_id=h.tmdb_id AND p.season=r.season AND p.episode=r.episode
            WHERE p.state='observed' ''',(raw,)):
            result[NativeCoordinate(row['tmdb_id'],row['season'],row['episode'])]=row['provider_id']
    return result


def _assert_observed_alias(observed: dict[NativeCoordinate,int | None],alias: dict) -> None:
    coordinate=NativeCoordinate(alias['tmdb_id'],alias['season'],alias['episode'])
    if coordinate not in observed or alias['tmdb_episode_id'] is not None and alias['tmdb_episode_id']!=observed[coordinate]:
        raise EpisodeIdentityError('identity_association_alias_changed')


def _scope_preparing(conn: sqlite3.Connection,series: str) -> None:
    conn.execute('''INSERT INTO episode_execution_scope VALUES(?,'preparing',1,NULL,?) ON CONFLICT(series_id)
        DO UPDATE SET state='preparing',revision=episode_execution_scope.revision+1,updated_at=excluded.updated_at''',(series,utc_stamp()))


def _publish_if_cached(conn: sqlite3.Connection,series_id: str) -> None:
    member=conn.execute('''SELECT e.tmdb_id FROM episode_external_series e JOIN episode_provider_head h ON h.tmdb_id=e.tmdb_id
        WHERE e.series_id=? ORDER BY e.tmdb_id LIMIT 1''',(series_id,)).fetchone()
    if member:publish_observations(conn,member['tmdb_id'])
    else:conn.execute('UPDATE episode_series SET revision=revision+1,active_snapshot_id=NULL,updated_at=? WHERE id=?',(utc_stamp(),series_id))


def _reconcile_tasks(conn: sqlite3.Connection,association: str,series_ids: Sequence[str]) -> dict[str,int]:
    marks=','.join('?' for _ in series_ids)
    tasks=conn.execute(f'''SELECT t.* FROM pipeline_task t JOIN episode_task_binding b ON b.task_id=t.id
        JOIN episode_identity e ON e.id=b.episode_id WHERE e.series_id IN({marks})
        AND t.state NOT IN('completed','adopted','cancelled') ORDER BY t.id LIMIT ?''',
        (*series_ids,MAX_ASSOCIATED_EPISODES+1)).fetchall()
    if len(tasks)>MAX_ASSOCIATED_EPISODES:raise EpisodeIdentityError('identity_association_limit')
    held=rematch=unchanged=0
    for row in tasks:
        task=dict(row);value=json.loads(task.get('delivery_context_json') or '{}')
        if value.get('schema')!=2:continue
        try:
            validate_episode_binding(conn,task,FrozenDeliveryContextV2(**value))
            proof=conn.execute('SELECT proof_json,proof_sha256 FROM episode_reservation_proof WHERE task_id=? AND reservation_id=?',
                (task['id'],task.get('delivery_reservation_id'))).fetchone()
            if proof:
                payload=json.loads(proof['proof_json']);claim=dict(payload['claim']);claim['episodes']=tuple(claim['episodes'])
                if digest(payload)!=proof['proof_sha256'] or EpisodeResolver(conn).resolve(SourceClaim(**claim)).dependency_sha256!=payload['dependency_sha256']:
                    raise EpisodeIdentityError('identity_mapping_changed')
            if conn.execute('SELECT 1 FROM episode_task_file_evidence WHERE task_id=?',(task['id'],)).fetchone():
                from .files import assert_task_file_evidence
                assert_task_file_evidence(conn,task['id'])
            unchanged+=1;continue
        except (EpisodeIdentityError,DeliveryContextError):
            pass
        effect=bool(task.get('delivery_intent_id') or task.get('delivery_receipt_id') or task.get('organizer_intent_json')
            or task.get('organizer_proof_json') or task.get('cloud_file_id') or task.get('transferred_cloud_file_id'))
        if task.get('transfer_job_id'):
            transfer=conn.execute('SELECT state FROM transfer_job WHERE id=?',(task['transfer_job_id'],)).fetchone()
            effect=effect or bool(transfer and transfer['state']!='pending') or bool(conn.execute(
                'SELECT 1 FROM delivery_transfer_submit_guard WHERE transfer_job_id=?',(task['transfer_job_id'],)).fetchone())
        if effect:
            conn.execute('''UPDATE pipeline_task SET delivery_hold_reason=COALESCE(delivery_hold_reason,'identity_mapping_changed'),
                delivery_held_at=COALESCE(delivery_held_at,?),lease_until=NULL,updated_at=? WHERE id=?''',(utc_stamp(),utc_stamp(),task['id']))
            target=task['state'];held+=1
        else:
            if task.get('delivery_reservation_id'):
                from app.application.delivery_reservation import DeliveryReservationService
                DeliveryReservationService(conn).cancel_task_claim_in_transaction(task['id'])
            else:
                conn.execute("UPDATE pipeline_task SET state='cancelled',lease_until=NULL,next_run_at=NULL,updated_at=? WHERE id=?",(utc_stamp(),task['id']))
            conn.execute('''INSERT INTO episode_mapping_rematch VALUES(?,?,?,'pending',?) ON CONFLICT(task_id)
                DO UPDATE SET association_id=excluded.association_id,state='pending',updated_at=excluded.updated_at''',
                (task['id'],task['subscription_id'],association,utc_stamp()))
            target='cancelled';rematch+=1
        conn.execute('''INSERT INTO pipeline_event(id,task_id,subscription_id,stage,from_state,to_state,level,detail,created_at)
            VALUES(?,?,?,'identity',?,?,'info',?,?)''',(str(uuid4()),task['id'],task['subscription_id'],task['state'],target,
            '剧集对应关系已变化，保留原执行证据并暂停核对' if effect else '剧集对应关系已变化，未执行的需求等待重新匹配',utc_stamp()))
    return {'held':held,'rematch':rematch,'unchanged':unchanged}


def associate_series(conn: sqlite3.Connection, *, command_id: str,primary_tmdb_id: int,secondary_tmdb_id: int,
                     expected_primary_revision: int,expected_secondary_revision: int,pairs: Sequence[EpisodePair]) -> dict:
    try:
        valid_id=str(UUID(command_id))==command_id
    except (ValueError,TypeError,AttributeError):
        valid_id=False
    if (not valid_id or primary_tmdb_id==secondary_tmdb_id or len(pairs)>MAX_ASSOCIATED_EPISODES
            or any(type(n) is not int or n<1 for n in (primary_tmdb_id,secondary_tmdb_id))
            or any(type(n) is not int or n<0 for n in (expected_primary_revision,expected_secondary_revision))):
        raise EpisodeIdentityError('identity_association_invalid')
    request=digest([primary_tmdb_id,secondary_tmdb_id,expected_primary_revision,expected_secondary_revision,[asdict(pair) for pair in pairs]])
    store=EpisodeIdentityStore(conn)
    with store.write():
        prior=conn.execute('SELECT * FROM episode_series_association WHERE id=?',(command_id,)).fetchone()
        if prior:
            if prior['request_sha256']!=request:raise EpisodeIdentityError('identity_association_command_conflict')
            return {'id':prior['id'],'state':prior['state'],'revision':prior['revision'],'idempotent':True,
                    **json.loads(prior['applied_json']).get('tasks',{})}
        primary=conn.execute('SELECT s.* FROM episode_series s JOIN episode_external_series e ON e.series_id=s.id WHERE e.tmdb_id=?',(primary_tmdb_id,)).fetchone()
        secondary=conn.execute('SELECT s.* FROM episode_series s JOIN episode_external_series e ON e.series_id=s.id WHERE e.tmdb_id=?',(secondary_tmdb_id,)).fetchone()
        if (not primary or not secondary or primary['id']==secondary['id'] or primary['primary_tmdb_id']!=primary_tmdb_id
                or secondary['primary_tmdb_id']!=secondary_tmdb_id
                or primary['revision']!=expected_primary_revision or secondary['revision']!=expected_secondary_revision):
            raise EpisodeIdentityError('identity_association_revision_conflict')
        if conn.execute('SELECT count(*) FROM episode_external_series WHERE series_id=?',(secondary['id'],)).fetchone()[0]!=1:
            raise EpisodeIdentityError('identity_association_group_requires_review')
        if conn.execute('SELECT count(*) FROM episode_external_series WHERE series_id=?',(primary['id'],)).fetchone()[0]>=100:
            raise EpisodeIdentityError('identity_association_limit')
        aliases=_aliases(conn,secondary_tmdb_id)
        source={NativeCoordinate(r['tmdb_id'],r['season'],r['episode']):r for r in aliases}
        target_rows=conn.execute('''SELECT a.* FROM episode_external_alias a JOIN episode_external_series e ON e.tmdb_id=a.tmdb_id
            WHERE e.series_id=? AND a.state='active' LIMIT ?''',(primary['id'],MAX_ASSOCIATED_EPISODES+1)).fetchall()
        if len(target_rows)>MAX_ASSOCIATED_EPISODES:raise EpisodeIdentityError('identity_association_limit')
        targets={NativeCoordinate(r['tmdb_id'],r['season'],r['episode']):dict(r) for r in target_rows}
        observed=_observed_aliases(conn,[*aliases,*targets.values()])
        mapping: dict[str,str]={};used: set[str]=set();dependencies=set()
        for pair in pairs:
            left=source.get(pair.source);right=targets.get(pair.target)
            if (any(type(n) is not int or n<0 for n in (pair.source.season,pair.target.season))
                    or any(type(n) is not int or n<1 for n in (pair.source.tmdb_id,pair.target.tmdb_id,pair.source.episode,pair.target.episode))
                    or not left or left['state']!='active' or not right or pair.source.tmdb_id!=secondary_tmdb_id
                    or (pair.source.season==0)!=(pair.target.season==0)):
                raise EpisodeIdentityError('identity_episode_pair_invalid')
            _assert_observed_alias(observed,left);_assert_observed_alias(observed,right)
            target=canonical_episode(conn,right['episode_id'])
            if left['episode_id'] in mapping or target in used:
                raise EpisodeIdentityError('identity_non_one_to_one_pair')
            mapping[left['episode_id']]=target;used.add(target)
            if pair.target.tmdb_id!=primary_tmdb_id:dependencies.add(pair.target.tmdb_id)
        # Exact provider IDs may add finite pairs; similar names and dates do not.
        by_provider: dict[int,set[str]]={}
        for row in targets.values():
            if row['tmdb_episode_id'] is not None:by_provider.setdefault(row['tmdb_episode_id'],set()).add(row['episode_id'])
        for left in aliases:
            exact=by_provider.get(left['tmdb_episode_id'],set())
            if left['state']=='active' and len(exact)==1 and left['episode_id'] not in mapping:
                coordinate=NativeCoordinate(left['tmdb_id'],left['season'],left['episode'])
                if observed.get(coordinate)!=left['tmdb_episode_id']:continue
                target=canonical_episode(conn,next(iter(exact)))
                if target in used:raise EpisodeIdentityError('identity_non_one_to_one_pair')
                matching=[r for r in targets.values() if r['tmdb_episode_id']==left['tmdb_episode_id'] and r['episode_id']==target]
                if not any(observed.get(NativeCoordinate(r['tmdb_id'],r['season'],r['episode']))==left['tmdb_episode_id'] for r in matching):continue
                if any((r['season']==0)!=(left['season']==0) for r in matching):
                    raise EpisodeIdentityError('identity_episode_pair_invalid')
                if not any(r['tmdb_id']==primary_tmdb_id for r in matching):
                    dependencies.update(r['tmdb_id'] for r in matching)
                mapping[left['episode_id']]=target;used.add(target)
        identities=[dict(row) for row in conn.execute('SELECT * FROM episode_identity WHERE series_id=? LIMIT ?',
            (secondary['id'],MAX_ASSOCIATED_EPISODES+1))]
        if len(identities)>MAX_ASSOCIATED_EPISODES:raise EpisodeIdentityError('identity_association_limit')
        before={'primary':dict(primary),'secondary':dict(secondary),'aliases':aliases,'identities':identities}
        if len(canonical_json(before).encode())>8*1024*1024:raise EpisodeIdentityError('identity_association_limit')
        now=utc_stamp()
        conn.execute("INSERT INTO episode_series_association VALUES(?,?,?,?,?,1,'active',?,?,?, ?,?)",
            (command_id,primary['id'],secondary['id'],secondary_tmdb_id,primary_tmdb_id,request,canonical_json(before),'{}',now,now))
        conn.execute('UPDATE episode_external_series SET series_id=?,evidence_kind=\'manual\' WHERE tmdb_id=?',(primary['id'],secondary_tmdb_id))
        conn.execute('UPDATE episode_identity SET series_id=? WHERE series_id=?',(primary['id'],secondary['id']))
        for source_id,target_id in mapping.items():
            conn.execute('''INSERT INTO episode_content_redirect VALUES(?,?,?,'active',?) ON CONFLICT(episode_id)
                DO UPDATE SET canonical_episode_id=excluded.canonical_episode_id,association_id=excluded.association_id,state='active',updated_at=excluded.updated_at''',
                (source_id,target_id,command_id,now))
            conn.execute("UPDATE episode_external_alias SET episode_id=?,evidence_kind='manual',updated_at=? WHERE tmdb_id=? AND episode_id=?",
                (target_id,now,secondary_tmdb_id,source_id))
        conn.execute('UPDATE episode_series SET active_snapshot_id=NULL,revision=revision+1,updated_at=? WHERE id=?',(now,secondary['id']))
        conn.execute('UPDATE episode_source_statement_head SET active=0,revision=revision+1,updated_at=? WHERE series_id=? AND active=1',(now,secondary['id']))
        _scope_preparing(conn,primary['id']);_scope_preparing(conn,secondary['id'])
        _publish_if_cached(conn,primary['id'])
        applied_aliases=_aliases(conn,secondary_tmdb_id)
        previous_coords={(r['season'],r['episode']) for r in aliases}
        for row in applied_aliases:
            if row['evidence_kind']=='external_id' and (row['season'],row['episode']) not in previous_coords:
                matching=[r for r in targets.values() if r['tmdb_episode_id']==row['tmdb_episode_id'] and r['episode_id']==row['episode_id']]
                if not any(r['tmdb_id']==primary_tmdb_id for r in matching):dependencies.update(r['tmdb_id'] for r in matching)
        applied={'aliases':applied_aliases,'mapping':mapping,
                 'pairs':[asdict(pair) for pair in pairs],'dependsOnTmdbIds':sorted(dependencies)}
        conn.execute('UPDATE episode_series_association SET applied_json=? WHERE id=?',(canonical_json(applied),command_id))
        result=_reconcile_tasks(conn,command_id,(primary['id'],secondary['id']))
        conn.execute('UPDATE episode_series_association SET applied_json=? WHERE id=?',
            (canonical_json({**applied,'tasks':result}),command_id))
        store.record_event(primary['id'],'series_associated',{'associationId':command_id,'secondaryTmdbId':secondary_tmdb_id,
            'primaryTmdbId':primary_tmdb_id,'confirmedPairs':len(mapping),'tasks':result})
        return {'id':command_id,'state':'active','revision':1,'idempotent':False,**result}


def withdraw_association(conn: sqlite3.Connection,association_id: str, *, expected_revision: int) -> dict:
    store=EpisodeIdentityStore(conn)
    with store.write():
        link=conn.execute('SELECT * FROM episode_series_association WHERE id=?',(association_id,)).fetchone()
        if link and link['state']=='withdrawn' and link['revision']==expected_revision+1:
            return {'id':association_id,'state':'withdrawn','revision':link['revision'],'idempotent':True,
                    **json.loads(link['applied_json']).get('withdrawalTasks',{})}
        if not link or link['revision']!=expected_revision or link['state']!='active':
            raise EpisodeIdentityError('identity_association_revision_conflict')
        if conn.execute('''SELECT 1 FROM episode_series_association a,json_each(a.applied_json,'$.dependsOnTmdbIds') d
            WHERE a.state='active' AND a.id!=? AND d.value=? LIMIT 1''',(association_id,link['secondary_tmdb_id'])).fetchone():
            raise EpisodeIdentityError('identity_association_has_dependents')
        # New exact-provider aliases can appear after the association's first
        # snapshot. Their real dependency must also survive a parent withdrawal.
        if conn.execute('''SELECT 1 FROM episode_external_alias parent
            JOIN episode_external_alias child ON child.tmdb_episode_id=parent.tmdb_episode_id
                AND child.episode_id=parent.episode_id AND child.tmdb_id!=parent.tmdb_id
            JOIN episode_series_association dependent ON dependent.secondary_tmdb_id=child.tmdb_id
                AND dependent.state='active' AND dependent.id!=?
            WHERE parent.tmdb_id=? AND parent.state='active' AND child.state='active' AND child.evidence_kind='external_id'
              AND NOT EXISTS(SELECT 1 FROM episode_external_alias independent WHERE independent.tmdb_id=?
                AND independent.tmdb_episode_id=parent.tmdb_episode_id AND independent.episode_id=parent.episode_id
                AND independent.state='active') LIMIT 1''',
                (association_id,link['secondary_tmdb_id'],link['primary_tmdb_id'])).fetchone():
            raise EpisodeIdentityError('identity_association_has_dependents')
        before=json.loads(link['before_json']);applied=json.loads(link['applied_json'])
        member=conn.execute('SELECT series_id FROM episode_external_series WHERE tmdb_id=?',(link['secondary_tmdb_id'],)).fetchone()
        if not member or member['series_id']!=link['primary_series_id']:
            raise EpisodeIdentityError('identity_association_member_changed')
        current=_aliases(conn,link['secondary_tmdb_id'])
        by_coordinate={(r['season'],r['episode']):r for r in current}
        for row in applied['aliases']:
            actual=by_coordinate.get((row['season'],row['episode']))
            if (actual is None or actual['episode_id']!=row['episode_id'] or actual['state']!=row['state']
                    or row['tmdb_episode_id'] is not None and actual['tmdb_episode_id']!=row['tmdb_episode_id']):
                raise EpisodeIdentityError('identity_association_alias_changed')
        conn.execute('UPDATE episode_external_series SET series_id=? WHERE tmdb_id=?',(link['secondary_series_id'],link['secondary_tmdb_id']))
        conn.execute("UPDATE episode_content_redirect SET state='withdrawn',updated_at=? WHERE association_id=?",(utc_stamp(),association_id))
        old={(r['season'],r['episode']):r for r in before['aliases']}
        for row in current:
            original=old.get((row['season'],row['episode']))
            identifier=original['episode_id'] if original else identity_id('native',f"{row['tmdb_id']}:{row['season']}:{row['episode']}")
            conn.execute('INSERT OR IGNORE INTO episode_identity VALUES(?,?,?,?)',
                (identifier,link['secondary_series_id'],'special' if row['season']==0 else 'main',utc_stamp()))
            conn.execute('UPDATE episode_identity SET series_id=? WHERE id=?',(link['secondary_series_id'],identifier))
            conn.execute('UPDATE episode_external_alias SET episode_id=?,evidence_kind=?,updated_at=? WHERE tmdb_id=? AND season=? AND episode=?',
                (identifier,original['evidence_kind'] if original else 'native',utc_stamp(),row['tmdb_id'],row['season'],row['episode']))
        for identity in before['identities']:
            conn.execute('UPDATE episode_identity SET series_id=? WHERE id=?',(link['secondary_series_id'],identity['id']))
        conn.execute('UPDATE episode_series_association SET state=\'withdrawn\',revision=revision+1,updated_at=? WHERE id=?',(utc_stamp(),association_id))
        _scope_preparing(conn,link['primary_series_id']);_scope_preparing(conn,link['secondary_series_id'])
        _publish_if_cached(conn,link['primary_series_id']);_publish_if_cached(conn,link['secondary_series_id'])
        result=_reconcile_tasks(conn,association_id,(link['primary_series_id'],link['secondary_series_id']))
        conn.execute('UPDATE episode_series_association SET applied_json=? WHERE id=?',
            (canonical_json({**applied,'withdrawalTasks':result}),association_id))
        store.record_event(link['primary_series_id'],'series_association_withdrawn',{'associationId':association_id,'tasks':result})
        return {'id':association_id,'state':'withdrawn','revision':expected_revision+1,**result}
