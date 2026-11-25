from typing import Any

from fastapi import APIRouter

from app.routes import dashboard, discovery, library, message, operations, subscriptions, system, tasks, temp_import


def create_router(services: Any) -> APIRouter:
    router = APIRouter(prefix="/api/v1")
    for module in (dashboard, discovery, library, subscriptions, message, tasks, system, operations, temp_import):
        router.include_router(module.create_router(services))

    # This earlier route must use the same independent read owner as resources.py.
    @router.get("/resources/stats")
    async def resource_stats():
        return await services.api_pipeline.resources.stats_async()

    return router
