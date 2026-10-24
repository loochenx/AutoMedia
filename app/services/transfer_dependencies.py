"""Capabilities needed by one transfer stage, without a parent engine."""

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
import sqlite3
from typing import Any, Protocol

from app.domain import TaskState
from app.pipeline_store import PipelineStore
from app.resource_catalog import ResourceCatalog
from app.services.pan115 import Pan115Client


Task = dict[str, Any]
File = dict[str, Any]
Drive = tuple[dict[str, Any], Pan115Client]


class CheckLinks(Protocol):
    async def __call__(
        self, candidates: Sequence[dict[str, Any]], *, force: bool = False,
    ) -> dict[str, dict[str, Any]]: ...


@dataclass(frozen=True, slots=True)
class TransferDependencies:
    conn: sqlite3.Connection
    store: PipelineStore
    resources: ResourceCatalog
    get_config: Callable[[], Any]
    delivery_context: Callable[[Task], Any | None] | None
    require_cloud_path: Callable[[Task, str, str, TaskState], bool]
    check_links: CheckLinks
    drive: Callable[[str], Drive]
    target_directory: Callable[[Task], str]
    season_is_guessed: Callable[[Task, dict[str, Any]], bool]
    check_season: Callable[[Task, dict[str, Any], Pan115Client], Awaitable[bool]]
    file_sizes: Callable[[Sequence[File]], list[tuple[str, int]]]
    select_file: Callable[[Task, Sequence[File], dict[str, Any] | None], File | None]
    observed_wrong_season: Callable[[Task, Sequence[File]], tuple[int, list[int]] | None]
