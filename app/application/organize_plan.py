"""Create-only authorization shared by import, subscription and temporary organization."""

from __future__ import annotations

from hashlib import sha256
import json
from datetime import datetime, timezone
from app.application.organizer_evidence import file_evidence
from app.repositories import write_transaction


class OrganizeGuard:
    def __init__(self, conn, drive, intent, owner):
        if intent not in {"manual_import", "subscription_fill", "temp_organize"}:
            raise ValueError("整理授权无效")
        self.conn, self.drive, self.intent, self.owner = conn, drive, intent, owner

    def prepare(self, source, task, naming, cid, rule):
        evidence = dict(
            drive=self.drive,
            source=file_evidence(source),
            destination=naming,
            cid=str(cid),
            rule=rule,
            identity=dict(
                kind=task["media_kind"],
                tmdb_id=task["tmdb_id"],
                season=task.get("season"),
                episode=task.get("episode"),
            ),
        )
        self.data = evidence
        self.key = (
            "organize/"
            + sha256(json.dumps([self.drive, source.id], sort_keys=True).encode()).hexdigest()
        )
        target = self.drive + "/" + json.dumps(evidence["identity"], sort_keys=True)
        encoded = json.dumps(evidence, sort_keys=True)
        with write_transaction(self.conn):
            row = self.conn.execute(
                "SELECT * FROM organize_plan WHERE id=?", (self.key,)
            ).fetchone()
            if row and (row["plan_json"] != encoded or row["intent"] != self.intent):
                raise ValueError("已有整理计划或文件证据变化，请重新核对")
            if not row:
                self.conn.execute(
                    "INSERT INTO organize_plan VALUES(?,?,?,1,'executing',?,?,?)",
                    (
                        self.key,
                        self.intent,
                        self.owner,
                        target,
                        encoded,
                        datetime.now(timezone.utc).isoformat(),
                    ),
                )
            self.check()

    def check(self):
        fid = self.data["source"]["id"]
        if self.conn.execute(
            """SELECT 1 FROM cloud_file f WHERE drive_id=? AND fid=? AND
            (state!='candidate' OR EXISTS(SELECT 1 FROM cloud_file_reference r WHERE r.file_id=f.id AND active=1))""",
            (self.drive, fid),
        ).fetchone():
            raise ValueError("云端文件已被其他操作引用")
        if self.conn.execute(
            """SELECT 1 FROM pipeline_task WHERE cloud_drive_id=? AND cloud_file_id=?
            AND id!=? AND state NOT IN ('completed','cancelled','failed')""",
            (self.drive, fid, self.owner),
        ).fetchone():
            raise ValueError("文件仍有其他任务在用")

    def before(self, action):
        with write_transaction(self.conn):
            self.check()
            if not self.conn.execute(
                """INSERT INTO cloud_operation VALUES(?,?,?,'submitting',?,?)
                    ON CONFLICT(id) DO NOTHING""",
                (
                    self.key + "/" + action,
                    self.key,
                    action,
                    json.dumps(self.data),
                    datetime.now(timezone.utc).isoformat(),
                ),
            ).rowcount:
                raise ValueError("原整理写入结果未确认，仅允许核对文件")

    async def finish(self, client):
        target = self.data["destination"]
        files = await client.list(target["targetFolder"], strict=True, fresh=True)
        source = self.data["source"]
        matches = [f for f in files if f.id == source["id"]]
        if (
            len(matches) != 1
            or matches[0].path != target["cloudPath"]
            or matches[0].pickcode != source["pickcode"]
            or (source["size"] and matches[0].size != source["size"])
        ):
            raise ValueError("整理结果待核验")
        with write_transaction(self.conn):
            self.conn.execute(
                "UPDATE cloud_operation SET state='verified' WHERE plan_id=?", (self.key,)
            )
            self.conn.execute(
                "UPDATE organize_plan SET state='completed',version=version+1 WHERE id=? AND state!='completed'",
                (self.key,),
            )
            cloud = self.conn.execute(
                "SELECT * FROM cloud_file WHERE drive_id=? AND fid=?", (self.drive, source["id"])
            ).fetchone()
            now = datetime.now(timezone.utc).isoformat()
            if cloud:
                if (cloud["size"], cloud["pickcode"]) != (matches[0].size, matches[0].pickcode):
                    raise ValueError("云端文件身份已变化")
                self.conn.execute(
                    "UPDATE cloud_file SET path=?,state='organized',observed_at=? WHERE id=?",
                    (matches[0].path, now, cloud["id"]),
                )
                self.conn.execute(
                    "INSERT INTO cloud_file_observation(file_id,path,evidence_json,observed_at) VALUES(?,?,?,?)",
                    (cloud["id"], matches[0].path, json.dumps(file_evidence(matches[0])), now),
                )
            elif self.intent != "subscription_fill" and matches[0].size > 0 and matches[0].pickcode:
                self.conn.execute(
                    "INSERT INTO cloud_file VALUES(?,?,?,NULL,?,?,?,?,'user','organized',?,?)",
                    (
                        self.key,
                        self.drive,
                        source["id"],
                        source["path"],
                        matches[0].path,
                        matches[0].size,
                        matches[0].pickcode,
                        json.dumps(self.data["identity"], sort_keys=True),
                        now,
                    ),
                )
                self.conn.execute(
                    "INSERT INTO cloud_file_observation(file_id,path,evidence_json,observed_at) VALUES(?,?,?,?)",
                    (self.key, source["path"], json.dumps(source), now),
                )
