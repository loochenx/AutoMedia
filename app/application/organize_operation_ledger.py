"""Durable one-write fence for additive subscription organization."""

from __future__ import annotations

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

    def prepare(self, intent: dict[str, Any]) -> None:
        self.fence()
        with write_transaction(self.conn):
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
                   VALUES(?,'subscription_fill',?,1,'executing',?,?,?)""",
                (self.id, self.task_id, "task/" + self.task_id, encode(intent), iso()),
            )

    def operation(self, action: str, cid: str, intent: dict[str, Any], *, observed: bool) -> None:
        self.fence()
        name = self.id + "/" + action
        request = encode(dict(cid=cid, intent=intent))
        with write_transaction(self.conn):
            plan = self.conn.execute(
                "SELECT * FROM organize_plan WHERE id=? AND intent='subscription_fill' AND owner=?",
                (self.id, self.task_id),
            ).fetchone()
            if plan is None:
                if observed:
                    return  # Legacy plan, already proved by fresh observations only.
                raise Pan115DirectoryError("旧整理计划缺少操作回执，不能重放云端写入；请核对原文件")
            if plan["plan_json"] != encode(intent) or plan["state"] not in ("executing", "complete"):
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
                "UPDATE organize_plan SET state='complete' WHERE id=? AND state='executing'", (self.id,),
            )
