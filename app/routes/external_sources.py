"""Console endpoints for external search and feed sources."""

from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute

from app.api_utils import redacted_http_error
from app.contracts.api_console import ServiceTestResult
from app.contracts.external_sources import (
    ExternalSourceCreate,
    ExternalSourceItem,
    ExternalSourceTest,
    ExternalSourceUpdate,
)
from app.services import external_sources as sources


class _SourceRoute(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()

        async def safe_handle(request: Request) -> Response:
            try:
                return await handle(request)
            except RequestValidationError:
                # FastAPI otherwise includes the secret-bearing input in 422 details.
                raise HTTPException(422, "请检查来源名称、地址和密钥") from None
            except sources.ExternalSourceError as exc:
                raise redacted_http_error(exc.status, exc) from None

        return safe_handle


def create_router(services: Any) -> APIRouter:
    router = APIRouter(prefix="/api/v1/external-sources", route_class=_SourceRoute)

    @router.get("", response_model=list[ExternalSourceItem])
    async def list_external_sources():
        return sources.list_sources(services.db_conn.connection())

    @router.post("", response_model=ExternalSourceItem)
    async def add_external_source(payload: ExternalSourceCreate):
        return sources.save_source(services.db_conn.connection(), payload)

    @router.patch("/{source_id}", response_model=ExternalSourceItem)
    async def edit_external_source(source_id: str, payload: ExternalSourceUpdate):
        return sources.save_source(services.db_conn.connection(), payload, source_id)

    @router.delete("/{source_id}", status_code=204)
    async def delete_external_source(source_id: str):
        sources.delete_source(services.db_conn.connection(), source_id)

    @router.post("/test", response_model=ServiceTestResult)
    async def test_external_source(payload: ExternalSourceTest):
        await sources.probe_source(payload, proxy=services.config.httpProxy)
        return ServiceTestResult(status="ok", message="连接成功")

    @router.post("/{source_id}/test", response_model=ServiceTestResult)
    async def test_saved_external_source(source_id: str):
        await sources.probe_saved(services.db_conn.connection(), source_id, proxy=services.config.httpProxy)
        return ServiceTestResult(status="ok", message="连接成功")

    return router
