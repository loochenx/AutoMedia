"""HTTP contracts for console sessions, process status and the in-memory log."""
from typing import Literal

from pydantic import BaseModel

from app.contracts.api_responses import TransportModel


class LoginPayload(BaseModel):
    username: str
    password: str


class LoginResult(BaseModel):
    authenticated: Literal[True]
    csrfToken: str


class SessionStatus(BaseModel):
    authenticated: bool
    csrfToken: str | None


class LogoutResult(BaseModel):
    authenticated: Literal[False]


class ComponentStatus(TransportModel):
    ready: bool
    disabled: bool | None = None
    lastError: str | None = None


class SystemStatus(BaseModel):
    status: Literal["ok", "degraded"]
    uptimeSeconds: int
    components: dict[str, ComponentStatus]


class SystemVersion(BaseModel):
    version: str
    architecture: str


class LogEntry(BaseModel):
    eventId: str | None = None
    timestamp: str
    level: str
    category: str
    message: str


class LogPage(BaseModel):
    oldestEventAt: str | None = None
    newestEventAt: str | None = None
    items: list[LogEntry]
    nextCursor: str | None
