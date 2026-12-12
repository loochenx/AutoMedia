from typing import Any

from fastapi import APIRouter

from app.routes import dashboard, discovery, episode_gaps, library, message, operations, subscriptions, system, tasks, temp_import


def create_router(services: Any) -> APIRouter:
    router = APIRouter(prefix="/api/v1")
    for module in (dashboard, discovery, library, episode_gaps, subscriptions, message, tasks, system, operations, temp_import):
        router.include_router(module.create_router(services))

    return router
