"""Fence a selected numbering claim before provider side effects."""

import sqlite3
import json
from typing import Any

from app.domain import TaskState
from app.pipeline_store import PipelineStore
from app.services.episode_evidence import origin_fingerprint
from app.services.resource_parsing import PARSER_VERSION
from app.services.season_alias import SeasonAliasStore, SiblingStore
from app.services.resource_numbering import source_covers


def current_origin_fingerprint(conn: sqlite3.Connection, origin_id: str) -> str | None:
    row = conn.execute("SELECT * FROM resource_origin WHERE id=? AND enabled=1 AND parser_version=?",
                       (origin_id, PARSER_VERSION)).fetchone()
    return origin_fingerprint(dict(row)) if row else None


def candidate_current(conn: sqlite3.Connection, candidate: dict[str, Any]) -> bool:
    origin = candidate.get("origin_id")
    return not origin or (bool(candidate.get("origin_evidence_sha256"))
                          and current_origin_fingerprint(conn, origin) == candidate["origin_evidence_sha256"])


def require_candidate_evidence(store: PipelineStore, task: dict[str, Any], candidate: dict[str, Any]) -> bool:
    identity=json.loads(task.get('delivery_context_json') or '{}').get('schema')==2
    if identity:
        from app.services.episode_identity.candidates import candidate_proof
        from app.contracts.episode_identity import EpisodeIdentityError
        from app.application.pipeline_delivery_context import DeliveryContextError
        own=not store.conn.in_transaction
        if own:store.conn.execute('BEGIN')
        try:
            candidate_proof(store.conn,task,candidate)
            valid=True
        except (EpisodeIdentityError,DeliveryContextError):
            valid=False
        finally:
            if own:store.conn.rollback()
    else:
        valid = candidate_current(store.conn, candidate)
    if valid and not identity and task.get("media_kind") == "tv" and candidate.get("origin_id") and candidate.get("coverage_kind") != "unverified_episode":
        origin = store.conn.execute("SELECT * FROM resource_origin WHERE id=?", (candidate["origin_id"],)).fetchone()
        manual = store.conn.execute("""SELECT 1 FROM resource_media_binding b JOIN catalog_media m ON m.id=b.media_id
            WHERE b.resource_id=? AND b.match_state='confirmed' AND m.tmdb_id=? AND m.media_kind='tv'""",
            (candidate.get("resource_id"), task["tmdb_id"])).fetchone()
        if not manual:
            subscription = store.conn.execute("SELECT title,original_title,aliases FROM subscription WHERE id=?", (task["subscription_id"],)).fetchone()
            titles = [value for value in [subscription["title"], subscription["original_title"],
                      *str(subscription["aliases"] or "").replace("，", ",").split(",")] if value]
            valid = source_covers(dict(origin), titles, SeasonAliasStore(store.conn).applied_map(int(task["tmdb_id"])),
                                  int(task["season"]), int(task["episode"]), candidate["origin_id"],
                                  blocking=SiblingStore(store.conn).blocking_titles(int(task["tmdb_id"])))
    if valid:
        return True
    if any(task.get(key) for key in ("transfer_job_id", "delivery_reservation_id", "delivery_intent_id", "delivery_receipt_id")):
        store.hold_delivery_task(task["id"], "resource_evidence_changed")
    else:
        store.transition(task["id"], TaskState.PENDING_SEARCH, "search",
                         "资源编号证据已变化，重新匹配当前资源；未提交转存",
                         {"selected_candidate_id": None, "forced_candidate_id": None})
    return False
