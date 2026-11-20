"""Read-only missing plans and evidence-backed adoption, never provider writes."""

import hashlib
import json
import sqlite3
from contextlib import nullcontext
from typing import Any

from app.domain import FINISHED_STATE_SQL
from app.application.subscription_progress import progress_status, subscription_progress
from app.episode_store import EpisodeCache
from app.services.episode_eligibility import ACTIVE_SUBSCRIPTION_SQL
from app.pipeline_store import PipelineStore, iso
from app.services.filesystem_catalog.binding import verify_binding
from app.services.filesystem_catalog.reader import RootReader
from app.services.filesystem_catalog.store import CatalogStore
from app.services.library_inventory import FilesystemLibrary, InventoryUnavailable
from pathlib import Path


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


def subscription_counts(conn: sqlite3.Connection, library: FilesystemLibrary | None, subscriptions: list[dict]) -> list[dict]:
    with library.catalog.snapshot() if library else nullcontext():
        states: dict[str, Any] = {}
        presence: dict[tuple[str, int], set[tuple[int, int]]] = {}
        posters: dict[tuple[str, int], str] = {}
        try:
            if library:
                states, presence, posters = library.presence_snapshot({(sub["kind"], sub["tmdb_id"]) for sub in subscriptions})
        except InventoryUnavailable:
            pass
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
                "expected_count": len(progress.expected),
                "missing_count": len(progress.missing) if states else None,
                "present_count": len(progress.expected & present) if states else None,
                "movie_present": int(bool(present)) if kind == "movie" else 0,
                "progress_status": progress_status(kind, progress) if states else None,
                "inventory_poster_url": posters.get((kind, tmdb_id)),
                "inventory_state": "current" if states else "unavailable",
                "inventory_source": "filesystem", "inventory_scan_id": states.get("published_scan_id"),
                "inventory_series_status": statuses.get(tmdb_id)})
        return result


def adopt_local_assets(conn: sqlite3.Connection, store: PipelineStore, library: FilesystemLibrary,
                       subscription: dict) -> int:
    state = library.require_current()
    root = CatalogStore(conn).root(library.root_id)
    kind, tmdb = subscription["kind"], subscription["tmdb_id"]
    rows = library.verified_files(kind, tmdb)
    proofs = {(row["season"] or 0, row["episode"] or 0): row for row in rows}
    tasks = [dict(row) for row in conn.execute("""SELECT * FROM pipeline_task
        WHERE subscription_id=? AND state IN ('pending_search','waiting_resource','awaiting_selection','pending_transfer')
        AND (lease_until IS NULL OR lease_until<=?)
        AND transfer_job_id IS NULL AND delivery_reservation_id IS NULL AND delivery_intent_id IS NULL
        AND delivery_receipt_id IS NULL AND drivemby_gate_json IS NULL""",
        (subscription["id"], iso()))]
    adopted = 0
    with RootReader(Path(root["path"])) as reader:
        verify_binding(reader, root)
        for task in tasks:
            row = proofs.get((task["season"], task["episode"]))
            if row is None:
                continue
            read = reader.read(row["path"], 65536)
            if hashlib.sha256(read.data).hexdigest() != row["sha256"]:
                raise InventoryUnavailable("inventory_file_changed")
            library.require_current()
            proof = {"task_id": task["id"], "root_id": root["id"], "scan_id": state["published_scan_id"],
                "asset_id": row["id"], "asset_version_id": row["version_id"], "path": row["path"],
                "sha256": row["sha256"], "binding_version": state["binding_version"], "change_seq": state["change_seq"]}
            adopted += int(store.adopt_local_asset(proof))
    return adopted
