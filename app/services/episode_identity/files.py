"""Original filenames resolve through the same finite indices as captions.

Callers must remove the generated transfer root while capturing observations.
Neither a generated root nor a file's byte size establishes episode identity.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, replace
import json
from pathlib import PurePosixPath
import re
import sqlite3
from uuid import uuid4

from app.contracts.episode_identity import CoordinateQuery, EpisodeIdentityError, ResolutionStatus, SourceClaim, canonical_json, digest, utc_stamp,coordinate_leaf
from app.contracts.episode_source import ObservedFileMatch, OriginalFileObservation
from app.services.organizer import VIDEO_EXTENSIONS
from app.services.share_pick import names_work
from .declarations import parse_declarations
from .resolver import EpisodeResolver
from .season_guard import CROSS_SEASON, season_collision
from .store import EpisodeIdentityStore
from .source_store import EpisodeSourceStore
from .torrent_scope import from_statement

MAX_ORIGINAL_FILES = 10000
MAX_FILE_OBSERVATION_BYTES = 4*1024*1024
_SEASON_FOLDER = re.compile(r'(?:season\s*|s\s*)(\d{1,3})|第\s*(\d{1,3})\s*季',re.I)
_BARE_EPISODE = re.compile(r'0*(\d{1,3})')
_NUMBER_LABEL = re.compile(r'(?:[sSeEpP0-9 ._\-\[\]()]+)')


def capture_original_files(files: Iterable[Mapping[str,object]], generated_root: str) -> tuple[OriginalFileObservation,...]:
    root=PurePosixPath(generated_root)
    if not root.is_absolute() or '..' in root.parts or str(root)!=generated_root or generated_root=='/':
        raise EpisodeIdentityError('original_file_root_invalid')
    result=[];seen=set()
    for offset,file in enumerate(files):
        if offset>=MAX_ORIGINAL_FILES:
            raise EpisodeIdentityError('original_file_limit')
        if file.get('is_dir'):
            continue
        file_id,path,name=file.get('id'),file.get('path'),file.get('name')
        if (not isinstance(file_id,str) or not file_id or len(file_id)>256 or file_id in seen
                or not isinstance(path,str) or not isinstance(name,str)):
            raise EpisodeIdentityError('original_file_identity_invalid')
        value=PurePosixPath(path)
        if '..' in value.parts or str(value)!=path or value.name!=name:
            raise EpisodeIdentityError('original_file_path_invalid')
        try:
            relative=value.relative_to(root).as_posix()
        except ValueError:
            raise EpisodeIdentityError('original_file_outside_transfer_root') from None
        size=file.get('size')
        if size is not None and (type(size) is not int or size<0):
            raise EpisodeIdentityError('original_file_size_invalid')
        provider_digest=file.get('sha1')
        if provider_digest is not None and (not isinstance(provider_digest,str) or not re.fullmatch('[a-fA-F0-9]{40}',provider_digest)):
            raise EpisodeIdentityError('original_file_digest_invalid')
        result.append(OriginalFileObservation(file_id,relative,size,provider_digest));seen.add(file_id)
    return tuple(result)


def resolve_original_files(conn: sqlite3.Connection,source: SourceClaim,files: Sequence[OriginalFileObservation],
                           *, checkpoint: Callable[[],None] = lambda:None) -> tuple[ObservedFileMatch,...]:
    if not conn.in_transaction:
        raise RuntimeError('original_file_requires_read_snapshot')
    if source.declaration_id is None or len(files)>MAX_ORIGINAL_FILES:
        raise EpisodeIdentityError('original_statement_required')
    statement=EpisodeSourceStore(conn).frozen_statement(source)
    owners={r['series_id'] for r in conn.execute('''SELECT DISTINCT s.series_id FROM episode_source_statement_head h
        JOIN episode_source_statement s ON s.id=h.statement_id WHERE h.origin_id=? AND h.active=1''',(source.origin_id,))}
    source_only=owners=={source.series_id}
    from .manual_preview import work_titles
    titles=[statement["title"], *work_titles(conn,source.series_id)]
    scope = from_statement(statement)
    if scope is None:
        return resolve_file_coordinates(conn,source.series_id,files,titles,source_only=source_only,source=source,checkpoint=checkpoint)
    approved = [f for f in files if scope.permits(f)] if scope.layout_matches(files) else []
    selected: dict[str, ObservedFileMatch] = {}
    if len(approved) == 1:
        selected = {m.file.file_id: m for m in resolve_file_coordinates(
            conn, source.series_id, approved, titles, source_only=source_only, source=source, checkpoint=checkpoint,
        )}
    return tuple(selected.get(f.file_id) or ObservedFileMatch(f, (), "metadata_incomplete", "torrent_member_not_approved") for f in files)


def resolve_file_coordinates(conn: sqlite3.Connection,series_id: str,files: Sequence[OriginalFileObservation],titles: Sequence[str],
                             *, source_only: bool=False,source: SourceClaim | None=None,
                             checkpoint: Callable[[],None]=lambda:None) -> tuple[ObservedFileMatch,...]:
    """Interpret observed names in an explicitly selected work; never synthesize one."""
    if not conn.in_transaction:raise RuntimeError('original_file_requires_read_snapshot')
    if len(files)>MAX_ORIGINAL_FILES:raise EpisodeIdentityError('original_file_limit')
    if source is not None:
        EpisodeSourceStore(conn).frozen_statement(source)
        if source.series_id!=series_id:raise EpisodeIdentityError('original_file_work_scope_changed')
    prepared: list[CoordinateQuery | None]=[];results=[]
    query: CoordinateQuery | None
    grouped: dict[int | None,set[int]]={}
    for offset,file in enumerate(files):
        if offset%128==0:
            checkpoint()
        path=PurePosixPath(file.original_relative_path)
        if (path.is_absolute() or '..' in path.parts or str(path)!=file.original_relative_path
                or not file.file_id or len(file.file_id)>256):
            raise EpisodeIdentityError('original_file_path_invalid')
        reason=None
        declarations=parse_declarations(path.name,file_name=True) if path.suffix.lower() in VIDEO_EXTENSIONS else ()
        if path.suffix.lower() not in VIDEO_EXTENSIONS:
            reason='not_a_video'
        if not declarations and _BARE_EPISODE.fullmatch(path.stem):
            number=int(path.stem)
            if number>0:
                declarations=parse_declarations(f'E{number}')
        own_name=names_work(path.stem,titles)
        parent_name=any(names_work(part,titles) for part in path.parts[:-1])
        seasons={int(m.group(1) or m.group(2)) for part in path.parts[:-1] if (m:=_SEASON_FOLDER.fullmatch(part))}
        if len(seasons)>1:
            reason='original_path_season_conflict'
        if not declarations:
            reason=reason or 'original_episode_not_declared'
        elif len(declarations)!=1 or len(declarations[0].episodes)!=1:
            reason=reason or 'compound_file_requires_review'
        elif declarations[0].excluded:
            reason=reason or 'original_file_excluded'
        elif not own_name and not parent_name and not (source_only and _NUMBER_LABEL.fullmatch(declarations[0].title)):
            reason=reason or 'original_work_not_confirmed'
        if reason:
            prepared.append(None);results.append(ObservedFileMatch(file,(),'conflict' if reason=='original_path_season_conflict' else 'metadata_incomplete',reason))
            continue
        declaration=declarations[0]
        season=declaration.season if declaration.season is not None else next(iter(seasons)) if seasons else None
        if declaration.season is not None and seasons and declaration.season not in seasons:
            prepared.append(None);results.append(ObservedFileMatch(file,(),'conflict','original_path_season_conflict'))
            continue
        query=CoordinateQuery(series_id,declaration.episodes,season)
        prepared.append(query);results.append(ObservedFileMatch(file,(),'metadata_incomplete','file_not_resolved'))
        grouped.setdefault(season,set()).update(query.episodes)
    resolver=EpisodeResolver(conn)
    lookup={}
    from .numbering_review import PREFIX, release_label, release_scope
    reviewed = resolver.resolve(source) if source and (source.variant_id or "").startswith(PREFIX) else None
    reviewed_scope = release_scope(conn,source) if reviewed and source else None
    for season,numbers in grouped.items():
        checkpoint()
        value=resolver.resolve_coordinates(CoordinateQuery(series_id,tuple(sorted(numbers)),season),origin_id=source.origin_id if source else None)
        lookup.update({(season,m.declared_episode):(value,m) for m in value.matches})
    fallback: dict[int | None,set[int]]={}
    confirmed=EpisodeSourceStore(conn).confirmed_coordinates(source) if source is not None and source.mode!='auto' else set()
    for query in prepared:
        if query is None:
            continue
        entry=lookup.get((query.season,query.episodes[0]))
        # A confirmed source interpretation may disambiguate the exact same
        # explicit file coordinate. It cannot invent a missing season or turn
        # a differently numbered file into the caption's expected episode.
        unresolved=entry is None or len(entry[1].episode_ids)!=1 or entry[1].output is None or entry[1].reason is not None
        if (unresolved and source is not None and source.mode!='auto' and query.season==source.season
                and query.episodes[0] in confirmed and reviewed is None):
            fallback.setdefault(query.season,set()).add(query.episodes[0])
    for season,numbers in fallback.items():
        assert source is not None
        value=resolver.resolve_coordinates(CoordinateQuery(series_id,tuple(sorted(numbers)),season,
            source.mode,source.source_tmdb_id,source.variant_id))
        lookup.update({(season,m.declared_episode):(value,m) for m in value.matches})
    # A bare filename cannot clear an explicit season conflict in the frozen caption.
    source_numbers = set(source.episodes) if source and source.mode == "auto" else set()
    collisions: dict[tuple[int, int], bool] = {}
    for offset,query in enumerate(prepared):
        if query is None:
            continue
        if reviewed and source and query.season == source.season and query.episodes == source.episodes:
            file = files[offset]
            label = release_label(PurePosixPath(file.original_relative_path).name)
            if (reviewed_scope is None or not label or label.casefold() != reviewed_scope[1].casefold()
                    or reviewed.status != ResolutionStatus.RESOLVED or not reviewed.matches):
                results[offset]=ObservedFileMatch(file,(),"conflict","reviewed_source_filename_not_confirmed")
            else:
                match=reviewed.matches[0]
                results[offset]=ObservedFileMatch(file,match.episode_ids,"resolved","resolved",query,
                    digest([asdict(query),asdict(match),reviewed.dependency_sha256]))
            continue
        entry=lookup.get((query.season,query.episodes[0]))
        if entry is None:
            continue
        value,match=entry
        value=coordinate_leaf(value,query.episodes[0])
        resolved=len(match.episode_ids)==1 and match.output is not None and match.reason is None
        selected=replace(value.query,episodes=query.episodes)
        if (resolved and source and source.season and query.season is None and value.snapshot_id
                and match.output and match.output.episode == match.declared_episode in source_numbers):
            key = (match.output.tmdb_id, match.output.season)
            if key not in collisions:
                collisions[key] = season_collision(conn, value.snapshot_id, source.season, *key)
            if collisions[key]:
                results[offset] = ObservedFileMatch(files[offset], match.episode_ids, "ambiguous", CROSS_SEASON, selected)
                continue
        dependency=digest([asdict(selected),asdict(match)])
        results[offset]=ObservedFileMatch(files[offset],match.episode_ids,'resolved' if resolved else value.status.value,
            'resolved' if resolved else match.reason or value.reason,selected,dependency)
    return tuple(results)


def record_original_observation(conn: sqlite3.Connection,source: SourceClaim,files: Sequence[OriginalFileObservation],
                                *, stage: str, complete: bool, transfer_job_id: str | None = None) -> str:
    if source.declaration_id is None or stage not in ('share','received') or type(complete) is not bool:
        raise EpisodeIdentityError('original_observation_invalid')
    raw=canonical_json([asdict(file) for file in files])
    if len(files)>MAX_ORIGINAL_FILES or len(raw.encode())>MAX_FILE_OBSERVATION_BYTES:
        raise EpisodeIdentityError('original_file_limit')
    with EpisodeIdentityStore(conn).write():
        EpisodeSourceStore(conn).frozen_statement(source)
        source_row=conn.execute('SELECT resource_id FROM resource_origin WHERE id=?',(source.origin_id,)).fetchone()
        if source_row is None:
            raise EpisodeIdentityError('original_statement_changed')
        identifier=str(uuid4())
        conn.execute('INSERT INTO episode_original_file_observation VALUES(?,?,?,?,?,?,?,?,?,?)',
            (identifier,source_row['resource_id'],source.declaration_id,transfer_job_id,stage,raw,digest(json.loads(raw)),canonical_json(asdict(source)),int(complete),utc_stamp()))
        return identifier


def _read_observation(conn: sqlite3.Connection,identifier: str) -> tuple[sqlite3.Row,SourceClaim,tuple[OriginalFileObservation,...]]:
    row=conn.execute('SELECT * FROM episode_original_file_observation WHERE id=?',(identifier,)).fetchone()
    if row is None or len(row['files_json'].encode())>MAX_FILE_OBSERVATION_BYTES:
        raise EpisodeIdentityError('original_file_evidence_missing')
    raw=json.loads(row['files_json'])
    if digest(raw)!=row['files_sha256'] or not isinstance(raw,list) or len(raw)>MAX_ORIGINAL_FILES:
        raise EpisodeIdentityError('original_file_evidence_corrupt')
    value=json.loads(row['source_claim_json']);value['episodes']=tuple(value['episodes'])
    source=SourceClaim(**value)
    if source.declaration_id!=row['statement_id']:
        raise EpisodeIdentityError('original_file_evidence_corrupt')
    EpisodeSourceStore(conn).frozen_statement(source)
    files=tuple(OriginalFileObservation(**file) for file in raw)
    if len({f.file_id for f in files})!=len(files):
        raise EpisodeIdentityError('original_file_evidence_corrupt')
    return row,source,files


def _verified_reuse(conn: sqlite3.Connection, task_id: str, observation_id: str,
                    file_id: str, source: SourceClaim) -> bool:
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name='episode_prior_download_reuse' AND type='table'",
    ).fetchone():
        return False
    row = conn.execute(
        "SELECT * FROM episode_prior_download_reuse WHERE task_id=?", (task_id,),
    ).fetchone()
    if row is None:
        return False
    transfer = conn.execute(
        """SELECT t.*,s.request_sha256,s.task_id AS original_task FROM transfer_job t
           JOIN episode_transfer_submission s ON s.transfer_job_id=t.id
           JOIN delivery_transfer_submit_guard g ON g.transfer_job_id=t.id
           JOIN pipeline_task p ON p.id=? AND p.transfer_job_id=t.id
           JOIN transfer_job_task l ON l.task_id=p.id AND l.transfer_job_id=t.id
           JOIN delivery_reservation r ON r.id=p.delivery_reservation_id AND r.transfer_job_id=t.id
           JOIN delivery_reservation_claim c ON c.reservation_id=r.id AND c.task_id=p.id
           WHERE t.id=? AND t.drive_id=? AND t.updated_at=? AND t.state='completed'
             AND t.receive_phase='completed' AND t.submitted_at IS NOT NULL
             AND r.phase='completed' AND r.submit_attempt_count=0 AND c.state='active'
             AND s.no_effect_at IS NULL""",
        (task_id, row["transfer_id"], row["drive_id"], row["transfer_version"]),
    ).fetchone()
    if (
        transfer is None or row["request_sha256"] != transfer["request_sha256"]
        or row["observation_id"] != observation_id or row["file_id"] != file_id
        or row["claim_sha256"] != digest(asdict(source))
    ):
        raise EpisodeIdentityError("original_file_reuse_changed")
    from .submission import received_submission

    frozen, _ = received_submission(conn, transfer, transfer["original_task"])
    if (
        frozen.series_id != source.series_id or frozen.season != source.season
        or len(source.episodes) != 1 or source.episodes[0] not in frozen.episodes
        or source.excluded or frozen.excluded
    ):
        raise EpisodeIdentityError("original_file_reuse_changed")
    if len(frozen.episodes) > 1:
        from app.application.acquisition import physical_root
        from app.application.transfer_recovery import historical_pack_member, isolated_historical_pack
        from .execution_files import _received_manifest

        binding = conn.execute(
            "SELECT * FROM transfer_target_binding WHERE transfer_id=?", (transfer["id"],),
        ).fetchone()
        listed = _received_manifest(transfer)
        if not binding or not isolated_historical_pack(dict(binding), dict(transfer), listed):
            raise EpisodeIdentityError("original_file_reuse_changed")
        task = conn.execute("SELECT delivery_context_json FROM pipeline_task WHERE id=?", (task_id,)).fetchone()
        context = json.loads(task[0])
        root = physical_root(conn, transfer)
        observations = capture_original_files(listed, root)
        result = historical_pack_member(
            frozen, source, resolve_original_files(conn, source, observations),
            context["episode_identity_id"],
        )
        if not result or result.file_id != file_id or "/" in result.original_relative_path:
            raise EpisodeIdentityError("original_file_reuse_changed")
    return True


def attach_task_file_evidence(conn: sqlite3.Connection,task_id: str,observation_id: str,file_id: str) -> None:
    with EpisodeIdentityStore(conn).write():
        observation,source,files=_read_observation(conn,observation_id)
        task=conn.execute('SELECT * FROM pipeline_task WHERE id=?',(task_id,)).fetchone()
        recovery=(task is not None and task['state']=='failed'
                  and task['failure_code'] in ('file_identity_unconfirmed','file_target_conflict'))
        if task is None or (task['state'] not in ('transferring','pending_organize') and not recovery) or task['delivery_hold_reason']:
            raise EpisodeIdentityError('identity_task_not_active')
        context=json.loads(task['delivery_context_json'] or '{}')
        if (context.get('schema')!=2
                or observation['stage']!='received' or observation['transfer_job_id']!=task['transfer_job_id']):
            raise EpisodeIdentityError('original_file_transfer_scope_changed')
        transfer=conn.execute('''SELECT t.* FROM transfer_job t JOIN delivery_transfer_submit_guard g ON g.transfer_job_id=t.id
            WHERE t.id=? AND t.state='completed' ''',(observation['transfer_job_id'],)).fetchone()
        claim=conn.execute("SELECT 1 FROM delivery_reservation_claim WHERE task_id=? AND state='active'",(task_id,)).fetchone()
        if (transfer is None or claim is None or transfer['drive_id']!=context['drive_id']
                or transfer['target_dir']!=context['transfer_target_dir']):
            raise EpisodeIdentityError('original_file_transfer_scope_changed')
        from .submission import received_submission
        actual_source,_=received_submission(conn,transfer,task_id)
        reused = _verified_reuse(conn, task_id, observation_id, file_id, source)
        if actual_source!=source and not reused:
            raise EpisodeIdentityError('identity_consumed_source_changed')
        match=next((m for m in resolve_original_files(conn,source,files) if m.file.file_id==file_id),None)
        episode=context['episode_identity_id']
        if match is None or match.state!='resolved' or match.episode_ids!=(episode,):
            raise EpisodeIdentityError('original_file_target_unconfirmed')
        if conflicting_file_identity(conn,transfer['id'],file_id,episode):
            raise EpisodeIdentityError('original_file_identity_claim_conflict')
        payload=canonical_json(asdict(match))
        prior=conn.execute('SELECT * FROM episode_task_file_evidence WHERE task_id=?',(task_id,)).fetchone()
        if prior:
            if (prior['file_id'],prior['episode_id'],prior['proof_sha256'])!=(file_id,episode,digest(asdict(match))):
                raise EpisodeIdentityError('original_file_evidence_frozen')
            return
        conn.execute('INSERT INTO episode_task_file_evidence VALUES(?,?,?,?,?,?,?)',
            (task_id,observation_id,file_id,episode,payload,digest(asdict(match)),utc_stamp()))


def assert_task_file_evidence(conn: sqlite3.Connection,task_id: str) -> OriginalFileObservation:
    if not conn.in_transaction:
        raise RuntimeError('original_file_requires_read_snapshot')
    row=conn.execute('''SELECT e.*,t.delivery_context_json,t.transferred_cloud_file_id,t.cloud_file_id FROM episode_task_file_evidence e
        JOIN pipeline_task t ON t.id=e.task_id WHERE e.task_id=?''',(task_id,)).fetchone()
    if row is None or len(row['proof_json'].encode())>MAX_FILE_OBSERVATION_BYTES:
        raise EpisodeIdentityError('original_file_evidence_missing')
    value=json.loads(row['proof_json'])
    if digest(value)!=row['proof_sha256']:
        raise EpisodeIdentityError('original_file_evidence_corrupt')
    context=json.loads(row['delivery_context_json'])
    raw=dict(value['query']);raw['episodes']=tuple(raw['episodes']);query=CoordinateQuery(**raw)
    _,source,files=_read_observation(conn,row['observation_id'])
    _verified_reuse(conn, task_id, row["observation_id"], row["file_id"], source)
    from .numbering_review import PREFIX
    resolver = EpisodeResolver(conn)
    if (source.variant_id or "").startswith(PREFIX):
        # Reviewed releases freeze a proof for the actual file and release
        # mapping. The generic coordinate resolver does not know that scope.
        matches = [m for m in resolve_original_files(conn, source, files) if m.file.file_id == row["file_id"]]
        approved = resolver.resolve(source)
        if (
            len(matches) != 1 or matches[0].state != "resolved"
            or matches[0].episode_ids != (row["episode_id"],)
            or context.get("episode_identity_id") != row["episode_id"]
            or digest(asdict(matches[0])) != row["proof_sha256"]
            or approved.status != ResolutionStatus.RESOLVED or len(approved.matches) != 1
            or approved.matches[0].episode_ids != (row["episode_id"],)
        ):
            raise EpisodeIdentityError('original_file_mapping_changed')
        output = approved.matches[0].output
    else:
        if query.mode!='auto':
            if (source.mode,source.variant_id,source.source_tmdb_id,source.season)!=(query.mode,query.variant_id,query.source_tmdb_id,query.season) or not set(query.episodes)<=EpisodeSourceStore(conn).confirmed_coordinates(source):
                raise EpisodeIdentityError('original_file_interpretation_withdrawn')
        current=resolver.resolve_coordinates(query,origin_id=source.origin_id)
        if (current.status!=ResolutionStatus.RESOLVED or len(current.matches)!=1
                or current.matches[0].episode_ids!=(row['episode_id'],)
                or context.get('episode_identity_id')!=row['episode_id']
                or digest([asdict(query),asdict(current.matches[0])])!=value['dependency_sha256']):
            raise EpisodeIdentityError('original_file_mapping_changed')
        output=current.matches[0].output
        if (output is not None and query.season is None and source.mode == "auto" and source.season and current.snapshot_id
                and output.episode == query.episodes[0] in source.episodes
                and season_collision(conn, current.snapshot_id, source.season, output.tmdb_id, output.season)):
            raise EpisodeIdentityError('original_file_mapping_changed')
    if output is None or (output.tmdb_id,output.season,output.episode)!=tuple(context.get(k) for k in ('output_tmdb_id','output_season','output_episode')):
        raise EpisodeIdentityError('original_file_output_changed')
    file=OriginalFileObservation(**value['file'])
    scope = from_statement(EpisodeSourceStore(conn).frozen_statement(source))
    if scope and (not scope.layout_matches(files) or not scope.permits(file) or file not in files):
        raise EpisodeIdentityError('identity_torrent_scope_changed')
    if file.file_id!=row['file_id']:
        raise EpisodeIdentityError('original_file_evidence_corrupt')
    if (row['transferred_cloud_file_id'] is not None and row['transferred_cloud_file_id']!=file.file_id
            or row['cloud_file_id'] is not None and row['cloud_file_id']!=file.file_id):
        raise EpisodeIdentityError('original_file_selection_changed')
    return file


def assert_same_received_content(expected: OriginalFileObservation,current: Mapping[str,object]) -> None:
    if (current.get('id')!=expected.file_id or expected.size is not None and current.get('size')!=expected.size
            or expected.provider_digest is not None and str(current.get('sha1') or '').lower()!=expected.provider_digest.lower()):
        raise EpisodeIdentityError('original_file_content_changed')


def conflicting_file_identity(conn: sqlite3.Connection,transfer_job_id: str,file_id: str,episode_id: str) -> bool:
    """An account-scoped physical file cannot become two different episodes."""
    if not conn.in_transaction:raise RuntimeError('original_file_requires_read_snapshot')
    from .associations import canonical_episode
    expected=canonical_episode(conn,episode_id)
    rows=conn.execute('''SELECT DISTINCT evidence.episode_id FROM episode_task_file_evidence evidence
        JOIN episode_original_file_observation observation ON observation.id=evidence.observation_id
        JOIN transfer_job previous ON previous.id=observation.transfer_job_id
        WHERE evidence.file_id=? AND previous.drive_id=(SELECT drive_id FROM transfer_job WHERE id=?)
        ORDER BY evidence.episode_id LIMIT 1001''',(file_id,transfer_job_id)).fetchall()
    if len(rows)>1000:raise EpisodeIdentityError('original_file_claim_limit')
    return any(canonical_episode(conn,row['episode_id'])!=expected for row in rows)


def record_acquisition_conflict(conn: sqlite3.Connection,observation_id: str,episode_id: str,code: str,
                                *, selected_file_id: str | None = None) -> None:
    if code not in ('file_target_conflict','complete_files_do_not_contain_target','file_identity_claim_conflict'):
        raise EpisodeIdentityError('file_conflict_code_invalid')
    with EpisodeIdentityStore(conn).write():
        observation,source,files=_read_observation(conn,observation_id)
        if code=='complete_files_do_not_contain_target' and not observation['complete']:
            raise EpisodeIdentityError('partial_files_cannot_prove_absence')
        matches=resolve_original_files(conn,source,files)
        videos=[m for m in matches if m.reason!='not_a_video']
        if code=='file_identity_claim_conflict':
            selected=next((m for m in videos if m.file.file_id==selected_file_id),None)
            if (observation['stage']!='received' or selected is None or selected.state!='resolved'
                    or selected.episode_ids!=(episode_id,) or not observation['transfer_job_id']
                    or not conflicting_file_identity(conn,observation['transfer_job_id'],selected.file.file_id,episode_id)):
                raise EpisodeIdentityError('file_conflict_requires_positive_evidence')
        elif code=='file_target_conflict':
            selected=next((m for m in videos if m.file.file_id==selected_file_id),None)
            if selected is None or selected.state!='resolved' or episode_id in selected.episode_ids:
                raise EpisodeIdentityError('file_conflict_requires_positive_evidence')
        elif not videos or any(m.state!='resolved' or episode_id in m.episode_ids for m in videos):
            raise EpisodeIdentityError('file_absence_not_proven')
        conn.execute('''INSERT INTO episode_acquisition_conflict VALUES(?,?,?,?,'open',1,?)
            ON CONFLICT(resource_id,episode_id) DO UPDATE SET observation_id=excluded.observation_id,
            error_code=excluded.error_code,state='open',revision=episode_acquisition_conflict.revision+1,updated_at=excluded.updated_at''',
            (observation['resource_id'],episode_id,observation_id,code,utc_stamp()))
