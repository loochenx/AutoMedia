"""Management-only identity commands; one file-thread connection per request."""
from collections.abc import Callable
import sqlite3
from typing import TypeVar
from uuid import UUID

from fastapi import APIRouter,HTTPException,Path,Query

from app.config import env_setting
from app.contracts.episode_associations import AssociationAccepted,AssociationCommand,AssociationWithdrawal,EpisodeWorkView,NativeEpisodePage,MAX_SQLITE_INT,IdentityMetadataAccepted
from app.contracts.episode_identity import EpisodeIdentityError,NativeCoordinate
from app.contracts.episode_api import SourceNumberingPreview, SourceNumberingRevoked
from app.services.episode_identity.numbering_review import revoke, work_preview
from app.services.episode_identity.associations import EpisodePair,associate_series,withdraw_association
from app.services.episode_identity.work_view import work_view
from app.services.episode_identity.native_view import native_page
from app.routes.identity_work import IdentityRequestServices,run_identity_work


T=TypeVar('T')


def create_router(services: IdentityRequestServices) -> APIRouter:
    router=APIRouter(prefix='/episode-identities')

    def commands_enabled() -> bool:
        return env_setting('ASSET_DELIVERY_HOLD').lower() not in {'true','1'}

    async def work(operation: Callable[[sqlite3.Connection],T], *, write: bool=False) -> T:
        if write and not commands_enabled():raise HTTPException(409,'统一剧集执行尚未启用，当前仅可查看编号资料')
        try:
            return await run_identity_work(services,operation,write=write)
        except KeyError:raise HTTPException(404,'编号资料尚未同步，请先同步 TMDB 资料') from None
        except EpisodeIdentityError as exc:
            reasons={'identity_association_has_dependents':'这项关联仍被其他关系依赖，请先核对依赖关系',
                'identity_non_one_to_one_pair':'合集、重剪或一对多关系不能作为同一集关联',
                'identity_association_group_requires_review':'该条目已有其他关联，请先逐项核对现有关系',
                'identity_episode_pair_invalid':'逐集对应需要有效的原生 TMDB 坐标，特别篇必须独立对应',
                'identity_association_limit':'本次关联达到处理上限，请缩小范围后核对'}
            raise HTTPException(409,reasons.get(str(exc),'剧集资料或关联已变化，请刷新后重新核对')) from None

    @router.get('/{tmdb_id}',response_model=EpisodeWorkView,response_model_exclude_unset=True)
    async def read(tmdb_id: int=Path(gt=0,le=MAX_SQLITE_INT)):
        return await work(lambda own:work_view(own,tmdb_id,commands_enabled=commands_enabled()))

    @router.get('/{tmdb_id}/source-numbering-review',response_model=SourceNumberingPreview)
    async def number_review(tmdb_id: int=Path(gt=0,le=MAX_SQLITE_INT)):
        return await work(lambda own:work_preview(own,tmdb_id))

    @router.delete('/{tmdb_id}/source-numbering-review/{review_id}',response_model=SourceNumberingRevoked)
    async def revoke_number_review(tmdb_id: int=Path(gt=0,le=MAX_SQLITE_INT),
                                   review_id: str=Path(pattern=r"^[0-9a-f]{64}$")):
        return await work(lambda own:revoke(own,tmdb_id,review_id),write=True)

    @router.get('/{tmdb_id}/episodes',response_model=NativeEpisodePage,response_model_exclude_unset=True)
    async def episodes(tmdb_id: int=Path(gt=0,le=MAX_SQLITE_INT),cursor: str | None=Query(default=None,max_length=512),
                       limit: int=Query(default=20,ge=1,le=50),season: int | None=Query(default=None,ge=0,le=MAX_SQLITE_INT),
                       episode: int | None=Query(default=None,gt=0,le=MAX_SQLITE_INT)):
        return await work(lambda own:native_page(own,tmdb_id,cursor=cursor,limit=limit,season=season,episode=episode))

    @router.post('/{tmdb_id}/sync',response_model=IdentityMetadataAccepted,status_code=202)
    async def synchronize(tmdb_id: int=Path(gt=0,le=MAX_SQLITE_INT)):
        if env_setting('ASSET_DELIVERY_HOLD').lower() in {'true','1'}:raise HTTPException(409,'兼容暂停环境不能启动资料同步')
        from app.job_center.episode_identity_jobs import enqueue_metadata_job
        from app.job_center.store import JobStore
        def enqueue(own: sqlite3.Connection) -> IdentityMetadataAccepted:
            result=enqueue_metadata_job(JobStore(own),tmdb_id,'manual')
            return IdentityMetadataAccepted(jobId=result['job']['id'],state=result['job']['state'],deduplicated=result['deduplicated'])
        return await run_identity_work(services,enqueue,write=True)

    @router.put('/associations/{association_id}',response_model=AssociationAccepted,response_model_exclude_unset=True)
    async def associate(association_id: UUID,payload: AssociationCommand):
        return await work(lambda own:AssociationAccepted.model_validate(associate_series(own,command_id=str(association_id),
            primary_tmdb_id=payload.primaryTmdbId,secondary_tmdb_id=payload.secondaryTmdbId,
            expected_primary_revision=payload.expectedPrimaryRevision,expected_secondary_revision=payload.expectedSecondaryRevision,
            pairs=[EpisodePair(NativeCoordinate(pair.source.tmdbId,pair.source.season,pair.source.episode),
                               NativeCoordinate(pair.target.tmdbId,pair.target.season,pair.target.episode)) for pair in payload.pairs])),write=True)

    @router.put('/associations/{association_id}/withdraw',response_model=AssociationAccepted,response_model_exclude_unset=True)
    async def withdraw(association_id: UUID,payload: AssociationWithdrawal):
        return await work(lambda own:AssociationAccepted.model_validate(withdraw_association(own,str(association_id),expected_revision=payload.expectedRevision)),write=True)
    return router
