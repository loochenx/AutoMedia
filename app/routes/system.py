from pathlib import Path
from typing import Any, List, Optional

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel

from app.api_utils import to_camel


class MetadataRebuild(BaseModel):
    force: bool = False


class StrmOrphanCleanup(BaseModel):
    paths: List[str]


class StrmGenerate(BaseModel):
    mode: str = "preview"
    subpath: Optional[str] = None


def create_router(services: Any) -> APIRouter:
    router = APIRouter()

    @router.post("/system/strm/rebuild")
    async def rebuild_strm(response: Response):
        response.status_code = 202
        return services.jobs.enqueue_strm_rebuild("manual")

    @router.post("/system/strm/generate")
    async def generate_strm(response: Response, payload: Optional[StrmGenerate] = None):
        """Walk the 115 media folder and, in a write mode, act on the diff.

        ``takeover`` claims .strm files another tool wrote, so it stays a
        deliberate request rather than a default: nothing in the UI sends it.
        """
        mode = (payload.mode if payload else "preview") or "preview"
        if mode not in services.jobs.GENERATE_MODES:
            raise HTTPException(status_code=400, detail="不支持的生成模式")
        response.status_code = 202
        return services.jobs.enqueue_strm_generate(
            "manual", mode=mode, subpath=payload.subpath if payload else None,
        )

    @router.get("/system/strm/orphans")
    async def list_strm_orphans():
        return {"items": to_camel(services.db_strm_orphan_repo.fetch_all())}

    @router.post("/system/strm/orphans/delete")
    async def delete_strm_orphans(payload: StrmOrphanCleanup):
        """Delete local .strm files the last full generate reported as orphans.

        Three checks stand between a request and an unlink, and a path has to
        pass all of them: it must be one the most recent scan actually listed,
        it must live under the configured media root, and it must be a .strm.
        Nothing else in the media tree is reachable from here.
        """
        repo = services.db_strm_orphan_repo
        root = Path(str(services.config.localMediaRoot or "").strip()).resolve()
        deleted: List[str] = []
        rejected: List[str] = []
        for raw in payload.paths[:5000]:
            path = Path(str(raw))
            if not repo.contains(str(path)) or path.suffix.lower() != ".strm":
                rejected.append(str(path))
                continue
            try:
                resolved = path.resolve()
                if root not in resolved.parents:
                    rejected.append(str(path))
                    continue
                resolved.unlink(missing_ok=True)
            except OSError:
                rejected.append(str(path))
                continue
            deleted.append(str(path))
        repo.forget(deleted)
        return {"deleted": len(deleted), "rejected": rejected}

    @router.post("/system/metadata/rebuild")
    async def rebuild_metadata(response: Response, payload: Optional[MetadataRebuild] = None):
        response.status_code = 202
        return services.jobs.enqueue_metadata_scrape(
            force=bool(payload and payload.force), source="manual",
        )

    return router
