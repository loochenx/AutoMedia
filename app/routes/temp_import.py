from typing import Any, List, Literal, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.api_utils import redacted_http_error
from app.contracts.api_console import (
    AsyncJobAccepted,
    TempImportGroupDetail,
    TempImportGroupImportResult,
    TempImportGroupPage,
    TempImportGroupRetryResult,
    TempImportRunView,
    TempImportSourcesResponse,
)


class GroupChoice(BaseModel):
    groupId: str
    tmdbId: int = Field(gt=0)
    kind: str
    category: str
    targetSeason: Optional[int] = None
    episodeOffset: Optional[int] = None


class FileOverride(BaseModel):
    fileId: str = Field(min_length=1)
    skip: bool = False
    season: Optional[int] = Field(default=None, ge=0, le=99)
    episode: Optional[int] = Field(default=None, ge=1, le=9999)


class ImportGroup(BaseModel):
    revision: int = Field(ge=0)
    tmdbId: int = Field(gt=0, le=2**63-1)
    kind: Literal["movie", "tv"]
    category: Literal["电影", "剧集", "动漫", "综艺"]
    targetSeason: Optional[int] = Field(default=None, ge=0, le=99)
    episodeOffset: Optional[int] = Field(default=None, ge=-9999, le=9999)
    overrides: List[FileOverride] = Field(default_factory=list)
    confirmToken: Optional[str] = None


class SubmitPreview(BaseModel):
    revision: int = Field(ge=0)
    groups: List[GroupChoice]
    overrides: List[FileOverride] = []
    confirm: bool = False


class StartRun(BaseModel):
    scopeToken: str = Field(min_length=1, max_length=100)
    startFresh: bool = False


class StartPreview(BaseModel):
    sourceFolder: str = ""
    after: str = ""
    carryFrom: str = ""


def create_router(services: Any) -> APIRouter:
    router = APIRouter()

    @router.post("/temp-import/runs", status_code=202, response_model=AsyncJobAccepted, response_model_exclude_unset=True)
    async def start_run(payload: StartRun):
        try:
            return services.api_jobs.temp_import_run.start(payload.scopeToken, start_fresh=payload.startFresh)
        except (ValueError, RuntimeError) as exc:
            raise redacted_http_error(409, exc) from None

    @router.get("/temp-import/runs/latest", response_model=TempImportRunView | None, response_model_exclude_unset=True)
    async def latest_run():
        return services.api_jobs.temp_import_run.latest()

    @router.get("/temp-import/runs/{run_id}", response_model=TempImportRunView, response_model_exclude_unset=True)
    async def read_run(run_id: str):
        try:
            return services.api_jobs.temp_import_run.view(run_id)
        except KeyError:
            raise HTTPException(404, "入库作业不存在") from None

    @router.get("/temp-import/runs/{run_id}/groups", response_model=TempImportGroupPage, response_model_exclude_unset=True)
    async def run_groups(run_id: str, status: str = "attention", offset: int = 0, limit: int = 30):
        if offset < 0 or limit < 1 or limit > 100:
            raise HTTPException(400, "分页参数无效")
        try:
            return services.api_jobs.temp_import_run.groups(run_id, status, offset, limit)
        except KeyError:
            raise HTTPException(404, "入库作业不存在") from None
        except ValueError as exc:
            raise redacted_http_error(400, exc) from None

    @router.get("/temp-import/runs/{run_id}/groups/{group_id}", response_model=TempImportGroupDetail, response_model_exclude_unset=True)
    async def run_group(run_id: str, group_id: str):
        try:
            return services.api_jobs.temp_import_run.group(run_id, group_id)
        except KeyError:
            raise HTTPException(404, "分组不存在") from None

    @router.post("/temp-import/runs/{run_id}/groups/{group_id}/import", status_code=202, response_model=TempImportGroupImportResult, response_model_exclude_unset=True)
    async def import_group(run_id: str, group_id: str, payload: ImportGroup):
        try:
            return await services.api_jobs.temp_import_run.import_group(run_id, group_id, payload.model_dump())
        except KeyError:
            raise HTTPException(404, "分组不存在") from None
        except ValueError as exc:
            raise redacted_http_error(409, exc) from None

    @router.post("/temp-import/runs/{run_id}/groups/{group_id}/retry", status_code=202, response_model=TempImportGroupRetryResult | AsyncJobAccepted, response_model_exclude_unset=True)
    async def retry_group(run_id: str, group_id: str):
        try:
            return await services.api_jobs.temp_import_run.retry(run_id, group_id)
        except KeyError:
            raise HTTPException(404, "分组不存在") from None
        except ValueError as exc:
            raise redacted_http_error(409, exc) from None

    @router.get("/temp-import/sources", response_model=TempImportSourcesResponse, response_model_exclude_unset=True)
    async def preview_sources():
        try:
            return await services.api_jobs.temp_import_sources()
        except ValueError as exc:
            raise redacted_http_error(409, exc) from None

    @router.post("/temp-import/previews", status_code=202)
    async def start_preview(payload: Optional[StartPreview] = None):
        raise HTTPException(410, "旧预演仅供查看，请使用新的人工入库页面")

    @router.get("/temp-import/previews/{preview_id}")
    async def read_preview(preview_id: str, offset: int = 0, limit: int = 50):
        if offset < 0 or limit < 1 or limit > 500:
            raise HTTPException(400, "分页参数无效")
        try:
            return services.api_jobs.temp_import_view(preview_id, offset, limit)
        except KeyError:
            raise HTTPException(404, "预演不存在") from None

    @router.post("/temp-import/previews/{preview_id}/apply")
    async def apply_preview(preview_id: str, payload: SubmitPreview):
        raise HTTPException(410, "旧预演仅供查看，请使用新的人工入库页面")

    return router
