from __future__ import annotations
import sqlite3
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple, TYPE_CHECKING

if TYPE_CHECKING:
    from app.resource_catalog import ResourceCatalog
    from app.application.pipeline_delivery_context import FrozenDeliveryContext
from app.domain import TaskState
from app.pipeline_store_common import (
    TERMINAL_TRANSFER_STATES as TERMINAL_TRANSFER_STATES,
    SHARED_RETRY_SIBLING_DELAY as SHARED_RETRY_SIBLING_DELAY,
    SHARED_NOT_RECEIVABLE_WINDOW as SHARED_NOT_RECEIVABLE_WINDOW,
    _RETRY_FROM_SEARCH_CODES as _RETRY_FROM_SEARCH_CODES,
    TransferAlreadySubmittedError as TransferAlreadySubmittedError,
    utcnow as utcnow,
    iso as iso,
    parse_iso as parse_iso,
    _task_dict as _task_dict,
    RUNNABLE_TASK_STATES,
)

from app.pipeline_store_lifecycle import PipelineStoreLifecycle, PipelineStoreLifecycleDependencies
from app.pipeline_store_events import PipelineStoreEvents
from app.pipeline_store_candidates import (
    PipelineStoreCandidates,
    PipelineStoreCandidatesDependencies,
)
from app.pipeline_store_transfers import PipelineStoreTransfers, PipelineStoreTransfersDependencies


