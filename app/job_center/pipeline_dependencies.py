"""Structural capabilities used to assemble jobs, without importing Engine.

Handlers still receive their smaller, explicit dependency records. Properties
keep live configuration and metadata clients visible after runtime reloads.
"""

from __future__ import annotations
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence, Tuple, Protocol
from app.application.transfer_recovery import CompletedTransferRecovery
from app.config import AppConfig
from app.db import SubscriptionRepo
from app.pipeline_store import PipelineStore
from app.resource_catalog import ResourceCatalog
from app.services.library_inventory import LibraryInventory
from app.services.organizer import AutoOrganizer
from app.services.pan115 import Pan115Client
from app.services.pipeline_search import SearchStage
from app.services.season_alias import SeasonAliasStore
from app.services.tmdb import TMDBClient


class JobServices(Protocol):
    @property
    def config(self) -> AppConfig: ...

    @property
    def snapshots(self) -> LibraryInventory: ...

    @property
    def resources(self) -> ResourceCatalog: ...

    @property
    def season_aliases(self) -> SeasonAliasStore: ...

    @property
    def subscription_repo(self) -> SubscriptionRepo: ...

    @property
    def store(self) -> PipelineStore: ...

    @property
    def organizer(self) -> AutoOrganizer: ...

    @property
    def tmdb(self) -> TMDBClient | None: ...

    def category(self, subscription: dict) -> str: ...
    def titles(self, subscription: dict) -> list[str]: ...


class ResourceWork(Protocol):
    @property
    def transfer_recovery(self) -> CompletedTransferRecovery: ...

    @property
    def search(self) -> SearchStage: ...

    def classify_collected_resources(self, query: Optional[str] = None) -> Dict[str, int]: ...

    def default_drive(self) -> Tuple[Dict[str, Any], Pan115Client]: ...
    def drive(self,drive_id: str) -> Tuple[Dict[str,Any],Pan115Client]: ...

    async def check_links(
        self, candidates: Sequence[Dict[str, Any]], *, force: bool = False
    ) -> Dict[str, Dict[str, Any]]: ...

    async def process_resource_fetch(self) -> None: ...

    def manual_pack_gaps(self, subscription_id: str) -> List[Dict[str, Any]]: ...

    def resource_prewarm_queries(
        self, subscription: Dict[str, Any], *, season: Optional[int] = None, force: bool = False
    ) -> List[Dict[str, Any]]: ...

    def resource_refresh_candidates(
        self, *, ignore_timing: bool = False
    ) -> List[Dict[str, Any]]: ...

    def record_resource_refresh(
        self,
        subscription_id: str,
        *,
        result: Optional[str] = None,
        skip_reason: Optional[str] = None,
        next_eligible_at: Optional[datetime] = None,
        job_id: Optional[str] = None,
        error_code: Optional[str] = None,
        clear_error: bool = False,
        evaluated: bool = False,
        started: bool = False,
        completed: bool = False,
    ) -> None: ...


class SubscriptionWork(Protocol):
    def prewarm_allowed(self, reason: str) -> bool: ...

    def prewarm_subscription(
        self,
        subscription: Dict[str, Any],
        *,
        season: Optional[int] = None,
        priority: int = 60,
        reason: str = "subscription",
        max_jobs: int = 4,
        force: bool = False,
        fetch_ids: list[str] | None = None,
    ) -> int: ...

    async def reconcile_subscription(
        self, subscription: Dict[str, Any], *, force: bool = False
    ) -> Dict[str, int]: ...

    def refresh_awaiting_selection_candidates(
        self, subscription: Dict[str, Any], *, season: Optional[int] = None
    ) -> int: ...

    def retry_task(self, task_id: str) -> dict: ...


class RuntimeMaintenanceWork(Protocol):
    async def _refresh_pansou_health_if_due(self, now: datetime, force: bool = False) -> None: ...

    def _prune_caches_if_due(self) -> None: ...

    def _prune_task_events_if_due(self) -> None: ...

    async def _flush_ingest_notices(self) -> None: ...


class JobPipeline(JobServices, ResourceWork, SubscriptionWork, RuntimeMaintenanceWork, Protocol):
    pass
