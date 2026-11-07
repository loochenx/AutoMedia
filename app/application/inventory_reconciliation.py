"""Read-only missing plans and evidence-backed adoption, never provider writes."""

from collections.abc import Callable
import hashlib
import json
import sqlite3

from app.domain import FINISHED_STATE_VALUES
from app.pipeline_store import PipelineStore
from app.services.filesystem_catalog.binding import verify_binding
from app.services.filesystem_catalog.reader import RootReader
from app.services.filesystem_catalog.store import CatalogStore
from app.services.library_inventory import FilesystemLibrary, InventoryUnavailable
from pathlib import Path
from app.contracts.episodes import AirState, schedule_state
from app.application.pipeline_delivery_context import FrozenDeliveryContextV2, read_delivery_key
from app.config import AppPaths
from app.services.episode_identity.inventory_reuse import matches_reuse_stream, check_reuse_policy


def missing_plan(conn: sqlite3.Connection, library: FilesystemLibrary, subscription: dict) -> dict:
    with library.catalog.snapshot():
        state = library.require_current()
        tmdb = int(subscription["tmdb_id"])
        if subscription["kind"] == "movie":
            present = {(0, 0)} if library.media_by_tmdb(tmdb, "movie") else set()
            expected = {(0, 0)}
        else:
            present = library.present_episodes(tmdb)
            expected = {key for key in library.aired_episodes(tmdb)
                        if (subscription["season"] is None or subscription["season"] == key[0])
                        and key[1] >= (subscription.get("start_episode") or 1)}
        return {"subscription_id": subscription["id"], "root_id": library.root_id,
                "scan_id": state["published_scan_id"], "binding_version": state["binding_version"],
                "change_seq": state["change_seq"], "source": "filesystem", "read_only": True,
                "present": sorted(present), "expected": sorted(expected), "missing": sorted(expected - present)}


def subscription_counts(conn: sqlite3.Connection, library: FilesystemLibrary, subscriptions: list[dict]) -> list[dict]:
    with library.catalog.snapshot():
        state, presence, posters = library.presence_snapshot({(sub["kind"], sub["tmdb_id"]) for sub in subscriptions})
        tasks: dict[str, list[tuple[str, bool]]] = {}
        for row in conn.execute("SELECT subscription_id,state,episode_hold_reason FROM pipeline_task"):
            tasks.setdefault(row["subscription_id"], []).append((row["state"], bool(row["episode_hold_reason"])))
        aired: dict[int, set[tuple[int, int]]] = {}
        for row in conn.execute("SELECT tmdb_id,season,episode,air_date FROM tmdb_episode_cache"):
            if schedule_state(row["air_date"]) == AirState.DUE:
                aired.setdefault(row["tmdb_id"], set()).add((row["season"], row["episode"]))
        statuses = library.series_statuses([sub["tmdb_id"] for sub in subscriptions])
        result = []
        for subscription in subscriptions:
            movie = subscription["kind"] == "movie"
            present = presence.get((subscription["kind"], subscription["tmdb_id"]), set())
            expected = {(0, 0)} if movie else {key for key in aired.get(subscription["tmdb_id"], ())
                if (subscription["season"] is None or subscription["season"] == key[0])
                and key[1] >= (subscription.get("start_episode") or 1)}
            states = tasks.get(subscription["id"], [])
            result.append({**subscription, "task_count": len(states),
                "active_count": sum(state not in FINISHED_STATE_VALUES and not held for state, held in states),
                "expected_count": len(expected) if not movie else 0,
                "missing_count": len(expected - present) if not movie else 0,
                "movie_present": int(bool(present)) if movie else 0,
                "inventory_poster_url": posters.get((subscription["kind"], subscription["tmdb_id"])),
                "inventory_source": "filesystem", "inventory_scan_id": state["published_scan_id"],
                "inventory_series_status": statuses.get(subscription["tmdb_id"])})
        return result


def adopt_local_assets(conn: sqlite3.Connection, store: PipelineStore, library: FilesystemLibrary,
                       subscription: dict, *, checkpoint: Callable[[],None] = lambda:None) -> int:
    state = library.require_current()
    root = CatalogStore(conn).root(library.root_id)
    kind, tmdb = subscription["kind"], subscription["tmdb_id"]
    rows = library.verified_files(kind, tmdb)
    proofs = {(row["season"] or 0, row["episode"] or 0): row for row in rows}
    tasks = [dict(row) for row in conn.execute("""SELECT * FROM pipeline_task
        WHERE subscription_id=? AND state IN ('pending_search','waiting_resource','awaiting_selection')
        AND transfer_job_id IS NULL AND delivery_reservation_id IS NULL AND delivery_intent_id IS NULL
        AND delivery_receipt_id IS NULL AND drivemby_gate_json IS NULL""", (subscription["id"],))]
    reuse_candidates: dict[str,list[dict]] | None = None
    key: bytes | None = None
    adopted = 0
    with RootReader(Path(root["path"])) as reader:
        verify_binding(reader, root)
        for task in tasks:
            checkpoint()
            try:
                envelope = json.loads(task.get('delivery_context_json') or '{}')
            except (TypeError, ValueError):
                continue
            if not isinstance(envelope,dict):
                continue
            context = FrozenDeliveryContextV2(**envelope) if envelope.get('schema') == 2 else None
            if context is not None:
                if not check_reuse_policy(conn,task,context):
                    continue
                if reuse_candidates is None:
                    reuse_candidates = {}
                    for file in library.verified_files(kind,tmdb,use_episode_identity=True):
                        if file.get('episode_id') and file['ownership'] == 'managed':
                            reuse_candidates.setdefault(file['episode_id'],[]).append(file)
                candidates = reuse_candidates.get(context.episode_identity_id,[])
                row = candidates[0] if len(candidates) == 1 else None
            else:
                row = proofs.get((task["season"], task["episode"]))
            if row is None:
                continue
            read = reader.read(row["path"], 65536)
            if hashlib.sha256(read.data).hexdigest() != row["sha256"]:
                raise InventoryUnavailable("inventory_file_changed")
            if context is not None:
                key = key if key is not None else read_delivery_key(AppPaths.STRM_KEY)
                if not matches_reuse_stream(read.data,key,context):
                    continue
            library.require_current()
            checkpoint()
            proof = {"task_id": task["id"], "root_id": root["id"], "scan_id": state["published_scan_id"],
                "asset_id": row["id"], "asset_version_id": row["version_id"], "path": row["path"],
                "sha256": row["sha256"], "binding_version": state["binding_version"], "change_seq": state["change_seq"]}
            adopted += int(store.adopt_local_asset(proof))
    return adopted