class PipelineStore:
    def __init__(
        self,
        conn: sqlite3.Connection,
        *,
        delivery_context_factory: Optional[Callable[..., FrozenDeliveryContext]] = None,
    ):
        self.conn = conn
        self._catalog: Optional[ResourceCatalog] = None
        self._lifecycle = PipelineStoreLifecycle(
            conn,
            PipelineStoreLifecycleDependencies(
                _add_event_locked=lambda *args, **kwargs: self._add_event_locked(*args, **kwargs)
            ),
            delivery_context_factory,
        )
        self._events = PipelineStoreEvents(conn)
        self._candidates = PipelineStoreCandidates(
            conn,
            PipelineStoreCandidatesDependencies(
                _add_event_locked=lambda *args, **kwargs: self._add_event_locked(*args, **kwargs),
                get_task=lambda *args, **kwargs: self.get_task(*args, **kwargs),
                transition=lambda *args, **kwargs: self.transition(*args, **kwargs),
                catalog=lambda: self.catalog,
            ),
        )
        self._transfers = PipelineStoreTransfers(
            conn,
            PipelineStoreTransfersDependencies(
                get_task=lambda *args, **kwargs: self.get_task(*args, **kwargs),
                transition=lambda *args, **kwargs: self.transition(*args, **kwargs),
            ),
        )

    RUNNABLE_STATES = RUNNABLE_TASK_STATES

    @property
    def delivery_context_factory(self) -> Optional[Callable[..., FrozenDeliveryContext]]:
        return self._lifecycle.delivery_context_factory

    @delivery_context_factory.setter
    def delivery_context_factory(
        self, factory: Optional[Callable[..., FrozenDeliveryContext]]
    ) -> None:
        self._lifecycle.delivery_context_factory = factory

    @property
    def catalog(self) -> ResourceCatalog:
        if self._catalog is None:
            from app.resource_catalog import ResourceCatalog

            self._catalog = ResourceCatalog(self.conn)
        return self._catalog

    def create_task(
        self, subscription: Dict[str, Any], season: int = 0, episode: int = 0,
        *, replaces: tuple[str, FrozenDeliveryContext] | None = None,
    ) -> Tuple[Dict[str, Any], bool]:
        return self._lifecycle.create_task(subscription, season, episode, replaces=replaces)

    def get_task(self, task_id: str) -> Dict[str, Any]:
        return self._lifecycle.get_task(task_id)

    def has_active_lease(self, subscription_id: str) -> bool:
        return self._lifecycle.has_active_lease(subscription_id)

    def has_unsettled_task(self, subscription_id: str) -> bool:
        return self._lifecycle.has_unsettled_task(subscription_id)

    def has_unsafe_activity(self, subscription_id: str) -> bool:
        return self._lifecycle.has_unsafe_activity(subscription_id)

    def clear_subscription_history(self, subscription_id: str) -> Dict[str, Any]:
        return self._lifecycle.clear_subscription_history(subscription_id)

    def list_tasks(
        self,
        state: Optional[str] = None,
        subscription_id: Optional[str] = None,
        limit: int = 200,
        failure_stage: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        return self._lifecycle.list_tasks(state, subscription_id, limit, failure_stage)

    def tasks_for_media(self, tmdb_id: int) -> List[Dict[str, Any]]:
        return self._lifecycle.tasks_for_media(tmdb_id)

    def counts(self) -> Dict[str, int]:
        return self._lifecycle.counts()

    def import_trend(self, days: int = 7) -> Dict[str, int]:
        return self._lifecycle.import_trend(days)

    def set_fields(self, task_id: str, **fields: Any) -> Dict[str, Any]:
        return self._lifecycle.set_fields(task_id, **fields)

    def acquire_next(self, lease_seconds: int = 60) -> Optional[Dict[str, Any]]:
        return self._lifecycle.acquire_next(lease_seconds)

    def pending_organize_siblings(
        self, task_id: str, cloud_drive_id: str, limit: int
    ) -> List[Dict[str, Any]]:
        return self._lifecycle.pending_organize_siblings(task_id, cloud_drive_id, limit)

    def claim_lease(self, task_id: str, lease_seconds: int) -> bool:
        return self._lifecycle.claim_lease(task_id, lease_seconds)

    def release(self, task_id: str, next_run_at: Optional[datetime] = None) -> None:
        return self._lifecycle.release(task_id, next_run_at)

    def recover_expired_leases(self) -> int:
        return self._lifecycle.recover_expired_leases()

    def transition(
        self,
        task_id: str,
        target: TaskState,
        stage: str,
        detail: str,
        fields: Optional[Dict[str, Any]] = None,
        next_run_at: Optional[datetime] = None,
        quiet: bool = False,
        commit: bool = True,
    ) -> Dict[str, Any]:
        return self._lifecycle.transition(
            task_id, target, stage, detail, fields, next_run_at, quiet, commit
        )

    def adopt_local_asset(self, proof: dict) -> bool:
        return self._lifecycle.adopt_local_asset(proof)

    def fail(
        self,
        task_id: str,
        stage: str,
        code: str,
        detail: str,
        retryable: bool,
        resume_state: TaskState,
    ) -> Dict[str, Any]:
        return self._lifecycle.fail(task_id, stage, code, detail, retryable, resume_state)

    def hold_delivery_task(self, task_id: str, reason: str) -> Dict[str, Any]:
        return self._lifecycle.hold_delivery_task(task_id, reason)

    def release_delivery_hold(self, task_id: str, reason: str) -> Dict[str, Any]:
        return self._lifecycle.release_delivery_hold(task_id, reason)

    def retry(self, task_id: str) -> Dict[str, Any]:
        return self._lifecycle.retry(task_id)

    def cancel(self, task_id: str) -> Dict[str, Any]:
        return self._lifecycle.cancel(task_id)

    def events(self, task_id: str) -> List[Dict[str, Any]]:
        return self._events.events(task_id)

    def progress_events(self, task_id: str) -> List[Dict[str, Any]]:
        return self._events.progress_events(task_id)

    def _event_rows(self, task_id: str) -> Any:
        return self._events._event_rows(task_id)

    def _render_events(self, task_id: str, rows: Any) -> List[Dict[str, Any]]:
        return self._events._render_events(task_id, rows)

    @staticmethod
    def _legacy_transfer_detail(detail: Optional[str], transfer_url: str) -> Optional[str]:
        return PipelineStoreEvents._legacy_transfer_detail(detail, transfer_url)

    def last_event_detail(self, task_id: str) -> str:
        return self._events.last_event_detail(task_id)

    def _add_event_locked(
        self,
        task_id: Optional[str],
        subscription_id: Optional[str],
        stage: str,
        from_state: Optional[str],
        to_state: Optional[str],
        detail: str,
        level: str = "info",
    ) -> None:
        return self._events._add_event_locked(
            task_id, subscription_id, stage, from_state, to_state, detail, level
        )

    def ingest_notices_due(
        self, quiet_seconds: int = 120, max_hold_seconds: int = 600
    ) -> List[List[Dict[str, Any]]]:
        return self._events.ingest_notices_due(quiet_seconds, max_hold_seconds)

    def claim_ingest_notice(self, ids: Sequence[str]) -> None:
        self._events.claim_ingest_notice(ids)

    def defer_ingest_notice(self, ids: Sequence[str], seconds: int) -> None:
        self._events.defer_ingest_notice(ids, seconds)

    def mark_ingest_notified(self, task_ids: Sequence[str]) -> int:
        return self._events.mark_ingest_notified(task_ids)

    def prune_task_events(self, days: int) -> int:
        return self._events.prune_task_events(days)

    def prune_link_health(self) -> int:
        return self._events.prune_link_health()

    def save_pansou_runtime(self, **values: Any) -> None:
        return self._events.save_pansou_runtime(**values)

    def pansou_runtime(self) -> Dict[str, Any]:
        return self._events.pansou_runtime()

    def replace_candidates(
        self, task_id: str, candidates: Sequence[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        return self._candidates.replace_candidates(task_id, candidates)

    def wake_waiting_resources(
        self, tmdb_id: int, media_kind: str, season: Optional[int] = None
    ) -> int:
        return self._candidates.wake_waiting_resources(tmdb_id, media_kind, season)

    def candidates(self, task_id: str, internal: bool = False) -> List[Dict[str, Any]]:
        return self._candidates.candidates(task_id, internal)

    def _attach_display_names(self, items: List[Dict[str, Any]]) -> None:
        return self._candidates._attach_display_names(items)

    def link_health_for(self, urls: Sequence[str]) -> Dict[str, Dict[str, Any]]:
        return self._candidates.link_health_for(urls)

    def cache_link_health(self, checks: Sequence[Dict[str, Any]]) -> None:
        return self._candidates.cache_link_health(checks)

    def active_link_health(self, url: str) -> Optional[Dict[str, Any]]:
        return self._candidates.active_link_health(url)

    def dead_link_verdicts(self, urls: Sequence[str]) -> Dict[str, Dict[str, Any]]:
        return self._candidates.dead_link_verdicts(urls)

    def sanitize_candidates(self) -> Dict[str, int]:
        return self._candidates.sanitize_candidates()

    def known_invalid_resource(self, url: str) -> bool:
        return self._candidates.known_invalid_resource(url)

    def known_invalid_resources(self, urls: Sequence[str]) -> Set[str]:
        return self._candidates.known_invalid_resources(urls)

    def select_candidate(
        self, task_id: str, candidate_id: str, force: bool = False
    ) -> Dict[str, Any]:
        return self._candidates.select_candidate(task_id, candidate_id, force)

    def _select_candidate_locked(
        self, task_id: str, candidate_id: str, force: bool
    ) -> Dict[str, Any]:
        return self._candidates._select_candidate_locked(task_id, candidate_id, force)

    def selected_candidate(self, task_id: str) -> Optional[Dict[str, Any]]:
        return self._candidates.selected_candidate(task_id)

    def completed_transfer_for(
        self, url: str, drive_id: str, target_dir: str
    ) -> Optional[Dict[str, Any]]:
        return self._transfers.completed_transfer_for(url, drive_id, target_dir)

    def completed_transfers_for(
        self, url: str, drive_id: str, target_dir: str
    ) -> List[Dict[str, Any]]:
        return self._transfers.completed_transfers_for(url, drive_id, target_dir)

    def create_manual_transfer(
        self,
        url: str,
        drive_id: str,
        target_dir: str,
        task_ids: Sequence[str],
        file_ids: Sequence[str],
    ) -> Dict[str, Any]:
        return self._transfers.create_manual_transfer(url, drive_id, target_dir, task_ids, file_ids)

    def attach_manual_candidate(
        self,
        task_id: str,
        url: str,
        title: str,
        *,
        work_title: Optional[str] = None,
        evidence_title: Optional[str] = None,
    ) -> Dict[str, Any]:
        return self._transfers.attach_manual_candidate(
            task_id, url, title, work_title=work_title, evidence_title=evidence_title
        )

    def find_or_create_transfer(
        self,
        task_id: str,
        url: str,
        drive_id: str,
        target_dir: str,
        *,
        reuse_unconfirmed_failure: bool = True,
        reuse_completed: bool = True,
        reuse_transfer_id: Optional[str] = None,
        exclude_transfer_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        return self._transfers.find_or_create_transfer(
            task_id,
            url,
            drive_id,
            target_dir,
            reuse_unconfirmed_failure=reuse_unconfirmed_failure,
            reuse_completed=reuse_completed,
            reuse_transfer_id=reuse_transfer_id,
            exclude_transfer_id=exclude_transfer_id,
        )

    def _inherited_file_selection(
        self, task_id: str, share_digest: str, drive_id: str, target_dir: str, transfer_type: str
    ) -> Optional[str]:
        return self._transfers._inherited_file_selection(
            task_id, share_digest, drive_id, target_dir, transfer_type
        )

    def get_transfer(self, transfer_id: str) -> Dict[str, Any]:
        return self._transfers.get_transfer(transfer_id)

    def tasks_for_transfer(self, transfer_id: str) -> List[Dict[str, Any]]:
        return self._transfers.tasks_for_transfer(transfer_id)

    def update_transfer(self, transfer_id: str, **fields: Any) -> Dict[str, Any]:
        return self._transfers.update_transfer(transfer_id, **fields)
