"""A rejected season must never authorize its own files or an arbitrary new source."""
from __future__ import annotations

import json
import sqlite3

from app.contracts.episode_identity import EpisodeIdentityError, SourceClaim
from app.domain import resource_share_hash
from app.services.replacement_sources import replacement_source_key, replaced_source_keys
from .source_store import EpisodeSourceStore
from .season_guard import CROSS_SEASON


def pinned_pack(conn: sqlite3.Connection, task: dict) -> dict | None:
    if not task.get("replaces_task_id"):
        return None
    row = conn.execute("""SELECT detail_json FROM episode_identity_event
        WHERE kind='confirmed_pack_replacement' AND json_extract(detail_json,'$.replacement')=?""",
        (task["id"],)).fetchone()
    return json.loads(row[0]) if row else None


def whole_pack(conn: sqlite3.Connection, source: SourceClaim) -> bool:
    if source.mode != "continuous" or source.season is not None or not source.declaration_id:
        return False
    store = EpisodeSourceStore(conn)
    full = store.claim(source.declaration_id)
    return (len(full.episodes) > 1 and full.mode == source.mode and full.variant_id == source.variant_id
            and full.source_sha256 == source.source_sha256 and full.series_id == source.series_id
            and full.origin_id == source.origin_id and not full.excluded)


def validate_alternate(conn: sqlite3.Connection, task: dict, transfer: dict, resource_id: str) -> str:
    from .candidates import proofs_for_target
    from .execution_files import _preview_received_files

    if (task["state"] != "failed" or task.get("failure_code") != "file_identity_unconfirmed"
            or task.get("failure_stage") != "transfer" or task.get("completion_policy") != "asset_delivery_v1"
            or task.get("replaces_task_id") or task.get("organizer_proof_json")
            or conn.execute("SELECT 1 FROM episode_task_file_evidence WHERE task_id=?", (task["id"],)).fetchone()):
        raise ValueError("当前任务不支持跨季换源")
    preview = _preview_received_files(conn, task, transfer)
    videos = [m for m in preview[1] if m.reason != "not_a_video"] if preview else []
    if not preview or not videos or any(m.reason != CROSS_SEASON for m in videos):
        raise ValueError("原文件清单不完整或包含其他编号，请核对原转存")
    resource = conn.execute("""SELECT share_url,share_hash FROM resource_item
        WHERE id=? AND transfer_type='magnet' AND permanent_state IS NULL""", (resource_id,)).fetchone()
    if (not resource or resource_share_hash(resource["share_url"]) != resource["share_hash"]
            or replacement_source_key(resource["share_url"]) in replaced_source_keys(conn, task["id"])):
        raise ValueError("请选择其他有效合集")
    for proof in proofs_for_target(conn, preview[0]):
        source = proof.claim
        if conn.execute("SELECT 1 FROM resource_origin WHERE id=? AND resource_id=?",
                        (source.origin_id, resource_id)).fetchone() and whole_pack(conn, source):
            return resource["share_hash"]
    raise EpisodeIdentityError("合集编号尚未完整确认或未覆盖本集")


def check_pin(conn: sqlite3.Connection, task: dict, candidate: dict, episode: str, claim: SourceClaim) -> None:
    pack = pinned_pack(conn, task)
    if pack and (pack["resource"] != candidate.get("resource_id") or pack["share"] != candidate.get("share_hash")
                 or pack["episode"] != episode or not whole_pack(conn, claim)):
        raise EpisodeIdentityError("confirmed_pack_changed")
