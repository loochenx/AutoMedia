"""Read-only preview and CAS source confirmation under the management boundary."""
from collections.abc import Callable
import sqlite3
from typing import TypeVar

from fastapi import APIRouter,HTTPException,Query
from pydantic import ValidationError

from app.config import env_setting
from app.contracts.episode_api import (
    EpisodeResolutionAccepted,EpisodeResolutionCommand,EpisodeResolutionPage,NumberingChoice,
    SourceNumberingAccepted,SourceNumberingConfirmation,SourceNumberingPreview,
)
from app.contracts.episode_identity import EpisodeIdentityError,ExpectedEpisodeTarget,NativeCoordinate,NumberingMode
from app.routes.identity_work import IdentityRequestServices,run_identity_work
from app.services.episode_identity.resource_view import resource_resolution_page
from app.services.episode_identity.source_store import EpisodeSourceStore
from app.services.episode_identity import numbering_review


T=TypeVar('T')


def create_router(services: IdentityRequestServices) -> APIRouter:
    router=APIRouter()

    async def work(operation: Callable[[sqlite3.Connection],T], *, write: bool=False) -> T:
        try:
            return await run_identity_work(services,operation,write=write)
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
        if (payload.variantId or "").startswith(numbering_review.PREFIX):
            raise HTTPException(400,"请在来源编号核对中确认区间")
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
    @router.get('/{resource_id}/source-numbering-review',response_model=SourceNumberingPreview)
    async def preview_review(resource_id: str, statementId: str=Query(min_length=36,max_length=36)):
        return await work(lambda own:numbering_review.preview(own,resource_id,statementId))

    @router.put('/{resource_id}/source-numbering-review',response_model=SourceNumberingAccepted)
    async def confirm_review(resource_id: str,payload: SourceNumberingConfirmation):
        if env_setting("ASSET_DELIVERY_HOLD").lower() in {"true","1"}:
            raise HTTPException(409,"兼容暂停环境仅可查看编号")
        return await work(lambda own:numbering_review.approve(own,resource_id,payload.statementId,payload.token,
                          decision=(payload.decision.taskId,payload.decision.updatedAt) if payload.decision else None),write=True)

    return router
