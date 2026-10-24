from __future__ import annotations
import sqlite3
import uuid
from typing import Any, Dict, List, Optional, Sequence

from app.domain import (
    resource_url_hash,
    resource_url_with_access,
)
from app.pipeline_store import iso
from app.services.resource_labels import (
    evidence_label as evidence_label,
)

from app.security import redact_sensitive

from app.resource_catalog_common import PERMANENT_SHARE_CODES


class ResourceCatalogValidation:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def mark_origin_access_error(self, origin_id: str, detail: str) -> None:
        with self.conn:
            self.conn.execute(
                """UPDATE resource_origin SET enabled = 0,
                   failure_code = 'access_code_invalid', failure_detail = ?
                   WHERE id = ?""",
                (detail, origin_id),
            )

    def add_validation_event(
        self,
        resource_id: str,
        kind: str,
        result_code: str,
        *,
        previous_state: Optional[str] = None,
        new_state: Optional[str] = None,
        detail: Optional[str] = None,
        origin_id: Optional[str] = None,
        job_id: Optional[str] = None,
    ) -> None:
        with self.conn:
            self.conn.execute(
                """INSERT INTO resource_validation_event
                   (id, resource_id, origin_id, job_id, kind, result_code,
                    previous_state, new_state, detail, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    str(uuid.uuid4()),
                    resource_id,
                    origin_id,
                    job_id,
                    kind,
                    result_code,
                    previous_state,
                    new_state,
                    redact_sensitive(detail or "")[:1000] or None,
                    iso(),
                ),
            )

    def mark_share_invalid(
        self,
        share_hash: str,
        code: str,
        detail: str,
        *,
        source: str = "pan115",
        job_id: Optional[str] = None,
    ) -> None:
        if code not in PERMANENT_SHARE_CODES:
            raise ValueError("only explicit permanent share failures may be persisted")
        row = self.conn.execute(
            "SELECT id, permanent_state FROM resource_item WHERE share_hash = ?",
            (share_hash,),
        ).fetchone()
        if not row:
            return
        now = iso()
        with self.conn:
            self.conn.execute(
                """UPDATE resource_item SET permanent_state = ?,
                   permanent_reason = ?, permanent_verified_at = ?,
                   permanent_source = ?, suspected_state = NULL,
                   suspected_reason = NULL, suspected_at = NULL,
                   last_recheck_at = CASE WHEN ? IS NULL THEN last_recheck_at ELSE ? END,
                   last_recheck_result = CASE WHEN ? IS NULL THEN last_recheck_result ELSE ? END,
                   updated_at = ? WHERE share_hash = ?""",
                (
                    code,
                    redact_sensitive(detail)[:1000],
                    now,
                    source,
                    job_id,
                    now,
                    job_id,
                    code,
                    now,
                    share_hash,
                ),
            )
            self.conn.execute(
                """INSERT INTO resource_validation_event
                   (id, resource_id, job_id, kind, result_code, previous_state,
                    new_state, detail, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    str(uuid.uuid4()),
                    row["id"],
                    job_id,
                    "permanent_recheck" if job_id else "pan115_confirmation",
                    code,
                    row["permanent_state"],
                    code,
                    redact_sensitive(detail)[:1000],
                    now,
                ),
            )

    def mark_share_suspected(self, share_hash: str, code: str, detail: str) -> None:
        row = self.conn.execute(
            "SELECT id, permanent_state FROM resource_item WHERE share_hash = ?",
            (share_hash,),
        ).fetchone()
        if not row or row["permanent_state"]:
            return
        now = iso()
        with self.conn:
            self.conn.execute(
                """UPDATE resource_item SET suspected_state = ?,
                   suspected_reason = ?, suspected_at = ?, updated_at = ?
                   WHERE share_hash = ?""",
                (code, redact_sensitive(detail)[:1000], now, now, share_hash),
            )
            self.conn.execute(
                """INSERT INTO resource_validation_event
                   (id, resource_id, kind, result_code, previous_state,
                    new_state, detail, created_at)
                   VALUES (?, ?, 'pan115_transfer', ?, NULL, 'suspected',
                           ?, ?)""",
                (
                    str(uuid.uuid4()),
                    row["id"],
                    code,
                    redact_sensitive(detail)[:1000],
                    now,
                ),
            )

    def clear_share_suspicion(self, share_hash: str, detail: str) -> None:
        """Retire a suspicion once the share has actually been received again.

        Nothing else clears ``suspected_state``: ``restore_share`` only runs on
        permanently retired resources.  Without this, a share demoted after one
        refused transfer would stay demoted forever, even after 115 starts
        accepting it again.  A completed ``share/receive`` is the only evidence
        that settles the question, so this is the only caller.
        """

        row = self.conn.execute(
            """SELECT id, suspected_state FROM resource_item
               WHERE share_hash = ?""",
            (share_hash,),
        ).fetchone()
        if not row or not row["suspected_state"]:
            return
        now = iso()
        with self.conn:
            self.conn.execute(
                """UPDATE resource_item SET suspected_state = NULL,
                   suspected_reason = NULL, suspected_at = NULL, updated_at = ?
                   WHERE share_hash = ?""",
                (now, share_hash),
            )
            self.conn.execute(
                """INSERT INTO resource_validation_event
                   (id, resource_id, kind, result_code, previous_state,
                    new_state, detail, created_at)
                   VALUES (?, ?, 'pan115_transfer', 'restored', 'suspected',
                           NULL, ?, ?)""",
                (
                    str(uuid.uuid4()),
                    row["id"],
                    redact_sensitive(detail)[:1000],
                    now,
                ),
            )

    def restore_share(self, resource_id: str, detail: str, job_id: str) -> None:
        row = self.conn.execute(
            "SELECT permanent_state FROM resource_item WHERE id = ?",
            (resource_id,),
        ).fetchone()
        if not row:
            raise KeyError(resource_id)
        now = iso()
        with self.conn:
            self.conn.execute(
                """UPDATE resource_item SET permanent_state = NULL,
                   permanent_reason = NULL, permanent_verified_at = NULL,
                   permanent_source = NULL, suspected_state = NULL,
                   suspected_reason = NULL, suspected_at = NULL,
                   last_recheck_at = ?, last_recheck_result = 'restored',
                   updated_at = ? WHERE id = ?""",
                (now, now, resource_id),
            )
            self.conn.execute(
                """INSERT INTO resource_validation_event
                   (id, resource_id, job_id, kind, result_code, previous_state,
                    new_state, detail, created_at)
                   VALUES (?, ?, ?, 'permanent_recheck', 'restored', ?,
                           'restored', ?, ?)""",
                (
                    str(uuid.uuid4()),
                    resource_id,
                    job_id,
                    row["permanent_state"],
                    redact_sensitive(detail)[:1000],
                    now,
                ),
            )

    def record_recheck(
        self,
        resource_id: str,
        result: str,
        detail: str,
        job_id: str,
        origin_id: Optional[str] = None,
    ) -> None:
        row = self.conn.execute(
            "SELECT permanent_state FROM resource_item WHERE id = ?",
            (resource_id,),
        ).fetchone()
        if not row:
            raise KeyError(resource_id)
        now = iso()
        with self.conn:
            self.conn.execute(
                """UPDATE resource_item SET last_recheck_at = ?,
                   last_recheck_result = ?, updated_at = ? WHERE id = ?""",
                (now, result, now, resource_id),
            )
            self.conn.execute(
                """INSERT INTO resource_validation_event
                   (id, resource_id, origin_id, job_id, kind, result_code,
                    previous_state, new_state, detail, created_at)
                   VALUES (?, ?, ?, ?, 'permanent_recheck', ?, ?, ?, ?, ?)""",
                (
                    str(uuid.uuid4()),
                    resource_id,
                    origin_id,
                    job_id,
                    result,
                    row["permanent_state"],
                    row["permanent_state"],
                    redact_sensitive(detail)[:1000],
                    now,
                ),
            )

    def resources_for_check(
        self, resource_ids: Sequence[str], *, permanent_only: bool = False
    ) -> List[Dict[str, Any]]:
        ids = list(dict.fromkeys(str(item) for item in resource_ids if item))
        if not ids:
            return []
        marks = ",".join("?" for _ in ids)
        permanent = " AND item.permanent_state IS NOT NULL" if permanent_only else ""
        rows = self.conn.execute(
            f"""SELECT item.id AS resource_id, item.share_hash, item.share_url,
                       item.permanent_state, origin.id AS origin_id,
                       origin.access_code, origin.trust_score,
                       origin.last_seen_at, origin.health_url_hash
                FROM resource_item item
                LEFT JOIN resource_origin origin
                  ON origin.resource_id = item.id
                 AND origin.enabled = 1
                 AND (origin.stale_at IS NULL OR origin.stale_at > ?)
                WHERE item.id IN ({marks}) AND item.transfer_type = 'share'{permanent}
                ORDER BY item.id, origin.trust_score DESC,
                         origin.last_seen_at DESC""",
            (iso(), *ids),
        ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["health_url"] = resource_url_with_access(
                item["share_url"], item.get("access_code")
            )
            item["health_url_hash"] = item.get("health_url_hash") or resource_url_hash(
                item["health_url"]
            )
            result.append(item)
        order = {resource_id: index for index, resource_id in enumerate(ids)}
        return sorted(result, key=lambda item: order.get(item["resource_id"], len(order)))
