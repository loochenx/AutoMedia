from typing import Any

from fastapi import APIRouter

from app.routes import dashboard, discovery, library, message, operations, subscriptions, system, tasks, temp_import
# tests/test_api_surface.py 通过 product_routes._alias_view / _alias_groups / _task_episode_fields
# 直接调这三个函数，搬到 subscriptions.py 之后在这里显式再导出，专门给测试用。
from app.routes.subscriptions import (
    _alias_groups as _alias_groups,
    _alias_view as _alias_view,
    _task_episode_fields as _task_episode_fields,
)


def create_router(services: Any) -> APIRouter:
    router = APIRouter(prefix="/api/v1")
    for module in (dashboard, discovery, library, subscriptions, message, tasks, system, operations, temp_import):
        router.include_router(module.create_router(services))

    # resources.py 里有同路径、同实现的 GET /stats，这条先挂载所以那条轮不到；
    # 拆分只搬移，去重留给别的改动做。
    @router.get("/resources/stats")
    async def resource_stats():
        return services.api_pipeline.resources.stats()

    return router
