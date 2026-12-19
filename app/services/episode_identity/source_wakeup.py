"""Apply new episode evidence inside its publishing transaction."""
from collections.abc import Callable, Iterable
from functools import cache
import sqlite3

from app.domain import TaskState
from app.pipeline_store import PipelineStore, iso
from app.pipeline_store.resource_waits import NUMBERING_WAIT_STAGE, recorded_resource_waits
from app.repositories import SubscriptionRepo
from app.services.episode_eligibility import ACTIVE_SUBSCRIPTION_SQL
from app.services.pipeline_search import NO_LOCAL_RESOURCE, SearchDependencies, SearchStage
from .rematch import has_execution_evidence


def wake_source_targets(
    conn: sqlite3.Connection,
    series_id: str,
    targets: Iterable[str],
    *,
    checkpoint: Callable[[], None],
    refresh_numbering: bool = False,
) -> int:
    """Only wake untouched tasks. A new title alone cannot shorten link backoff."""
    if not conn.in_transaction:
        raise RuntimeError("source_wakeup_requires_transaction")
    target_ids = set(targets)
    tasks = [dict(row) for row in conn.execute(f"""
        SELECT pipeline_task.*, b.episode_id FROM episode_identity e
        JOIN episode_task_binding b ON b.episode_id=e.id
        JOIN pipeline_task ON pipeline_task.id=b.task_id
        WHERE e.series_id=? AND media_kind='tv' AND completion_policy='asset_delivery_v1'
          AND (state='waiting_resource' OR (state='pending_search' AND next_run_at>?))
          AND lease_until IS NULL AND history_hidden_at IS NULL
          AND delivery_hold_reason IS NULL AND episode_hold_reason IS NULL
          AND transfer_job_id IS NULL AND delivery_reservation_id IS NULL
          AND forced_candidate_id IS NULL AND selected_candidate_id IS NULL
          AND {ACTIVE_SUBSCRIPTION_SQL}
        """, (series_id, iso())) if refresh_numbering or row["episode_id"] in target_ids]
    if not tasks:
        return 0
    waits = recorded_resource_waits(conn, tasks)
    store = PipelineStore(conn)
    subscriptions = SubscriptionRepo(conn)

    @cache
    def subscription(identifier: str) -> dict:
        result = subscriptions.get(identifier)
        if result is None:
            raise KeyError(identifier)
        return result

    search = SearchStage(SearchDependencies(store, store.catalog, subscription))

    @cache
    def waiting_detail(identifier: str) -> str:
        return search.waiting_detail(subscription(identifier))

    woken = 0
    for task in tasks:
        checkpoint()
        task_id = task["id"]
        reason = waits.get(task_id, {}).get("reason")
        if not reason:
            continue
        if task["episode_id"] in target_ids and not has_execution_evidence(conn, task_id):
            ranked, _ = search.eligible_candidates(task, subscription(task["subscription_id"]))
            ranked = [item for item in ranked if not item.get("reviewed_numbering_manual")]
            if ranked and (reason != "link_backoff" or any(not item.get("auto_excluded") for item in ranked)):
                # Clear the old deadline so the link-check wait disappears on the same commit.
                store.transition(task_id, TaskState.PENDING_SEARCH, "search", "", quiet=True, commit=False)
                woken += 1
                continue
        if not refresh_numbering or task["state"] != "waiting_resource":
            continue
        # An unresolved publisher season is a series-level hint. Update the
        # message once without dispatching unrelated episodes for processing.
        detail = waiting_detail(task["subscription_id"])
        numbering = detail != NO_LOCAL_RESOURCE
        if numbering != (reason == "source_numbering") and not has_execution_evidence(conn, task_id):
            stage = NUMBERING_WAIT_STAGE if numbering else "search"
            store.transition(task_id, TaskState.WAITING_RESOURCE, stage, detail, commit=False)
    return woken
