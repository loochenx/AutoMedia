"""A cancellable page snapshot, validated and encoded by its own read owner."""

from dataclasses import dataclass
import sqlite3
import threading
from typing import Literal

from app.contracts.api_responses import JobPage
from app.file_work import READ_QUERY_PROGRESS_OPCODES, filesystem_work

JobDisposition = Literal["human", "history", "watch"]
JobAttention = Literal["episode_mapping", "original_transfer", "original_file"]


@dataclass(frozen=True)
class JobPageFilters:
    module: str | None = None
    function: str | None = None
    source: str | None = None
    cursor: str | None = None
    limit: int = 100
    states: tuple[str, ...] = ()
    attention: JobAttention | None = None
    disposition: JobDisposition | None = None
    automatic_search: bool = True


async def job_page_json(conn: sqlite3.Connection, filters: JobPageFilters) -> bytes:
    def read(own: sqlite3.Connection, stop: threading.Event) -> bytes:
        from app.job_center.read_model import JobReadModel
        from app.job_center.store import JobStore

        own.execute("PRAGMA query_only=ON")
        own.set_progress_handler(lambda: int(stop.is_set()), READ_QUERY_PROGRESS_OPCODES)
        own.execute("BEGIN")
        try:
            page = JobReadModel(own, JobStore(own), automatic_search=lambda: filters.automatic_search).list(
                module=filters.module, function=filters.function, source=filters.source,
                cursor=filters.cursor, limit=filters.limit, states=filters.states, attention=filters.attention,
                disposition=filters.disposition,
            )
            return JobPage.model_validate(page).model_dump_json(
                by_alias=True, exclude_unset=True,
            ).encode()
        finally:
            own.rollback()
            own.set_progress_handler(None, 0)

    return await filesystem_work(conn, lambda: None, read)
