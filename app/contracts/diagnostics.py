"""Shareable diagnostic facts. Free-form messages and credentials stay in the UI."""

from typing import Literal

from pydantic import BaseModel


class DiagnosticEntry(BaseModel):
    source: Literal["job", "task", "transfer", "delivery", "update"]
    id: str
    at: str | None = None
    state: str | None = None
    stage: str | None = None
    code: str | None = None


class DiagnosticReport(BaseModel):
    id: str
    taskId: str | None = None
    entries: list[DiagnosticEntry]
