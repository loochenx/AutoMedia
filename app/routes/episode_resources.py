"""Read-only preview and CAS source confirmation under the management boundary."""
from collections.abc import Callable
import sqlite3
import threading
from typing import Protocol,TypeVar

from fastapi import APIRouter,HTTPException,Query
from pydantic import ValidationError

from app.contracts.episode_api import EpisodeResolutionAccepted,EpisodeResolutionCommand,EpisodeResolutionPage,NumberingChoice
from app.contracts.episode_identity import EpisodeIdentityError,ExpectedEpisodeTarget,NativeCoordinate,NumberingMode
from app.file_work import filesystem_work,READ_QUERY_PROGRESS_OPCODES
from app.services.episode_identity.resource_view import resource_resolution_page
from app.services.episode_identity.source_store import EpisodeSourceStore


class RequestDatabase(Protocol):
    def connection(self) -> sqlite3.Connection: ...


class EpisodeResourceServices(Protocol):
    db_conn: RequestDatabase


T=TypeVar('T')


def create_router(services: EpisodeResourceServices) -> APIRouter:
    router=APIRouter()

    async def work(operation: Callable[[sqlite3.Connection],T], *, write: bool=False) -> T:
        def execute(own: sqlite3.Connection,stop: threading.Event) -> T:
            own.set_progress_handler(lambda:int(stop.is_set()),READ_QUERY_PROGRESS_OPCODES)
            if not write:own.execute('PRAGMA query_only=ON')
            own.execute('BEGIN IMMEDIATE' if write else 'BEGIN')
            try:
                result=operation(own)
                if stop.is_set():raise InterruptedError('resource_resolution_cancelled')
                if write:own.commit()
                return result
            finally:
                own.rollback();own.set_progress_handler(None,0)
        try:
            return await filesystem_work(services.db_conn.connection(),lambda:None,execute)
        except KeyError:
            raise HTTPException(404,'资源不存在') from None
        except EpisodeIdentityError as exc:
            code=str(exc)
            detail='该编号方案尚未唯一对应，请先补齐或核对资料' if code=='source_interpretation_not_resolved' else '资源编号证据已变化，请刷新后核对'
            raise HTTPException(409,detail) from None

    @router.get('/{resource_id}/episode-resolution',response_model=EpisodeResolutionPage,response_model_exclude_unset=True)
    async def read(resource_id: str,cursor: str | None=Query(default=None,max_length=512),limit: int=Query(default=20,ge=1,le=50),
                   originId: str | None=None,statementId: str | None=None,declaredEpisode: int | None=Query(default=None,ge=1),
                   previewMode: NumberingMode | None=None,previewVariantId: str | None=Query(default=None,max_length=300),
                   previewSourceTmdbId: int | None=Query(default=None,ge=1)):
        if previewMode is None and (previewVariantId is not None or previewSourceTmdbId is not None):
            raise HTTPException(400,'请先选择编号模式')
        try:
            preview=NumberingChoice(mode=previewMode,variantId=previewVariantId,sourceTmdbId=previewSourceTmdbId) if previewMode else None
        except ValidationError:
            raise HTTPException(400,'编号方案参数不一致') from None
        return await work(lambda own:resource_resolution_page(own,resource_id,cursor=cursor,limit=limit,origin_id=originId,
            statement_id=statementId,declared_episode=declaredEpisode,preview=preview))

    @router.put('/{resource_id}/episode-resolution',response_model=EpisodeResolutionAccepted,response_model_exclude_unset=True)
    async def confirm(resource_id: str,payload: EpisodeResolutionCommand):
        def execute(own: sqlite3.Connection) -> EpisodeResolutionAccepted:
            if not own.execute('SELECT 1 FROM resource_item WHERE id=?',(resource_id,)).fetchone():
                raise KeyError(resource_id)
            if not own.execute('''SELECT 1 FROM episode_source_statement s JOIN resource_origin o ON o.id=s.origin_id
                WHERE s.id=? AND s.origin_id=? AND o.resource_id=?''',(payload.statementId,payload.originId,resource_id)).fetchone():
                raise EpisodeIdentityError('source_statement_resource_conflict')
            result=EpisodeSourceStore(own).confirm(payload.statementId,expected_revision=payload.expectedRevision,mode=payload.mode,
                variant_id=payload.variantId,source_tmdb_id=payload.sourceTmdbId,episodes=tuple(payload.episodes),
                expected_targets=tuple(ExpectedEpisodeTarget(t.declaredEpisode,t.episodeId,
                    NativeCoordinate(t.output.tmdbId,t.output.season,t.output.episode)) for t in payload.expectedTargets))
            return EpisodeResolutionAccepted.model_validate(result)
        return await work(execute,write=True)
    return router
