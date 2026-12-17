"""Durable one-write fence shared by additive cloud organization flows."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable
from typing import Any

from app.application.organizer_evidence import encode
from app.pipeline_store import iso
from app.repositories import write_transaction
from app.services.pan115 import Pan115DirectoryError


class OrganizeOperationLedger:
    """Never replay a remote operation merely because the old path is still visible."""

    def __init__(self, conn: sqlite3.Connection, task_id: str, fence: Callable[[], None]):
        self.conn = conn
        self.task_id = task_id
        self.fence = fence
        self.id = "subscription/" + task_id
        self.kind = "subscription_fill"
        self.owner = task_id
        self.target = "task/" + task_id
        self.scope: str | None = None
        self.cloud_identity: tuple[str, str] | None = None

    @classmethod
    def for_file(cls, conn: sqlite3.Connection, drive_id: str, file_id: str, kind: str,
                 scope: dict[str, Any], fence: Callable[[], None]) -> OrganizeOperationLedger:
        if kind not in {"manual_import", "temp_organize"} or not drive_id or not file_id:
            raise ValueError("文件整理授权不明确，请重新核对")
        key = hashlib.sha256(encode({"drive": drive_id, "file": file_id}).encode()).hexdigest()
        ledger = cls(conn, key, fence)
        ledger.id = ledger.target = "cloud-file/" + key
        ledger.kind = kind
        ledger.scope = encode({**scope, "drive": drive_id, "file": file_id})
        ledger.cloud_identity = drive_id, file_id
        return ledger

    def _payload(self, intent: dict[str, Any]) -> str:
        return encode(intent if self.scope is None else {"scope": self.scope, "intent": intent})

    def prepared(self) -> dict[str, Any] | None:
        previous = self.conn.execute("SELECT * FROM organize_plan WHERE id=?", (self.id,)).fetchone()
        if previous is None:
            return None
        if previous["intent"] != self.kind or previous["owner"] != self.owner:
            raise ValueError("文件已有另一项整理计划，请重新核对")
        value = json.loads(previous["plan_json"])
        if self.scope is None:
            return value
        if value.get("scope") != self.scope:
            raise ValueError("整理范围和原授权已变化，请重新核对")
        intent = value.get("intent")
        if not isinstance(intent, dict):
            raise ValueError("整理计划不完整，请重新核对")
        return intent

    def _check_file_owner(self) -> None:
        if self.cloud_identity is None:
            return
        drive_id, file_id = self.cloud_identity
        if self.conn.execute(
            """SELECT 1 FROM pipeline_task WHERE cloud_drive_id=?
                   AND COALESCE(transferred_cloud_file_id,cloud_file_id)=?
                   AND state NOT IN ('cancelled','completed','adopted')
               UNION ALL SELECT 1 FROM cloud_file f JOIN cloud_file_reference r ON r.file_id=f.id
                   WHERE f.drive_id=? AND f.fid=? AND r.active=1
               UNION ALL SELECT 1 FROM asset_delivery_receipt WHERE drive_id=? AND cloud_file_id=?
               LIMIT 1""",
            (drive_id, file_id, drive_id, file_id, drive_id, file_id),
        ).fetchone():
            raise ValueError("文件已有任务或入库引用，不能接管其整理，请重新核对")

    def prepare(self, intent: dict[str, Any]) -> None:
        self.fence()
        with write_transaction(self.conn):
            self._check_file_owner()
            if self.prepared() is not None:
                raise ValueError("文件已有整理计划，请重新核对")
            if self.scope is None:
                current = self.conn.execute(
                    """UPDATE pipeline_task SET organizer_intent_json=?,updated_at=?
                       WHERE id=? AND state='organizing' AND delivery_hold_reason IS NULL
                         AND organizer_intent_json IS NULL""",
                    (encode(intent), iso(), self.task_id),
                )
                if current.rowcount != 1:
                    raise ValueError("整理计划已变化，请重新核对")
            self.conn.execute(
                """INSERT INTO organize_plan
                   (id,intent,owner,version,state,target,plan_json,created_at)
                   VALUES(?,?,?,1,'executing',?,?,?)""",
                (self.id, self.kind, self.owner, self.target, self._payload(intent), iso()),
            )

    def prepare_return(self, intent: dict[str, Any]) -> dict[str, Any]:
        self.prepare(intent)
        return intent

    def operation(self, action: str, cid: str, intent: dict[str, Any], *, observed: bool) -> None:
        self.fence()
        name = self.id + "/" + action
        request = encode(dict(cid=cid, intent=intent))
        with write_transaction(self.conn):
            plan = self.conn.execute(
                "SELECT * FROM organize_plan WHERE id=? AND intent=? AND owner=?",
                (self.id, self.kind, self.owner),
            ).fetchone()
            if plan is None:
                if observed:
                    return  # Legacy plan, already proved by fresh observations only.
                raise Pan115DirectoryError("旧整理计划缺少操作回执，不能重放云端写入；请核对原文件")
            if plan["plan_json"] != self._payload(intent) or plan["state"] not in ("executing", "ready_delivery", "complete"):
                raise ValueError("整理计划已变化，请重新核对")
            existing = self.conn.execute("SELECT * FROM cloud_operation WHERE id=?", (name,)).fetchone()
            if existing is not None and (
                existing["plan_id"] != self.id or existing["action"] != action
                or existing["request_json"] != request
            ):
                raise ValueError("原整理操作绑定的目录或文件已变化")
            if observed:
                if existing is not None:
                    self.conn.execute("UPDATE cloud_operation SET state='verified' WHERE id=?", (name,))
                return
            self._check_file_owner()
            if existing is not None or plan["state"] != "executing":
                raise Pan115DirectoryError("原整理请求待核对，未重复发起云端写入")
            self.conn.execute(
                """INSERT INTO cloud_operation VALUES(?,?,?,'submitting',?,?)""",
                (name, self.id, action, request, iso()),
            )

    def complete(self) -> None:
        self.fence()
        with write_transaction(self.conn):
            if self.conn.execute(
                "SELECT 1 FROM cloud_operation WHERE plan_id=? AND state!='verified' LIMIT 1",
                (self.id,),
            ).fetchone():
                raise Pan115DirectoryError("原整理请求未核验，未继续交付")
            self.conn.execute(
                "UPDATE organize_plan SET state=? WHERE id=? AND state='executing'",
                ("ready_delivery" if self.kind == "temp_organize" else "complete", self.id),
            )
