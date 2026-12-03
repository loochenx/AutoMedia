"""Fence a selected numbering claim before provider side effects."""

import sqlite3
from typing import Any

from app.domain import TaskState
from app.pipeline_store import PipelineStore
from app.services.episode_evidence import origin_fingerprint
from app.services.resource_parsing import PARSER_VERSION


def current_origin_fingerprint(conn: sqlite3.Connection, origin_id: str) -> str | None:
    row = conn.execute("SELECT * FROM resource_origin WHERE id=? AND enabled=1 AND parser_version=?",
                       (origin_id, PARSER_VERSION)).fetchone()
    return origin_fingerprint(dict(row)) if row else None


def candidate_current(conn: sqlite3.Connection, candidate: dict[str, Any]) -> bool:
    origin = candidate.get("origin_id")
    return not origin or (bool(candidate.get("origin_evidence_sha256"))
                          and current_origin_fingerprint(conn, origin) == candidate["origin_evidence_sha256"])


def require_candidate_evidence(store: PipelineStore, task: dict[str, Any], candidate: dict[str, Any]) -> bool:
    identity=task['media_kind'] == 'tv'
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
    if valid:
        return True
    if any(task.get(key) for key in ("transfer_job_id", "delivery_reservation_id", "delivery_intent_id", "delivery_receipt_id")):
        store.hold_delivery_task(task["id"], "resource_evidence_changed")
    else:
        store.transition(task["id"], TaskState.PENDING_SEARCH, "search",
                         "资源编号证据已变化，重新匹配当前资源；未提交转存",
                         {"selected_candidate_id": None, "forced_candidate_id": None})
    return False
