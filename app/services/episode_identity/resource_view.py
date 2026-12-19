"""Bounded read projection; neither provider calls nor background services."""
from __future__ import annotations

import base64
from collections import defaultdict
from dataclasses import replace
import json
import sqlite3

from app.contracts.episode_api import (
    EpisodeResolutionPage,EpisodeSeriesOptions,
    EpisodeSourceResolution,NumberingChoice,NumberingOption,
)
from app.contracts.episode_identity import EpisodeIdentityError,Resolution,ResolutionStatus,canonical_json,digest,resolution_leaf
from .resolver import EpisodeResolver
from .projection import project_targets
from .source_store import EpisodeSourceStore


def _cursor(raw: str | None,scope: str) -> tuple[str,int]:
    if raw is None:return '',0
    try:
        if len(raw)>512:raise ValueError
        value=json.loads(base64.urlsafe_b64decode(raw.encode()+b'='*(-len(raw)%4)))
        if (not isinstance(value,list) or len(value)!=3 or value[0]!=scope
                or not isinstance(value[1],str) or len(value[1])!=36 or type(value[2]) is not int or value[2]<1):
            raise ValueError
        return value[1],value[2]
    except (ValueError,TypeError,UnicodeError):
        raise EpisodeIdentityError('source_page_changed_or_cursor_invalid') from None


def _options(conn: sqlite3.Connection,series_id: str,snapshot_id: str | None) -> EpisodeSeriesOptions:
    result=[NumberingOption(label='自动识别',mode='auto')]
    members=conn.execute('''SELECT e.tmdb_id,s.primary_tmdb_id FROM episode_external_series e
        JOIN episode_series s ON s.id=e.series_id WHERE e.series_id=? ORDER BY e.tmdb_id''',(series_id,)).fetchall()
    for member in members:
        title='主 TMDB 原生编号' if member['tmdb_id']==member['primary_tmdb_id'] else '关联 TMDB 原生编号'
        result.append(NumberingOption(label=f"{title}（{member['tmdb_id']}）",mode='native',sourceTmdbId=member['tmdb_id']))
    if snapshot_id:
        variants=conn.execute('''SELECT DISTINCT scheme,variant_id FROM episode_index_variant WHERE snapshot_id=?
            ORDER BY scheme,variant_id LIMIT 513''',(snapshot_id,)).fetchall()
        names={row['id']:row['name'] for row in conn.execute('''SELECT json_extract(g.value,'$.provider_id') id,
            json_extract(g.value,'$.name') name FROM episode_provider_head h JOIN episode_provider_snapshot p ON p.id=h.snapshot_id
            JOIN episode_external_series e ON e.tmdb_id=h.tmdb_id JOIN json_each(p.observation_json,'$.groups') g
            WHERE e.series_id=?''',(series_id,))}
        for offset,row in enumerate(variants):
            variant=row['variant_id']
            if variant.startswith('native:'):
                continue
            group=variant.removeprefix('normalized-group:').removeprefix('group:')
            label=str(names.get(group) or f'剧集组 {offset+1}')[:200]
            if variant.startswith('normalized-group:'):label+=' · 正片编号不计特别篇'
            scheme='连续编号' if row['scheme']=='continuous' else '分季编号'
            result.append(NumberingOption(label=f'{scheme} · {label}',mode=row['scheme'],variantId=variant))
        if not variants:
            schemes=conn.execute('SELECT DISTINCT scheme FROM episode_index_entry WHERE snapshot_id=?',(snapshot_id,)).fetchall()
            for scheme in schemes:
                result.append(NumberingOption(label='已确认连续编号' if scheme['scheme']=='continuous' else '已确认分季编号',mode=scheme['scheme']))
    return EpisodeSeriesOptions(seriesId=series_id,options=result[:512],truncated=len(result)>512)


