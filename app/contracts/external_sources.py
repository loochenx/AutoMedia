"""The console never receives the URL path, query string or saved credentials."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

SourceKind = Literal["torznab", "rss"]


class ExternalSourceTest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    kind: SourceKind
    url: str = Field(min_length=1, max_length=2048)
    token: str | None = Field(default=None, min_length=1, max_length=1024)


class ExternalSourceCreate(ExternalSourceTest):
    name: str = Field(min_length=1, max_length=80)
    enabled: bool = True
    enclosurePath: str | None = Field(default=None, min_length=2, max_length=512)


class ExternalSourceUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str | None = Field(default=None, min_length=1, max_length=80)
    url: str | None = Field(default=None, min_length=1, max_length=2048)
    token: str | None = Field(default=None, min_length=1, max_length=1024)
    clearToken: bool = False
    enabled: bool | None = None
    enclosurePath: str | None = Field(default=None, min_length=2, max_length=512)


class ExternalSourceItem(BaseModel):
    id: str
    name: str
    kind: SourceKind
    enabled: bool
    address: str
    tokenConfigured: bool
    enclosureEnabled: bool = False
    lastCheckedAt: str | None
    lastSuccessAt: str | None
    nextRunAt: str | None
    errorCode: str | None
    lastResultCount: int
    unsupportedCount: int
    resourceCount: int


class RegisteredSourceCredentials(ExternalSourceTest):
    """Private credentials for a registered source, never a probe or public response."""
    enclosurePath: str | None = Field(default=None, min_length=2, max_length=512)
