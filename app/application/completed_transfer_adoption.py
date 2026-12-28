"""Adopt an already indexed original file, without another cloud mutation."""

from collections.abc import Callable
import hashlib
import json
from pathlib import Path, PurePosixPath
import sqlite3
from app.application.acquisition import physical_root
import threading
from urllib.parse import parse_qs, urlsplit

from app.application.transfer_evidence import FileReviewNotSubmitted
from app.application.pipeline_delivery_context import FrozenDeliveryContext, FrozenDeliveryContextV2, read_delivery_key
from app.config import AppPaths
from app.contracts.strm import verify_redirect_signature
from app.domain import TaskState
from app.file_work import filesystem_work
from app.pipeline_store import PipelineStore, iso
from app.services.filesystem_catalog.binding import verify_binding
from app.services.filesystem_catalog.query import CatalogQuery
from app.services.filesystem_catalog.reader import CatalogReadError, RootReader
from app.services.filesystem_catalog.scanner import FilesystemScanner
from app.services.filesystem_catalog.store import CatalogStore

Snapshot = tuple[dict, dict, FrozenDeliveryContext]


class CompletedTransferAdoption:
    def __init__(
        self,
        store: PipelineStore,
        state: Callable[[str, str], Snapshot],
        source_proof: Callable[[dict], dict],
    ):
        self.store, self.conn, self.state, self.source_proof = (
            store,
            store.conn,
            state,
            source_proof,
        )

    def candidate(
        self, task: dict, context: FrozenDeliveryContext, *, conn: sqlite3.Connection | None = None
    ) -> dict | None:
        if isinstance(context, FrozenDeliveryContextV2):
            return None  # This read model matches legacy coordinates only.
        own = conn if conn is not None else self.conn
        root = CatalogStore(own).root(context.root_id)
        current = CatalogQuery(own).root(context.root_id, include_local_changes=False)
        if (
            current["inventory_state"] != "current"
            or current["health"] != "healthy"
            or root["path"] != context.local_root
            or root["binding_version"] != context.binding_version
        ):
            return None
        scan = own.execute(
            "SELECT base_change_seq FROM asset_scan WHERE id=?", (root["published_scan_id"],)
        ).fetchone()
        if scan is None or scan["base_change_seq"] != root["change_seq"]:
            return None
        rows = own.execute(
            """SELECT a.*,v.observation_json FROM media_asset a
            JOIN asset_version v ON v.id=a.current_version_id
            WHERE a.root_id=? AND a.state='present' AND a.last_seen_scan_id=?
            AND json_extract(v.observation_json,'$.status')='verified'
            AND json_extract(v.observation_json,'$.ownership')='managed'
            AND json_extract(v.observation_json,'$.identity.tmdb_id')=?
            AND json_extract(v.observation_json,'$.identity.kind')=?
            AND COALESCE(json_extract(v.observation_json,'$.identity.season'),0)=?
            AND COALESCE(json_extract(v.observation_json,'$.identity.episode'),0)=?
            LIMIT 2""",
            (
                root["id"],
                root["published_scan_id"],
                task["tmdb_id"],
                task["media_kind"],
                task["season"],
                task["episode"],
            ),
        ).fetchall()
        if len(rows) != 1:
            return None
        asset = dict(rows[0])
        observation = json.loads(asset["observation_json"])
        return {
            "task_id": task["id"],
            "root_id": root["id"],
            "scan_id": root["published_scan_id"],
            "asset_id": asset["id"],
            "asset_version_id": asset["current_version_id"],
            "path": asset["path"],
            "sha256": observation["sha256"],
            "binding_version": root["binding_version"],
            "change_seq": root["change_seq"],
            "root": root,
        }

    def _already(
        self,
        task_id: str,
        file_id: str,
        task_version: str,
        transfer_version: str,
        asset_id: str,
        asset_version_id: str,
    ) -> dict | None:
        row = self.conn.execute(
            """SELECT r.task_version,r.transfer_version,r.file_id,r.transfer_id,
            a.asset_id,a.asset_version_id FROM completed_transfer_recovery r
            JOIN local_adoption_receipt a ON a.task_id=r.task_id WHERE r.task_id=?""",
            (task_id,),
        ).fetchone()
        if row is None or tuple(
            row[key]
            for key in (
                "file_id",
                "task_version",
                "transfer_version",
                "asset_id",
                "asset_version_id",
            )
        ) != (file_id, task_version, transfer_version, asset_id, asset_version_id):
            return None
        task = self.store.get_task(task_id)
        return (
            task
            if task["state"] == "adopted" and task.get("transfer_job_id") == row["transfer_id"]
            else None
        )

    async def adopt(
        self,
        task_id: str,
        file_id: str,
        *,
        task_version: str,
        transfer_version: str,
        asset_id: str,
        asset_version_id: str,
    ) -> dict:
        already = self._already(
            task_id, file_id, task_version, transfer_version, asset_id, asset_version_id
        )
        if already is not None:
            return already
        task, transfer, context = frozen = self.state(task_id, file_id)
        if task["updated_at"] != task_version or transfer["updated_at"] != transfer_version:
            raise FileReviewNotSubmitted("任务或原转存已变化，请重新核对")
        if any(
            task.get(key)
            for key in ("delivery_intent_id", "delivery_receipt_id", "organizer_intent_json")
        ):
            raise ValueError("任务已经进入交付，请按原交付过程恢复")
        matches = [
            item for item in transfer.get("discovered_files") or [] if item.get("id") == file_id
        ]
        if len(matches) != 1:
            raise ValueError("原文件不在唯一转存清单中")
        source = self.source_proof(matches[0])
        if not source["path"].startswith(physical_root(self.conn,transfer).rstrip("/") + "/"):
            raise ValueError("原文件不在冻结转存目录中")
        candidate = self.candidate(task, context)
        if candidate is None or (candidate["asset_id"], candidate["asset_version_id"]) != (
            asset_id,
            asset_version_id,
        ):
            raise ValueError("已有资产或完整扫描证据已变化，请重新扫描核对")

        def checkpoint() -> None:
            latest, latest_transfer, latest_context = self.state(task_id, file_id)
            if (
                latest["updated_at"] != task_version
                or latest_transfer["updated_at"] != transfer_version
                or latest_context != context
                or [
                    item
                    for item in latest_transfer.get("discovered_files") or []
                    if item.get("id") == file_id
                ]
                != matches
                or latest.get("_recovery_reservation_version")
                != task.get("_recovery_reservation_version")
            ):
                raise ValueError("核对期间任务、预留或冻结配置已变化")

        def inspect(own: sqlite3.Connection, stop: threading.Event) -> None:
            own.execute("BEGIN")
            try:
                if self.candidate(task, context, conn=own) != candidate:
                    raise ValueError("已有资产已变化，请重新核对")
                key = read_delivery_key(AppPaths.STRM_KEY)
                if hashlib.sha256(key).hexdigest() != context.signing_key_sha256:
                    raise ValueError("签名密钥已变化")
                observed = FilesystemScanner(
                    Path(context.local_root), signing_key=key, cancel_check=stop.is_set
                ).observe_file(candidate["path"], binding=candidate["root"])
                identity = observed.identity
                if (
                    observed.status != "verified"
                    or observed.ownership != "managed"
                    or observed.sha256 != candidate["sha256"]
                    or identity is None
                    or (
                        identity.kind,
                        identity.tmdb_id,
                        identity.season or 0,
                        identity.episode or 0,
                    )
                    != (task["media_kind"], task["tmdb_id"], task["season"], task["episode"])
                ):
                    raise ValueError("已有文件内容、签名或媒体身份已变化")
                with RootReader(Path(context.local_root), cancel_check=stop.is_set) as reader:
                    verify_binding(reader, candidate["root"])
                    read = reader.read(candidate["path"], 65536)
                if hashlib.sha256(read.data).hexdigest() != candidate["sha256"]:
                    raise ValueError("已有文件在核对期间变化")
                value = urlsplit(read.data.decode("utf-8-sig").strip())
                query = parse_qs(value.query)
                if any(
                    len(query.get(name, [])) != 1 for name in ("path", "pickcode", "driveId", "sig")
                ):
                    raise ValueError("已有文件的原始来源不明确")
                cloud_path, pickcode, drive, signature = (
                    query[name][0] for name in ("path", "pickcode", "driveId", "sig")
                )
                if (
                    pickcode != source["pickcode"]
                    or drive != context.drive_id
                    or str(PurePosixPath(cloud_path)) != cloud_path
                    or ".." in PurePosixPath(cloud_path).parts
                    or not cloud_path.startswith(context.cloud_root.rstrip("/") + "/")
                    or not verify_redirect_signature(cloud_path, pickcode, drive, signature, key)
                ):
                    raise ValueError("已有文件不属于本次已完成转存")
                if stop.is_set():
                    raise CatalogReadError("scan_cancelled")
            finally:
                own.rollback()

        await filesystem_work(self.conn, checkpoint, inspect)
        if self.conn.in_transaction:
            raise RuntimeError("completed_transfer_adoption_requires_idle_connection")
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            already = self._already(
                task_id, file_id, task_version, transfer_version, asset_id, asset_version_id
            )
            if already is not None:
                return already
            checkpoint()
            if self.candidate(frozen[0], context) != candidate:
                raise ValueError("核对期间资产版本、目录绑定或扫描代次已变化")
            if self.conn.execute(
                "SELECT 1 FROM completed_transfer_recovery WHERE drive_id=? AND file_id=? AND task_id<>?",
                (context.drive_id, file_id, task_id),
            ).fetchone():
                raise ValueError("原文件已用于其他任务的恢复，请核对媒体身份")
            self.conn.execute(
                """INSERT INTO completed_transfer_recovery
                (task_id,task_version,transfer_id,transfer_version,drive_id,file_id,source_json,created_at)
                VALUES (?,?,?,?,?,?,?,?)""",
                (
                    task_id,
                    task_version,
                    transfer["id"],
                    transfer_version,
                    context.drive_id,
                    file_id,
                    json.dumps(source, sort_keys=True),
                    iso(),
                ),
            )
            self.conn.execute(
                """INSERT INTO local_adoption_receipt
                (task_id,root_id,scan_id,asset_id,asset_version_id,path,sha256,binding_version,change_seq,verified_at)
                VALUES (:task_id,:root_id,:scan_id,:asset_id,:asset_version_id,:path,:sha256,:binding_version,:change_seq,:verified_at)""",
                {**candidate, "verified_at": iso()},
            )
            return self.store.transition(
                task_id,
                TaskState.ADOPTED,
                "reconcile",
                "已核验原转存对应的本地资产并收编；保留原转存历史，未执行新的转存或交付",
                commit=False,
            )
