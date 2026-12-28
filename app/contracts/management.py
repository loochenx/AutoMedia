"""HTTP contracts for console sessions, process status and the in-memory log."""
from typing import Literal

from pydantic import BaseModel, SecretStr, StrictBool

from app.contracts.api_responses import TransportModel


class LoginPayload(BaseModel):
    username: str
    password: SecretStr
    remember: StrictBool = False


class AccountStatus(BaseModel):
    username: str


class AccountChange(BaseModel):
    username: str
    currentPassword: SecretStr
    newPassword: SecretStr | None = None


class LoginResult(BaseModel):
    authenticated: Literal[True]
    csrfToken: str
    fileReviewScope: str | None = None


class SessionStatus(BaseModel):
    authenticated: bool
    csrfToken: str | None
    fileReviewScope: str | None = None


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