def pending_numbering_links(conn: sqlite3.Connection, rows: list[sqlite3.Row]) -> dict:
    """Only deep-link source rows belonging to ONE proved segment and ONE live bound task.

    Avoid scanning the source catalogue on ordinary browsing: first check the
    visible page's exact series for live numbering decisions using local metadata.
    A generic unmapped resource is not an instruction to create a task.
    """
    from app.job_center.constants import PIPELINE_VISIBLE_SQL
    from app.pipeline_store.resource_waits import RAW_NUMBERING_SQL
    from app.job_center.read_model import _ATTENTION_SQL, _MEDIA_JOB_STATE_SQL
    from .numbering_review import work_preview

    if not rows:
        return {}
    series=list({r["series_id"] for r in rows})
    active=conn.execute(f"""WITH media_base AS (
        SELECT task.*, b.episode_id AS bound_episode, b.output_tmdb_id AS bound_tmdb,
               {RAW_NUMBERING_SQL} AS source_numbering_wait
          FROM pipeline_task task JOIN episode_task_binding b ON b.task_id=task.id
          JOIN episode_identity identity ON identity.id=b.episode_id
         WHERE identity.series_id IN (SELECT value FROM json_each(?))
           AND b.output_season=task.season AND b.output_episode=task.episode AND {PIPELINE_VISIBLE_SQL}
    ), mapped AS (SELECT *, {_MEDIA_JOB_STATE_SQL} AS state_group FROM media_base)
    SELECT id,updated_at,bound_episode,bound_tmdb,season,episode FROM mapped
     WHERE ({_ATTENTION_SQL})='episode_mapping' ORDER BY id LIMIT 201""",(json.dumps(series),)).fetchall()
    if not active or len(active)>200:
        return {}
    tasks=defaultdict(list)
    for r in active:
        tasks[r["bound_tmdb"],r["bound_episode"],r["season"],r["episode"]].append(r)
    scopes={r["primary_tmdb_id"] for r in rows} & {r["bound_tmdb"] for r in active}
    if len(scopes)>3:
        return {}
    visible={(r["id"],r["number"]) for r in rows}
    links: defaultdict[tuple[str, int], list[dict[str, str]]] = defaultdict(list)
    evidence=defaultdict(set)
    for tmdb in sorted(scopes):
        for proposal in work_preview(conn,tmdb)["proposals"]:
            for pair in proposal["pairs"]:
                if pair["alreadyConfirmed"]:
                    continue
                bound=tasks[tmdb,pair["episodeId"],pair["targetSeason"],pair["targetEpisode"]]
                for statement in pair["statementIds"]:
                    key=(statement,pair["sourceEpisode"])
                    if key in visible:
                        evidence[key].add((proposal["token"],pair["episodeId"]))
                        links[key].extend({"id":"media:"+t["id"],"updatedAt":t["updated_at"],
                                           "proposalToken":proposal["token"]} for t in bound)
    return {key:matches[0] for key,matches in links.items() if len(matches)==1 and len(evidence[key])==1}


