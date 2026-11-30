import asyncio
from contextlib import suppress
from copy import deepcopy
from uuid import uuid4
from typing import Any, List, Optional

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel

from app.api_utils import to_camel
from app.contracts.api_console import (
    AsyncJobAccepted,
    StrmOrphanDeleteResponse,
    StrmOrphanListResponse,
)
from app.services.strm_orphans import delete_orphans
from app.services.local_media import LocalMediaWrites
from app.file_work import filesystem_work


class MetadataRebuild(BaseModel):
    force: bool = False


class StrmOrphanCleanup(BaseModel):
    paths: List[str]


class StrmGenerate(BaseModel):
    mode: str = "preview"
    subpath: Optional[str] = None


def create_router(services: Any) -> APIRouter:
    router = APIRouter()

    @router.post("/system/strm/rebuild", response_model=AsyncJobAccepted, response_model_exclude_unset=True)
    async def rebuild_strm(response: Response):
        response.status_code = 202
        return services.api_jobs.enqueue_strm_rebuild("manual")

    @router.post("/system/strm/generate", response_model=AsyncJobAccepted, response_model_exclude_unset=True)
    async def generate_strm(response: Response, payload: Optional[StrmGenerate] = None):
        """Walk the 115 media folder and, in a write mode, act on the diff.

        ``takeover`` claims .strm files another tool wrote, so it stays a
        deliberate request rather than a default: nothing in the UI sends it.
        """
        mode = (payload.mode if payload else "preview") or "preview"
        if mode not in services.api_jobs.GENERATE_MODES:
            raise HTTPException(status_code=400, detail="不支持的生成模式")
        response.status_code = 202
        return services.api_jobs.enqueue_strm_generate(
            "manual", mode=mode, subpath=payload.subpath if payload else None,
        )

    @router.get("/system/strm/orphans", response_model=StrmOrphanListResponse, response_model_exclude_unset=True)
    async def list_strm_orphans():
        return {"items": to_camel(services.db_strm_orphan_repo.fetch_all())}

    @router.post("/system/strm/orphans/delete", response_model=StrmOrphanDeleteResponse, response_model_exclude_unset=True)
    async def delete_strm_orphans(payload: StrmOrphanCleanup, request: Request):
        conn = services.db_conn.connection()
        config = deepcopy(services.config)
        try:
            frozen = LocalMediaWrites(conn, config).root
        except (KeyError, ValueError):
            raise HTTPException(409, "请先核对媒体根目录绑定") from None
        paths = tuple(payload.paths)
        owner_id = "http:orphans:" + str(uuid4())

        def remove(own, stop):
            return delete_orphans(own, config, paths, root_snapshot=frozen,
                                  owner_id=owner_id, cancel_check=stop.is_set)

        work = asyncio.create_task(filesystem_work(conn, lambda: None, remove))
        try:
            while not work.done():
                await asyncio.wait({work}, timeout=0.2)
                if not work.done() and await request.is_disconnected():
                    work.cancel()
            return work.result()
        except BaseException:
            work.cancel()
            # The request must retain its file owner until cancellation drains.
            while not work.done():
                try:
                    await asyncio.shield(work)
                except asyncio.CancelledError:
                    continue
                except BaseException:
                    break
            with suppress(BaseException):
                work.result()
            raise
        finally:
            if frozen:
                dirty = conn.execute("""SELECT 1 FROM asset_root r
                    LEFT JOIN asset_scan s ON s.id=r.published_scan_id
                    WHERE r.id=? AND r.binding_version=?
                      AND r.change_seq>COALESCE(s.base_change_seq,0)""",
                    (frozen["id"], frozen["binding_version"])).fetchone()
                if dirty:
                    services.api_jobs.asset_catalog.enqueue_scan(frozen["id"], "orphan_cleanup")

    @router.post("/system/metadata/rebuild", response_model=AsyncJobAccepted, response_model_exclude_unset=True)
    async def rebuild_metadata(response: Response, payload: Optional[MetadataRebuild] = None):
        response.status_code = 202
        return services.api_jobs.enqueue_metadata_scrape(
            force=bool(payload and payload.force), source="manual",
        )

    return router
