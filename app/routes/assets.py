"""Authenticated asset catalog. Mutations only update schedules or enqueue jobs."""

from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Path as PathParameter, Query, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.file_work import read_snapshot
from app.contracts.api_console import AsyncJobAccepted, VideoSizeMaintenanceSummary
from app.api_utils import redacted_http_error, to_camel
from app.contracts.api_responses import (
    InventoryAssetPage, InventoryOverview, InventoryRoot, InventoryScan, InventoryVersion,
)
from app.pipeline_store import iso
from app.services.filesystem_catalog.query import CatalogQuery
from app.services.filesystem_catalog.library import AssetLibraryQuery
from app.services.filesystem_catalog.store import CatalogStateError, CatalogStore
from app.services.library_inventory import FilesystemLibrary


class RegisterRequest(BaseModel):
    configuredPath: str
    mountConfirmed: bool


class ScanScheduleRequest(BaseModel):
    enabled: bool


class VideoSizeScheduleRequest(BaseModel):
    enabled: bool
    autoPublish: bool


class VideoSizeMaintenanceRequest(BaseModel):
    renewAll: bool = False


class VideoSizeCollectionRequest(BaseModel):
    selectedRefs: list[str] | None = None


def create_router(services: Any) -> APIRouter:
    router = APIRouter(prefix="/api/v1/assets")

    def read(method: str, *args, **kwargs):
        query = CatalogQuery(services.db_conn.connection())
        try:
            with query.snapshot():
                return to_camel(getattr(query, method)(*args, **kwargs))
        except CatalogStateError as exc:
            raise redacted_http_error(404, exc) from None

    def read_library(method: str, root_id: str, *args, **kwargs):
        query = AssetLibraryQuery(services.db_conn.connection())
        try:
            return to_camel(getattr(query, method)(root_id, *args, **kwargs))
        except CatalogStateError as exc:
            raise redacted_http_error(404, exc) from None

    @router.get("/overview", response_model=InventoryOverview, response_model_exclude_unset=True)
    async def overview():
        configured = str(Path(services.config.localMediaRoot).absolute())
        conn = services.db_conn.connection()
        query = CatalogQuery(conn)
        with query.snapshot():
            roots = query.roots()
            jobs = [dict(row) for row in conn.execute(
                """SELECT id, kind, state, target_id FROM job_run
                    WHERE kind IN ('asset_root_register', 'asset_inventory_scan')
                    AND state IN ('queued', 'running', 'waiting_retry') ORDER BY created_at""",
            )]
            recent = [dict(row) for row in conn.execute(
                """SELECT id, kind, state, target_id, failure_code FROM job_run
                    WHERE kind IN ('asset_root_register', 'asset_inventory_scan')
                    ORDER BY created_at DESC LIMIT 20""",
            )]
        payload = to_camel({"configured_path": configured, "roots": roots,
                         "active_jobs": jobs, "recent_jobs": recent,
                         "mode": "filesystem", "automation_enabled": bool(getattr(services.config, "assetDelivery", {}).get("enabled")),
                         "inventory_source": getattr(services.config, "inventory", {}).get("source", "filesystem"),
                         "video_size_maintenance_available": True})
        # Validate and encode once with the same wire model used by OpenAPI.
        return Response(InventoryOverview.model_validate(payload).model_dump_json(
            by_alias=True, exclude_unset=True,
        ), media_type="application/json")

    @router.post("/register")
    async def register(payload: RegisterRequest, response: Response):
        configured = str(Path(services.config.localMediaRoot).absolute())
        if payload.configuredPath != configured:
            raise HTTPException(409, "媒体目录已变化，请刷新后核对")
        if not payload.mountConfirmed:
            raise HTTPException(400, "请确认当前媒体目录")
        response.status_code = 202
        return services.api_jobs.asset_catalog.enqueue_register(configured)

    @router.post("/roots/{root_id}/scan")
    async def scan(root_id: str, response: Response):
        try:
            result = services.api_jobs.asset_catalog.enqueue_scan(root_id)
        except CatalogStateError as exc:
            raise redacted_http_error(404, exc) from None
        response.status_code = 202
        return result

    @router.put("/roots/{root_id}/schedule")
    async def schedule(root_id: str, payload: ScanScheduleRequest):
        try:
            CatalogStore(services.db_conn.connection()).root(root_id)
        except CatalogStateError as exc:
            raise redacted_http_error(404, exc) from None
        with services.db_conn:
            services.db_conn.execute(
                """INSERT INTO asset_scan_schedule (root_id, enabled, interval_seconds, next_scan_at, updated_at)
                    VALUES (?, ?, 900, ?, ?) ON CONFLICT(root_id) DO UPDATE SET
                    enabled = excluded.enabled, next_scan_at = excluded.next_scan_at, updated_at = excluded.updated_at""",
                (root_id, int(payload.enabled), iso() if payload.enabled else None, iso()),
            )
        return read("root", root_id)

    @router.get("/roots", response_model=list[InventoryRoot], response_model_exclude_unset=True)
    async def roots():
        return read("roots")

    @router.get("/presentation-observations/{observation_id}")
    async def presentation_observation(observation_id: str):
        from app.application.presentation_observation import PresentationObservation, PresentationObservationError
        try:
            return to_camel(PresentationObservation(services.db_conn.connection()).state(observation_id))
        except PresentationObservationError as exc:
            raise redacted_http_error(404, exc) from None

    @router.post("/presentation-observations/{observation_id}/retry", status_code=202)
    async def retry_presentation_observation(observation_id: str):
        try:
            return services.api_jobs._public(services.api_jobs.presentation.retry(observation_id))
        except (ValueError, RuntimeError) as exc:
            raise redacted_http_error(409, exc) from None

    @router.get("/roots/{root_id}", response_model=InventoryRoot, response_model_exclude_unset=True)
    async def root(root_id: str):
        return read("root", root_id)

    @router.post("/roots/{root_id}/video-sizes", status_code=202)
    async def scan_video_sizes(root_id: str, payload: VideoSizeCollectionRequest | None = None):
        try:
            if payload is not None and payload.selectedRefs is not None:
                return services.api_jobs.video_sizes.enqueue(root_id, selected_refs=payload.selectedRefs)
            return services.api_jobs.video_sizes.enqueue(root_id)
        except (CatalogStateError, ValueError) as exc:
            raise redacted_http_error(409, exc) from None

    @router.get("/roots/{root_id}/video-sizes/{job_id}")
    def video_size_report(root_id: str, job_id: str):
        try:
            with services.db_conn.request_scope():
                return JSONResponse(services.api_jobs.video_sizes.view(root_id, job_id))
        except (KeyError, ValueError):
            raise HTTPException(404, "未找到视频大小证据") from None

    @router.get("/roots/{root_id}/video-size-maintenance", response_model=VideoSizeMaintenanceSummary, response_model_exclude_unset=True)
    async def video_size_maintenance(root_id: str):
        from app.application.video_size_maintenance_view import video_size_maintenance_summary
        try:
            return to_camel(await read_snapshot(services.db_conn.connection(), lambda own: video_size_maintenance_summary(own, root_id)))
        except CatalogStateError as exc:
            raise redacted_http_error(404, exc) from None

    @router.put("/roots/{root_id}/video-size-maintenance", response_model=VideoSizeMaintenanceSummary, response_model_exclude_unset=True)
    async def video_size_maintenance_schedule(root_id: str, payload: VideoSizeScheduleRequest):
        try:
            services.api_jobs.video_size_maintenance.configure(root_id, payload.enabled, payload.autoPublish)
        except (CatalogStateError, ValueError) as exc:
            raise redacted_http_error(409, exc) from None
        return await video_size_maintenance(root_id)

    @router.post("/roots/{root_id}/video-size-maintenance/run", status_code=202, response_model=AsyncJobAccepted, response_model_exclude_unset=True)
    async def maintain_video_sizes(root_id: str, payload: VideoSizeMaintenanceRequest):
        try:
            return services.api_jobs.video_size_maintenance.enqueue(root_id, renew_all=payload.renewAll)
        except (CatalogStateError, ValueError) as exc:
            raise redacted_http_error(409, exc) from None

    @router.get("/roots/{root_id}/assets", response_model=InventoryAssetPage, response_model_exclude_unset=True)
    async def assets(root_id: str, limit: int = Query(100, ge=1, le=200),
                     offset: int = Query(0, ge=0), kind: Literal["movie", "tv"] | None = None,
                     tmdb_id: int | None = Query(None, gt=0), season: int | None = Query(None, ge=0),
                     state: Literal["present", "missing_candidate", "missing_confirmed"] | None = None,
                     quarantined: bool = False):
        return read("assets", root_id, limit=limit, offset=offset, kind=kind, tmdb_id=tmdb_id,
                    season=season, state=state, quarantined=quarantined)

    @router.get("/roots/{root_id}/scans", response_model=list[InventoryScan], response_model_exclude_unset=True)
    async def scans(root_id: str, limit: int = Query(100, ge=1, le=200), offset: int = Query(0, ge=0)):
        return read("scans", root_id, limit=limit, offset=offset)

    @router.get("/roots/{root_id}/library")
    async def local_library(root_id: str, kind: Literal["movie", "tv"] | None = None,
                            tmdb_id: int | None = Query(None, gt=0), category: str | None = None,
                            limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)):
        return read_library("media_page", root_id, kind=kind, tmdb_id=tmdb_id,
                            category=category, limit=limit, offset=offset)

    @router.get("/roots/{root_id}/library/stats")
    async def local_library_stats(root_id: str):
        return read_library("stats", root_id)

    def local_reader(root_id: str) -> FilesystemLibrary:
        try:
            root = CatalogStore(services.db_conn.connection()).root(root_id)
        except CatalogStateError as exc:
            raise redacted_http_error(404, exc) from None
        return FilesystemLibrary(services.db_conn.connection(), root_id, root["binding_version"],
                                 str(Path(services.config.localMediaRoot).absolute()))

    @router.get("/roots/{root_id}/library/preview")
    async def library_preview(root_id: str, query: str | None = None,
                              kind: Literal["movie", "tv"] | None = None, cursor: str | None = None,
                              limit: int = Query(50, ge=1, le=100)):
        return to_camel(local_reader(root_id).media_page(query=query, kind=kind, cursor=cursor, limit=limit))


    @router.get("/roots/{root_id}/reconciliation-preview")
    async def reconciliation_preview(root_id: str, subscriptionId: str):
        from app.application.inventory_reconciliation import missing_plan
        subscription = next((item for item in services.db_subscription_repo.fetch_all()
                             if item["id"] == subscriptionId), None)
        if subscription is None:
            raise HTTPException(404, "订阅不存在")
        return to_camel(missing_plan(services.db_conn.connection(), local_reader(root_id), subscription))

    @router.get("/roots/{root_id}/library/tv/{tmdb_id}/episodes")
    async def local_episodes(root_id: str, tmdb_id: int = PathParameter(..., gt=0),
                             season: int | None = Query(None, ge=0),
                             limit: int = Query(100, ge=1, le=200), offset: int = Query(0, ge=0)):
        return read_library("episodes", root_id, tmdb_id, season=season, limit=limit, offset=offset)

    @router.get("/roots/{root_id}/library/{kind}/{tmdb_id}/files")
    async def local_files(root_id: str, kind: Literal["movie", "tv"], tmdb_id: int = PathParameter(..., gt=0),
                          limit: int = Query(100, ge=1, le=200), offset: int = Query(0, ge=0)):
        return read_library("files", root_id, kind, tmdb_id, limit=limit, offset=offset)

    @router.get("/scans/{scan_id}/issues")
    async def issues(scan_id: str, limit: int = Query(100, ge=1, le=200), offset: int = Query(0, ge=0)):
        return read("issues", scan_id, limit=limit, offset=offset)

    @router.get("/{asset_id}/versions", response_model=list[InventoryVersion], response_model_exclude_unset=True)
    async def versions(asset_id: str, limit: int = Query(100, ge=1, le=200), offset: int = Query(0, ge=0)):
        return read("versions", asset_id, limit=limit, offset=offset)

    @router.get("/{asset_id}/poster")
    async def asset_poster(asset_id: str):
        from app.services.filesystem_catalog.artwork import local_artwork
        from app.services.filesystem_catalog.reader import CatalogReadError
        try:
            content, media_type = local_artwork(services.db_conn.connection(), asset_id, services.config.localMediaRoot)
        except CatalogReadError:
            raise HTTPException(404, "暂无海报") from None
        return Response(content, media_type=media_type, headers={"Cache-Control": "private, max-age=300"})

    return router