def resource_resolution_page(conn: sqlite3.Connection,resource_id: str, *, cursor: str | None=None,limit: int=20,
                             origin_id: str | None=None,statement_id: str | None=None,declared_episode: int | None=None,
                             preview: NumberingChoice | None=None) -> EpisodeResolutionPage:
    if not conn.in_transaction:
        raise RuntimeError('source_page_requires_read_snapshot')
    if type(limit) is not int or not 1<=limit<=50:
        raise EpisodeIdentityError('source_page_limit_invalid')
    if not conn.execute('SELECT 1 FROM resource_item WHERE id=?',(resource_id,)).fetchone():
        raise KeyError(resource_id)
    heads=conn.execute('''SELECT h.statement_id,h.revision FROM episode_source_statement_head h
        JOIN resource_origin o ON o.id=h.origin_id WHERE o.resource_id=? AND h.active=1
          AND (? IS NULL OR h.origin_id=?) AND (? IS NULL OR h.statement_id=?)
        ORDER BY h.statement_id LIMIT 20001''',(resource_id,origin_id,origin_id,statement_id,statement_id)).fetchall()
    if len(heads)>20000:
        raise EpisodeIdentityError('source_page_scope_limit')
    scope=digest([resource_id,origin_id,statement_id,declared_episode,[(h['statement_id'],h['revision']) for h in heads]])
    after,after_episode=_cursor(cursor,scope)
    rows=conn.execute('''SELECT s.id,s.origin_id,s.series_id,s.title,s.claim_season,h.revision,
        CAST(ep.value AS INTEGER) number,w.primary_tmdb_id,w.active_snapshot_id
        FROM episode_source_statement_head h JOIN episode_source_statement s ON s.id=h.statement_id
        JOIN resource_origin o ON o.id=s.origin_id JOIN episode_series w ON w.id=s.series_id
        JOIN json_each(s.episodes_json) ep WHERE h.active=1 AND o.resource_id=?
          AND (? IS NULL OR o.id=?) AND (? IS NULL OR s.id=?) AND (? IS NULL OR CAST(ep.value AS INTEGER)=?)
          AND (s.id>? OR s.id=? AND CAST(ep.value AS INTEGER)>?)
        ORDER BY s.id,CAST(ep.value AS INTEGER) LIMIT ?''',
        (resource_id,origin_id,origin_id,statement_id,statement_id,declared_episode,declared_episode,after,after,after_episode,limit+1)).fetchall()
    has_more=len(rows)>limit;rows=rows[:limit]
    selected: dict[str,list[int]]=defaultdict(list)
    for row in rows:selected[row['id']].append(row['number'])
    resolutions: dict[tuple[str,int],Resolution]={};failures={}
    sources=EpisodeSourceStore(conn)
    for identifier,numbers in selected.items():
        try:
            claims=sources.claims(identifier,episodes=tuple(numbers))
            for claim in claims:
                if preview is not None:
                    claim=replace(claim,mode=preview.mode,variant_id=preview.variantId,source_tmdb_id=preview.sourceTmdbId)
                resolved=EpisodeResolver(conn).resolve(claim)
                for number in claim.episodes:resolutions[identifier,number]=resolution_leaf(resolved,number)
        except EpisodeIdentityError:
            failures[identifier]='source_changed'
    targets={target for value in resolutions.values() for match in value.matches for target in match.episode_ids}
    projected_targets=project_targets(conn,targets)
    items=[];options={}
    links=pending_numbering_links(conn,rows) if preview is None else {}
    for row in rows:
        value=resolutions.get((row['id'],row['number']))
        projected=[]
        if value:
            for target in sorted({target for match in value.matches for target in match.episode_ids}):
                projected.append(projected_targets[target])
        items.append(EpisodeSourceResolution(statementId=row['id'],originId=row['origin_id'],seriesId=row['series_id'],
            workTitle=row['title'],primaryTmdbId=row['primary_tmdb_id'],declaredSeason=row['claim_season'] if row['claim_season']>=0 else None,
            declaredEpisode=row['number'],revision=row['revision'],status=value.status if value else ResolutionStatus.CONFLICT,
            reason=value.reason if value else failures.get(row['id'],'source_changed'),
            **({"pendingDecision":links[row["id"],row["number"]]} if (row["id"],row["number"]) in links else {}),
            selected=NumberingChoice(mode=value.claim.mode,variantId=value.claim.variant_id,sourceTmdbId=value.claim.source_tmdb_id) if value else NumberingChoice(),targets=projected))
        if row['series_id'] not in options:options[row['series_id']]=_options(conn,row['series_id'],row['active_snapshot_id'])
    pending=bool(conn.execute('''SELECT 1 FROM resource_media_binding b JOIN catalog_media m ON m.id=b.media_id
        LEFT JOIN episode_external_series e ON e.tmdb_id=m.tmdb_id LEFT JOIN episode_series s ON s.id=e.series_id
        LEFT JOIN episode_source_projection p ON p.series_id=s.id WHERE b.resource_id=? AND m.media_kind='tv'
        AND b.match_state IN('auto','confirmed') AND (e.series_id IS NULL OR p.series_id IS NULL
          OR p.index_revision!=s.revision OR p.completed_at IS NULL) LIMIT 1''',(resource_id,)).fetchone())
    next_cursor=base64.urlsafe_b64encode(canonical_json([scope,rows[-1]['id'],rows[-1]['number']]).encode()).decode().rstrip('=') if has_more else None
    return EpisodeResolutionPage(items=items,seriesOptions=list(options.values()),nextCursor=next_cursor,pending=pending,preview=preview is not None)
