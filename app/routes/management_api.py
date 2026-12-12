"""Register the shared console and player routes in production dispatch order."""
from collections.abc import Callable
from typing import Any

from fastapi import FastAPI

from app.routes import (
    assets, external_sources, integrations, jobs, management, moviepilot, notifications, product, resources,
    settings, system_updates, telegram,
)
from app.security import SecurityManager


def include_management_routes(
    app: FastAPI, services: Any, security: SecurityManager, process_status: Callable[[], dict],
) -> None:
    app.include_router(management.create_router(security, process_status))
    for module in (external_sources, product, resources, jobs, notifications, integrations, settings, telegram, assets):
        app.include_router(module.create_router(services))
    app.include_router(moviepilot.create_router(services, security))
    app.include_router(system_updates.create_router(services), prefix="/api/v1")
