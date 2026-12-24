"""Read-only missing plans and evidence-backed adoption, never provider writes."""

from collections.abc import Callable
import hashlib
import json
import sqlite3
from contextlib import nullcontext
from typing import Any

from app.application.delivery_reservation import DeliveryReservationService
from app.domain import FINISHED_STATE_SQL
from app.application.subscription_progress import progress_status, subscription_progress
from app.episode_store import EpisodeCache
from app.services.episode_eligibility import ACTIVE_SUBSCRIPTION_SQL
from app.pipeline_store import PipelineStore, iso
from app.services.filesystem_catalog.binding import verify_binding
from app.services.filesystem_catalog.reader import CatalogReadError, RootReader
from app.services.library_inventory import FilesystemLibrary, InventoryUnavailable
from pathlib import Path
from app.application.pipeline_delivery_context import FrozenDeliveryContextV2, read_delivery_key
from app.config import AppPaths
from app.services.episode_identity.inventory_projection import projection_enabled
from app.services.episode_identity.inventory_reuse import matches_reuse_stream, check_reuse_policy


def missing_plan(conn: sqlite3.Connection, library: FilesystemLibrary, subscription: dict) -> dict:
    with library.catalog.snapshot():
        state = library.require_current()
        tmdb = int(subscription["tmdb_id"])
        is_movie = subscription["kind"] == "movie"
        present = ({(0, 0)} if library.media_by_tmdb(tmdb, "movie") else set()) if is_movie else library.present_episodes(tmdb)
        progress = subscription_progress(
            subscription, [] if is_movie else library.cached_episodes(tmdb), present,
            None if is_movie else library.subscription_schedule(tmdb),
        )
        return {"subscription_id": subscription["id"], "root_id": library.root_id,
                "scan_id": state["published_scan_id"], "binding_version": state["binding_version"],
                "change_seq": state["change_seq"], "source": "filesystem", "read_only": True,
                "present": sorted(present), "expected": sorted(progress.expected), "missing": sorted(progress.missing)}


def subscription_counts(conn: sqlite3.Connection, library: FilesystemLibrary | None, subscriptions: list[dict],
                        *, inventory_block: dict[str, str] | None = None) -> list[dict]:
    with library.catalog.snapshot() if library else nullcontext():
        states: dict[str, Any] = {}
        presence: dict[tuple[str, int], set[tuple[int, int]]] = {}
        posters: dict[tuple[str, int], str] = {}
        freshness = "unavailable"
        keys = {(sub["kind"], sub["tmdb_id"]) for sub in subscriptions}
        try:
            if library:
                states, presence, posters = library.presence_snapshot(keys)
                freshness = "current"
        except InventoryUnavailable as exc:
            inventory_block = exc.public_block()
            if library and exc.reason in {"scan_in_progress", "identity_backfill_pending"}:
                try:
                    scan_id, checked_at, presence, posters = library.previous_subscription_presence(keys)
                    inventory_block["lastCompleteAt"] = checked_at
                    states, freshness = {"published_scan_id": scan_id}, "previous"
                except InventoryUnavailable as previous_error:
                    inventory_block = previous_error.public_block()
        tasks = {
            row["subscription_id"]: (row["total"], row["active"])
            for row in conn.execute(
                f"""SELECT subscription_id, COUNT(*) total,
                    SUM(CASE
                        WHEN state IN {FINISHED_STATE_SQL} OR episode_hold_reason IS NOT NULL
                            OR delivery_hold_reason IS NOT NULL THEN 0
                        WHEN state IN ('pending_search','searching','pending_transfer','awaiting_selection','waiting_resource')
                            AND NOT {ACTIVE_SUBSCRIPTION_SQL} THEN 0
                        ELSE 1 END) active
                    FROM pipeline_task
                    WHERE subscription_id IN (SELECT value FROM json_each(?))
                      AND history_hidden_at IS NULL GROUP BY subscription_id""",
                (json.dumps([sub["id"] for sub in subscriptions]),),
            )
        }
        tmdb_ids = json.dumps(sorted({int(sub["tmdb_id"]) for sub in subscriptions if sub["kind"] == "tv"}))
        episodes: dict[int, list[dict]] = {}
        for row in conn.execute(
            """SELECT * FROM tmdb_episode_cache WHERE tmdb_id IN (SELECT value FROM json_each(?))""",
            (tmdb_ids,),
        ):
            episodes.setdefault(row["tmdb_id"], []).append(dict(row))
        schedules = {row["tmdb_id"]: dict(row) for row in conn.execute(
            """SELECT * FROM tmdb_subscription_schedule WHERE tmdb_id IN (SELECT value FROM json_each(?))""",
            (tmdb_ids,),
        )}
        statuses = EpisodeCache(conn).series_statuses(list(episodes))
        result = []
        for subscription in subscriptions:
            kind, tmdb_id = subscription["kind"], subscription["tmdb_id"]
            present = presence.get((kind, tmdb_id), set())
            progress = subscription_progress(subscription, episodes.get(tmdb_id, []), present,
                                             schedules.get(tmdb_id), statuses.get(tmdb_id))
            total, active = tasks.get(subscription["id"], (0, 0))
            result.append({**subscription, "task_count": total, "active_count": active,
                **({"inventory_block": inventory_block} if inventory_block else {}),
                "expected_count": len(progress.expected),
                "missing_count": len(progress.missing) if states else None,
                "present_count": len(progress.expected & present) if states else None,
                "movie_present": int(bool(present)) if kind == "movie" else 0,
                "progress_status": progress_status(kind, progress) if states else None,
                "inventory_poster_url": posters.get((kind, tmdb_id)),
                "inventory_state": freshness,
                "inventory_source": "filesystem", "inventory_scan_id": states.get("published_scan_id"),
                "inventory_series_status": statuses.get(tmdb_id)})
        return result


