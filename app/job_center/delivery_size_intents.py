"""Bridge durable delivery intents into the size maintenance worker.

Scheduling is database-only.  Provider, media-file and publication I/O remains
owned by ``VideoSizeMaintenanceJobs``.  A delivery receipt is never changed or
deleted here.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from typing import Any

from app.pipeline_store import iso, utcnow
from app.repositories import write_transaction

from .capabilities import JobExecution

from .constants import ACTIVE_STATES, _json


class DeliverySizeIntentError(ValueError):
    """Stable reconciliation error without media paths or credentials."""


class DeliverySizeIntents:
    """Size scheduling waits for independently coordinated local inventory."""

    def __init__(self, execution: JobExecution):
        self.execution = execution
        self.conn: sqlite3.Connection = execution.conn

    def _stamp(self, now: datetime | None = None) -> str:
        return iso(now or utcnow())

    def _set_error(self, intent_ids: list[str], code: str, *, now: datetime | None = None) -> None:
        if not intent_ids:
            return
        placeholders = ",".join("?" for _ in intent_ids)
        self.conn.execute(
            f"""UPDATE video_size_collection_intent SET last_error=?,updated_at=?
                WHERE id IN ({placeholders}) AND state='pending' AND last_error IS NOT ?""",
            (code, self._stamp(now), *intent_ids, code),
        )

    def _recover_terminal_claims(self, *, now: datetime | None = None) -> int:
        rows = self.conn.execute(
            """SELECT i.id,i.job_id,j.state AS job_state
               FROM video_size_collection_intent i
               LEFT JOIN job_run j ON j.id=i.job_id
               WHERE i.state='running'"""
        ).fetchall()
        recovered = 0
        stamp = self._stamp(now)
        for row in rows:
            if row["job_state"] in ACTIVE_STATES:
                continue
            code = "size_intent_job_missing" if row["job_state"] is None else (
                "size_intent_confirmation_missing" if row["job_state"] == "succeeded"
                else f"size_intent_job_{row['job_state']}"
            )
            changed = self.conn.execute(
                """UPDATE video_size_collection_intent
                   SET state='pending',job_id=NULL,last_error=?,updated_at=?
                   WHERE id=? AND state='running' AND job_id=?""",
                (code, stamp, row["id"], row["job_id"]),
            )
            recovered += changed.rowcount
        return recovered

    def _pending_rows(self, limit: int) -> list[dict[str, Any]]:
        return [dict(row) for row in self.conn.execute(
            """SELECT i.*,r.binding_version AS receipt_binding_version,
                      r.asset_version_id AS receipt_asset_version_id,
                      r.path AS receipt_path,r.expected_sha256 AS receipt_sha256,
                      a.current_version_id,a.path AS asset_path,v.observation_json,
                      root.health AS root_health,root.reason AS root_reason,
                      root.binding_version AS current_binding_version
               FROM video_size_collection_intent i
               JOIN asset_delivery_receipt r ON r.id=i.source_receipt_id
               JOIN asset_version v ON v.id=i.asset_version_id
               JOIN media_asset a ON a.id=v.asset_id
               JOIN asset_root root ON root.id=i.root_id
               WHERE i.state='pending'
               ORDER BY i.created_at,i.id LIMIT ?""",
            (max(1, min(int(limit), 1000)),),
        )]

    def _eligible(self, row: dict[str, Any]) -> str | None:
        if (
            row["receipt_asset_version_id"] != row["asset_version_id"]
            or row["receipt_path"] != row["path"]
            or row["receipt_sha256"] != row["strm_sha256"]
        ):
            return "size_intent_receipt_mismatch"
        if row["receipt_binding_version"] != row["current_binding_version"]:
            return "size_intent_root_binding_changed"
        if row["current_version_id"] != row["asset_version_id"] or row["asset_path"] != row["path"]:
            return "size_intent_asset_superseded"
        try:
            observation = json.loads(row["observation_json"])
        except (TypeError, ValueError):
            return "size_intent_asset_invalid"
        if (
            not isinstance(observation, dict)
            or observation.get("path") != row["path"]
            or observation.get("sha256") != row["strm_sha256"]
        ):
            return "size_intent_asset_changed"
        return None

    def _active_size_job(self, root_id: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            """SELECT * FROM job_run WHERE kind='strm_video_size_maintain'
               AND target_type='asset_root' AND target_id=?
               AND state IN ('queued','running','waiting_user','waiting_resource','waiting_retry')
               ORDER BY priority,created_at,id LIMIT 1""",
            (root_id,),
        ).fetchone()
        return dict(row) if row else None

    def _merge_metadata(self, job: dict[str, Any], rows: list[dict[str, Any]], binding_version: int) -> None:
        metadata = _json(job["metadata_json"])
        frozen_binding = metadata.get("bindingVersion")
        if frozen_binding is not None and frozen_binding != binding_version:
            raise DeliverySizeIntentError("size_intent_job_binding_changed")
        if job["state"] not in {"queued", "waiting_retry"}:
            return
        raw_ids = metadata.get("deliverySizeIntentIds", [])
        raw_refs = metadata.get("selectedRefs", [])
        if not isinstance(raw_ids, list) or not isinstance(raw_refs, list):
            raise DeliverySizeIntentError("size_intent_job_metadata_invalid")
        ids = {value for value in raw_ids if isinstance(value, str)}
        refs = {value for value in raw_refs if isinstance(value, str)}
        if len(ids) != len(raw_ids) or len(refs) != len(raw_refs):
            raise DeliverySizeIntentError("size_intent_job_metadata_invalid")
        ids.update(row["id"] for row in rows)
        refs.update(row["path"] for row in rows)
        metadata.update(
            deliverySizeIntentIds=sorted(ids),
            selectedRefs=sorted(refs),
        )
        self.conn.execute(
            "UPDATE job_run SET metadata_json=?,updated_at=? WHERE id=? AND state IN ('queued','waiting_retry')",
            (json.dumps(metadata, ensure_ascii=False), self._stamp(), job["id"]),
        )

    def enqueue_due(self, now: datetime | None = None, *, limit: int = 1000) -> dict[str, int]:
        """Group pending intents by root without touching media or provider state."""
        with self.conn:
            recovered = self._recover_terminal_claims(now=now)
        rows = self._pending_rows(limit)
        groups: dict[str, list[dict[str, Any]]] = {}
        failed = 0
        disabled = 0
        for row in rows:
            error = self._eligible(row)
            if error:
                with self.conn:
                    changed = self.conn.execute(
                        """UPDATE video_size_collection_intent
                           SET state='failed',last_error=?,updated_at=?
                           WHERE id=? AND state='pending'""",
                        (error, self._stamp(now), row["id"]),
                    )
                failed += changed.rowcount
                continue
            if row["root_health"] != "healthy":
                with self.conn:
                    self._set_error([row["id"]], "size_intent_root_not_healthy", now=now)
                continue
            groups.setdefault(row["root_id"], []).append(row)

        queued = 0
        claimed = 0
        for root_id, pending in groups.items():
            with write_transaction(self.conn):
                policy = self.conn.execute(
                    "SELECT enabled, auto_publish FROM video_size_schedule WHERE root_id=?", (root_id,),
                ).fetchone()
                job = self._active_size_job(root_id)
                manual = job is not None and job["source"] == "manual"
                if not policy or not policy["enabled"] or (not policy["auto_publish"] and not manual):
                    disabled += len(pending)
                    self._set_error([row["id"] for row in pending], "size_maintenance_disabled", now=now)
                    continue
                if job is None:
                    result = self.execution.jobs.enqueue(
                        module="system",
                        kind="strm_video_size_maintain",
                        title="维护原视频大小",
                        source="delivery",
                        target_type="asset_root",
                        target_id=root_id,
                        mode="maintain",
                        priority=65,
                        metadata={
                            "automatic": True,
                            "deliverySizeIntentIds": sorted(row["id"] for row in pending),
                            "selectedRefs": sorted(row["path"] for row in pending),
                        },
                        progress_total=4,
                        progress_unit="阶段",
                        commit=False,
                    )
                    job = result["job"]
                    queued += int(not result["deduplicated"])
                try:
                    self._merge_metadata(job, pending, int(pending[0]["current_binding_version"]))
                except DeliverySizeIntentError as exc:
                    self._set_error([row["id"] for row in pending], str(exc), now=now)
                    continue
                stamp = self._stamp(now)
                for row in pending:
                    changed = self.conn.execute(
                        """UPDATE video_size_collection_intent
                           SET state='running',job_id=?,last_error=NULL,updated_at=?
                           WHERE id=? AND state='pending'""",
                        (job["id"], stamp, row["id"]),
                    )
                    claimed += changed.rowcount
        return {
            "pending": len(rows),
            "claimed": claimed,
            "queued": queued,
            "scan_requests": 0,
            "disabled": disabled,
            "failed": failed,
            "recovered": recovered,
        }

    def reconcile_confirmed(
        self,
        job_id: str,
        generation: str,
        bundle_sha256: str,
        pointer_sha256: str,
        report: dict[str, Any],
        *,
        now: datetime | None = None,
    ) -> dict[str, int]:
        """Atomically confirm intents inside the worker's ACK transaction."""
        if not self.conn.in_transaction:
            raise RuntimeError("size_intent_transaction_required")
        publication = self.conn.execute(
            """SELECT * FROM video_size_publication WHERE job_id=? AND generation=?
               AND bundle_sha256=? AND pointer_sha256=? AND state='confirmed'
               AND confirmed_at IS NOT NULL""",
            (job_id, generation, bundle_sha256, pointer_sha256),
        ).fetchone()
        if publication is None:
            raise DeliverySizeIntentError("size_intent_publication_not_confirmed")
        if (
            not isinstance(report, dict)
            or report.get("root_id") != publication["root_id"]
            or report.get("binding_version") is None
            or report.get("job_id") != job_id
            or not isinstance(report.get("entries"), list)
            or not isinstance(report.get("entry_times"), dict)
        ):
            raise DeliverySizeIntentError("size_intent_report_context_invalid")
        entries: dict[str, dict[str, Any]] = {}
        for value in report["entries"]:
            if not isinstance(value, dict) or not isinstance(value.get("ref"), str):
                raise DeliverySizeIntentError("size_intent_report_invalid")
            ref = value["ref"]
            if ref in entries:
                raise DeliverySizeIntentError("size_intent_report_invalid")
            entries[ref] = value
        intents = self.conn.execute(
            """SELECT i.*,r.binding_version AS receipt_binding_version,
                      r.asset_version_id AS receipt_asset_version_id,
                      r.path AS receipt_path,r.expected_sha256 AS receipt_sha256,
                      root.binding_version AS current_binding_version,
                      a.current_version_id,a.path AS asset_path,v.observation_json
               FROM video_size_collection_intent i
               JOIN asset_delivery_receipt r ON r.id=i.source_receipt_id
               JOIN asset_root root ON root.id=i.root_id
               JOIN asset_version v ON v.id=i.asset_version_id
               JOIN media_asset a ON a.id=v.asset_id
               WHERE i.job_id=? AND i.state='running'""",
            (job_id,),
        ).fetchall()
        completed = failed = retried = 0
        stamp = self._stamp(now)
        for raw in intents:
            row = dict(raw)
            error = self._eligible(row)
            if error or row["root_id"] != publication["root_id"] or row["current_binding_version"] != report["binding_version"]:
                self.conn.execute(
                    """UPDATE video_size_collection_intent
                       SET state='failed',last_error=?,updated_at=? WHERE id=? AND state='running'""",
                    (error or "size_intent_root_binding_changed", stamp, row["id"]),
                )
                failed += 1
                continue
            entry = entries.get(row["path"])
            timing = report["entry_times"].get(row["path"])
            try:
                observed_at = datetime.fromisoformat(timing["observed_at"])
                intent_created_at = datetime.fromisoformat(row["created_at"])
                evidence_is_new_enough = (
                    observed_at.tzinfo is not None
                    and intent_created_at.tzinfo is not None
                    and observed_at >= intent_created_at
                )
            except (KeyError, TypeError, ValueError):
                evidence_is_new_enough = False
            if (
                entry is None
                or entry.get("strm_sha256") != row["strm_sha256"]
                or not evidence_is_new_enough
            ):
                self.conn.execute(
                    """UPDATE video_size_collection_intent
                       SET state='pending',job_id=NULL,last_error=?,updated_at=?
                       WHERE id=? AND state='running'""",
                    ("size_intent_evidence_not_confirmed", stamp, row["id"]),
                )
                retried += 1
                continue
            self.conn.execute(
                """UPDATE video_size_collection_intent
                   SET state='completed',last_error=NULL,updated_at=?
                   WHERE id=? AND state='running' AND job_id=?""",
                (stamp, row["id"], job_id),
            )
            completed += 1
        return {"completed": completed, "failed": failed, "retried": retried}