def adopt_local_assets(conn: sqlite3.Connection, store: PipelineStore, library: FilesystemLibrary,
                       subscription: dict, *, snapshot: tuple[dict, list[dict]] | None = None,
                       checkpoint: Callable[[], None] = lambda: None) -> int:
    """Adopt untouched work and close unused reservations when the local file is verified."""
    state, rows = snapshot if snapshot is not None else library.verified_media_snapshot(
        subscription["kind"], subscription["tmdb_id"],
    )
    if not rows and (subscription["kind"] != "tv" or not projection_enabled(conn, subscription["tmdb_id"])):
        return 0
    proofs = {(row["season"] or 0, row["episode"] or 0): row for row in rows}
    tasks = [dict(row) for row in conn.execute("""SELECT * FROM pipeline_task
        WHERE subscription_id=? AND state IN ('pending_search','waiting_resource','awaiting_selection','pending_transfer')
        AND (lease_until IS NULL OR lease_until<=?)
        AND ((transfer_job_id IS NULL AND delivery_reservation_id IS NULL)
             OR (state='pending_transfer' AND delivery_reservation_id IS NOT NULL))
        AND delivery_intent_id IS NULL AND delivery_receipt_id IS NULL
        AND delivery_hold_reason IS NULL AND drivemby_gate_json IS NULL""",
        (subscription["id"], iso()))]
    if not tasks:
        return 0
    root = library.require_snapshot(state)
    reservations = DeliveryReservationService(conn)
    reuse_candidates: dict[str,list[dict]] | None = None
    key: bytes | None = None
    adopted = 0
    try:
        with RootReader(Path(root["path"])) as reader:
            verify_binding(reader, root)
            for task in tasks:
                if task["delivery_reservation_id"] and not reservations.can_cancel_task_claim(task["id"]):
                    continue
                checkpoint()
                try:
                    envelope = json.loads(task.get('delivery_context_json') or '{}')
                except (TypeError, ValueError):
                    continue
                if not isinstance(envelope,dict):
                    continue
                if task['media_kind'] == 'tv' and 'episode_identity_id' not in envelope:
                    continue
                context = FrozenDeliveryContextV2(**envelope) if task['media_kind'] == 'tv' else None
                if context is not None:
                    if not check_reuse_policy(conn,task,context):
                        continue
                    if reuse_candidates is None:
                        reuse_candidates = {}
                        for file in library.verified_files(subscription['kind'], subscription['tmdb_id'], use_episode_identity=True):
                            if file.get('episode_id') and file['ownership'] == 'managed':
                                reuse_candidates.setdefault(file['episode_id'],[]).append(file)
                    candidates = reuse_candidates.get(context.episode_identity_id,[])
                    row = candidates[0] if len(candidates) == 1 else None
                else:
                    row = proofs.get((task["season"], task["episode"]))
                if row is None:
                    continue
                try:
                    data = reader.read(row["path"], 65536).data
                    digest = hashlib.sha256(data).hexdigest()
                except (CatalogReadError, OSError):
                    raise InventoryUnavailable("inventory_file_changed") from None
                if digest != row["sha256"]:
                    raise InventoryUnavailable("inventory_file_changed")
                if context is not None:
                    key = key if key is not None else read_delivery_key(AppPaths.STRM_KEY)
                    if not matches_reuse_stream(data,key,context):
                        continue
                checkpoint()
                if task["delivery_reservation_id"]:
                    with conn:
                        conn.execute("BEGIN IMMEDIATE")
                        library.require_snapshot(state)
                        unleased = conn.execute(
                            "SELECT 1 FROM pipeline_task WHERE id=? AND (lease_until IS NULL OR lease_until<=?)",
                            (task["id"], iso()),
                        ).fetchone()
                        if unleased and reservations.can_cancel_task_claim(task["id"]):
                            reservations.cancel_task_claim_in_transaction(
                                task["id"], detail="本地文件已核验，结束尚未提交的转存",
                            )
                    continue
                proof = {"task_id": task["id"], "root_id": root["id"], "scan_id": state["published_scan_id"],
                    "asset_id": row["id"], "asset_version_id": row["version_id"], "path": row["path"],
                    "sha256": row["sha256"], "binding_version": state["binding_version"], "change_seq": state["change_seq"]}
                adopted += int(store.adopt_local_asset(proof))
    except (CatalogReadError, OSError):
        raise InventoryUnavailable("inventory_binding_unavailable") from None
    return adopted
