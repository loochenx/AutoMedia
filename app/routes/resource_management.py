"""Resource evidence and independent, versioned upgrade decisions."""

from __future__ import annotations
from base64 import urlsafe_b64decode, urlsafe_b64encode
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import PurePosixPath
import sqlite3
from typing import Any, Literal
from uuid import uuid4

import httpx
from fastapi import APIRouter, HTTPException, Query, Path
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.application import acquisition, recycle_review, historical_assets, upgrades, replacement, upgrade_acquisition, upgrade_track_probe
from app.application.upgrade_history import CheckReceipt, RunPage, history as upgrade_history
from app.application.transfer_recovery import verify_source
from app.contracts.manual_wash import (
    WashWorkspace, WashWorkspaceRequest, WashPreviewRequest, WashPreview,
    WashConsent, WashBatchReceipt, WashBatchPage, WashCancel, WashCancelReceipt, WashScope,
    WashCatalogSources, WashManifestRequest, WashManifestResult,
    WashDecision, WashDecisionCommand, WashDecisionReceipt, WashUndoPreview,
)
from app.application import manual_wash_batches as wash_batches, manual_wash_followups as followups
from app.application.manual_wash import workspace as wash_workspace
from app.file_work import read_snapshot, filesystem_work
from app.job_center.decision_inbox import UPGRADE_REVIEWS, DecisionPage, decision_page
from app.repositories import write_transaction
from app.services.filesystem_catalog.query import CatalogQuery


class Command(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operationId: str = Field(min_length=8, max_length=100)
    version: int = Field(ge=0)


class ResourceReview(BaseModel):
    id: str
    run_id: str | None
    reason: str
    path: str | None
    category: Literal["version_choice", "ownership", "media_spec", "original_request", "file_selection", "identity_conflict"]


class UpgradeReview(ResourceReview):
    item_id: str


class StoragePage(BaseModel):
    items: list[dict[str, Any]]
    total: int


class RecycleAccepted(BaseModel):
    id: str
    version: int


class RecycleOperationReceipt(BaseModel):
    entry: dict[str, Any]
    result: RecycleAccepted | None


class ReviewPage(BaseModel):
    items: list[UpgradeReview]
    total: int
    nextCursor: str | None
    asOf: str



def review_cursor(root: str, sort_at: str, identifier: str) -> str:
    return urlsafe_b64encode(json.dumps([root, sort_at, identifier]).encode()).decode().rstrip("=")


def decode_review_cursor(root: str, cursor: str) -> tuple[str, str]:
    try:
        bound_root, sort_at, identifier = json.loads(urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        if bound_root != root or not isinstance(sort_at, str) or not isinstance(identifier, str):
            raise ValueError
        if not sort_at or not identifier or len(sort_at) > 100 or len(identifier) > 240:
            raise ValueError
        return sort_at, identifier
    except (ValueError, TypeError):
        raise HTTPException(400, "待办游标无效，请重新打开列表") from None


class AcquisitionPreview(BaseModel):
    model_config = ConfigDict(extra="forbid")
    resourceId: str = Field(min_length=1, max_length=100)


class AcquisitionTicket(BaseModel):
    previewId: str
    expiresAt: str
    name: str
    size: int


class AcquisitionAccepted(BaseModel):
    id: str
    state: Literal["authorized"]


class AcquisitionGroup(BaseModel):
    id: str
    title: str
    count: int


class AcquisitionGroupRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    groupId: str = Field(min_length=64,max_length=64)


class AcquisitionGroupFile(BaseModel):
    itemId: str
    name: str
    size: int


class AcquisitionGroupTicket(BaseModel):
    previewId: str
    expiresAt: str
    items: list[AcquisitionGroupFile]


class AcquisitionConsent(Command):
    previewId: str = Field(min_length=36, max_length=36)
    confirm: Literal[True]


class TrackInspection(Command):
    candidateFileId: str | None = Field(default=None,max_length=100)


class TrackInspectionAccepted(BaseModel):
    jobId: str
    deduplicated: bool


class RuleCommand(Command):
    policy: upgrades.Policy
    enabled: bool = False


class Selection(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: str
    versionId: str
    fileId: str
    confirmOwned: bool = False


class Confirmation(Command):
    items: list[Selection] = Field(min_length=1, max_length=1000)


class Preview(Command):
    policy: upgrades.Policy
    assets: list[str] = Field(default_factory=list, max_length=1000)
    scopeMode: Literal["all", "season", "selected"] | None = None

    @model_validator(mode="after")
    def check_explicit_scope(self):
        if self.scopeMode is None:
            if "scopeMode" in self.model_fields_set:
                raise ValueError("范围模式不能为 null")
            return self  # Legacy clients distinguish only a nonempty asset list.
        if self.scopeMode == "selected":
            if not self.assets or any(not asset for asset in self.assets) or len(set(self.assets)) != len(self.assets):
                raise ValueError("指定范围内请选择不重复的资产")
        elif self.assets or (self.policy.season is not None) != (self.scopeMode == "season"):
            raise ValueError("范围模式与所选季集不一致")
        return self


class HistoryBinding(Command):
    versionId: str = Field(min_length=1, max_length=128)
    ownership: Literal["user", "system"]
    confirm: Literal[True]


def previous_result(conn, cmd, digest):
    previous = conn.execute(
        "SELECT * FROM resource_command WHERE id=?", (cmd.operationId,)
    ).fetchone()
    if previous:
        if previous["digest"] != digest:
            raise HTTPException(409, "操作标识已使用")
        return json.loads(previous["response"])
    return None


def command_digest(scope, cmd):
    # Preserve the exact v6.0.1 digest for commands already accepted from old clients.
    exclude = {"scopeMode"} if isinstance(cmd, Preview) and cmd.scopeMode is None else None
    return sha256((scope + cmd.model_dump_json(exclude=exclude)).encode()).hexdigest()


def execute(conn, scope, cmd, action):
    digest = command_digest(scope, cmd)
    try:
        with write_transaction(conn):
            previous = previous_result(conn, cmd, digest)
            if previous is not None:
                return previous
            result = action()
            conn.execute(
                "INSERT INTO resource_command VALUES(?,?,?,?)",
                (cmd.operationId, digest, json.dumps(result), acquisition.stamp()),
            )
            return result
    except (sqlite3.IntegrityError, ValueError):
        raise HTTPException(409, "范围重复或版本已变化，请刷新") from None


def one(conn, sql, *args):
    row = conn.execute(sql, args).fetchone()
    if not row:
        raise HTTPException(404, "记录不存在")
    return dict(row)


def rows(conn, sql, *args):
    return [dict(row) for row in conn.execute(sql, args)]


FILES = "SELECT id,transfer_id,path,original_path,size,ownership,state,observed_at FROM cloud_file"
TRANSFERS = """SELECT j.id,j.transfer_type,j.state,j.updated_at,j.failure_code,coalesce(b.path,j.target_dir) AS path,
   (SELECT count(*) FROM cloud_file f WHERE f.transfer_id=j.id) AS files,
   (SELECT count(*) FROM transfer_job_task t WHERE t.transfer_job_id=j.id) AS tasks,
   (SELECT sum(CASE WHEN k.n>0 THEN k.n ELSE 1 END) FROM
      (SELECT count(m.item_id) AS n FROM upgrade_acquisition a
       LEFT JOIN upgrade_acquisition_member m ON m.acquisition_id=a.id
       WHERE a.transfer_id=j.id GROUP BY a.id) k) AS candidate_requests
   FROM transfer_job j LEFT JOIN transfer_target_binding b ON b.transfer_id=j.id"""


def create_router(services: Any) -> APIRouter:
    router = APIRouter()

    def db():
        return services.api_pipeline.conn

    def root():
        return services.api_pipeline.config.inventory.get("rootId") or ""

    @router.get("/storage/resources", response_model=StoragePage)
    async def storage_resources(
        view: Literal["files", "transfers", "recycle"],
        query: str = Query(default="", max_length=128),
        entry: str = Query(default="", max_length=128),
        state: str = Query(default="", max_length=40),
        offset: int = Query(default=0, ge=0, le=100000),
        limit: int = Query(default=50, ge=1, le=100),
    ):
        conn = db()
        params: tuple = ()
        # Resolve reference counts only for visible rows, not every matched
        # file while counting/sorting. Keep totals and evidence in one read.
        extra = ""
        if view == "files":
            extra = """, (SELECT count(*) FROM cloud_file_reference ref
                WHERE ref.file_id=item.id AND ref.active=1) AS references_count"""
            base = """
                SELECT f.id,f.transfer_id,f.path,f.original_path,f.size,f.ownership,f.state,f.observed_at AS sort_at
                FROM cloud_file f
            """
        elif view == "transfers":
            base = f"SELECT source.*,source.updated_at AS sort_at FROM ({TRANSFERS}) source"
            # Look up names and delivery receipts only for the visible page. A completed
            # acquisition is not evidence of a completed episode delivery.
            related = " FROM transfer_job_task l JOIN pipeline_task t ON t.id=l.task_id WHERE l.transfer_job_id=item.id"
            extra = (", (SELECT CASE WHEN count(DISTINCT t.tmdb_id)=1 AND count(DISTINCT t.media_kind)=1"
                     " THEN min(t.title) END" + related + ") AS work_title"
                     ", (SELECT CASE WHEN count(*)=1 THEN min(t.season) END" + related + ") AS single_season"
                     ", (SELECT CASE WHEN count(*)=1 THEN min(t.episode) END" + related + ") AS single_episode"
                     ", (SELECT count(*) FROM asset_delivery_receipt r WHERE r.transfer_job_id=item.id) AS delivered")
        else:
            base = recycle_review.ROWS
            params = (root(),)
        groups = {"needs_decision": ("review","uncertain"), "finished": ("kept","restored","recycled")}
        accepted_states = groups.get(state,(state,)) if view == "recycle" else (state,)
        state_slots = ",".join("?" for _ in accepted_states)
        page = rows(
            conn, f"""WITH available AS ({base}), filtered AS (
                SELECT * FROM available WHERE (?='' OR id=?) AND (?='' OR state IN ({state_slots}))
                  AND (?='' OR instr(lower(COALESCE(path,'')),lower(?))>0)
            ) SELECT counted.total,item.*{extra} FROM (SELECT count(*) AS total FROM filtered) counted
              LEFT JOIN (SELECT * FROM filtered ORDER BY sort_at DESC,id DESC LIMIT ? OFFSET ?) item ON 1=1
              ORDER BY item.sort_at DESC,item.id DESC""",
            *params, entry, entry, state, *accepted_states, query, query, limit, offset,
        )
        items = [item for item in page if item["id"] is not None]
        if view == "recycle":
            items = [recycle_review.public(item) for item in items]
        return {"items": items, "total": page[0]["total"]}

    @router.get("/transfers")
    async def transfers(offset: int = 0):
        return rows(
            db(), TRANSFERS + " ORDER BY j.updated_at DESC,j.id LIMIT 100 OFFSET ?", max(0, offset)
        )

    @router.get("/transfers/{key}")
    async def transfer(key: str):
        with CatalogQuery(db()).snapshot():
            info = one(db(), TRANSFERS + " WHERE j.id=?", key)
            # Deduce a single work/episode only from the complete linked task
            # set. The display list below is capped and may contain multiple works.
            info.update(one(db(), """SELECT
                CASE WHEN count(DISTINCT t.tmdb_id)=1 AND count(DISTINCT t.media_kind)=1
                    THEN min(t.title) END AS work_title,
                CASE WHEN count(*)=1 THEN min(t.season) END AS single_season,
                CASE WHEN count(*)=1 THEN min(t.episode) END AS single_episode
                FROM transfer_job_task l JOIN pipeline_task t ON t.id=l.task_id
                WHERE l.transfer_job_id=?""", key))
            info["items"] = rows(db(), FILES + " WHERE transfer_id=? ORDER BY path,id LIMIT 200", key)
            info["linked"] = rows(
                db(),
                """SELECT t.id,t.state,t.season,t.episode,t.failure_code,receipt.id AS delivery_receipt_id
                 FROM pipeline_task t JOIN transfer_job_task l ON l.task_id=t.id
                 LEFT JOIN asset_delivery_receipt receipt ON receipt.id=t.delivery_receipt_id
                   AND receipt.task_id=t.id AND receipt.transfer_job_id=l.transfer_job_id
                 WHERE l.transfer_job_id=? ORDER BY t.season,t.episode,t.id LIMIT 200""",
                key,
            )
            info["upgradeMembers"] = rows(
                db(),
                """WITH members AS (
                    SELECT a.id AS acquisition_id,i.id AS item_id,i.run_id,i.asset_id,
                           m.cloud_file_id,m.outcome,a.state
                    FROM upgrade_acquisition a
                    JOIN upgrade_acquisition_member m ON m.acquisition_id=a.id
                    JOIN upgrade_item i ON i.id=m.item_id WHERE a.transfer_id=?
                    UNION ALL
                    SELECT a.id,i.id,i.run_id,i.asset_id,
                           (SELECT CASE WHEN count(*)=1 THEN MIN(id) END FROM cloud_file
                            WHERE transfer_id=a.transfer_id),
                           CASE a.state WHEN 'candidate' THEN 'candidate'
                           WHEN 'blocked' THEN 'review' ELSE 'waiting' END,a.state
                    FROM upgrade_acquisition a JOIN upgrade_item i ON i.id=a.item_id
                    WHERE a.transfer_id=? AND NOT EXISTS (
                        SELECT 1 FROM upgrade_acquisition_member WHERE acquisition_id=a.id)
                ), receipts AS (
                    SELECT i.file_id,MAX(r.id) AS receipt_id FROM upgrade_receipt r
                    JOIN upgrade_item i ON i.id=r.item_id
                    JOIN cloud_file f ON f.id=i.file_id AND f.transfer_id=?
                    GROUP BY i.file_id
                )
                SELECT m.item_id,m.run_id,a.path AS asset_path,f.path AS file_path,m.state,
                       CASE WHEN m.outcome='review' THEN 'review'
                            WHEN m.outcome='candidate' AND f.id IS NOT NULL THEN 'candidate'
                            ELSE 'waiting' END AS outcome,receipts.receipt_id
                FROM members m JOIN media_asset a ON a.id=m.asset_id
                LEFT JOIN cloud_file f ON f.id=m.cloud_file_id
                LEFT JOIN receipts ON receipts.file_id=f.id
                ORDER BY a.path,m.item_id LIMIT 200""",
                key, key, key,
            )
            linked, members = info["linked"], info["upgradeMembers"]
            subscription_delivered = db().execute(
                "SELECT count(*) FROM asset_delivery_receipt WHERE transfer_job_id=?", (key,),
            ).fetchone()[0]
            info["summary"] = dict(
                files=info["files"], subscriptionRequests=info["tasks"],
                subscriptionDelivered=subscription_delivered,
                upgradeRequests=info["candidate_requests"] or 0,
                upgradeCandidates=sum(m["outcome"] == "candidate" and not m["receipt_id"] for m in members),
                upgradeReview=sum(m["outcome"] == "review" for m in members),
                upgradeDelivered=sum(bool(m["receipt_id"]) for m in members),
                truncated=(info["files"]>len(info["items"]) or info["tasks"]>len(linked)
                           or (info["candidate_requests"] or 0)>len(members)),
            )
        return info

    @router.post("/transfers/{key}/recheck")
    async def recheck(key: str):
        one(db(), "SELECT id FROM transfer_job WHERE id=?", key)
        engine = services.api_pipeline
        item = engine.store.get_transfer(key)
        binding = (
            db()
            .execute("SELECT * FROM transfer_target_binding WHERE transfer_id=?", (key,))
            .fetchone()
        )
        try:
            _, client = engine.drive(item["drive_id"])
            state, files, due = await acquisition.observe(
                client,
                item,
                binding
                or {
                    "path": item["target_dir"],
                    "cid": item["provider_target_cid"],
                    "expected_json": "[]",
                },
            )
        except (ValueError, RuntimeError, OSError):
            raise HTTPException(409, "暂时无法核对原请求") from None
        if due:
            # Record only a scheduling hint from the original request sample.
            with write_transaction(db()):
                acquisition.preserve_provider_deadline(db(), item, due)
        return {"state": state, "count": len(files)}

    @router.get("/cloud-files")
    async def files(offset: int = 0):
        return rows(
            db(), FILES + " ORDER BY observed_at DESC,id LIMIT 100 OFFSET ?", max(0, offset)
        )

    @router.get("/cloud-files/{key}")
    async def file(key: str):
        info = one(db(), FILES + " WHERE id=?", key)
        info["references"] = rows(
            db(), "SELECT kind,owner,active FROM cloud_file_reference WHERE file_id=?", key
        )
        info["history"] = rows(
            db(),
            "SELECT path,observed_at FROM cloud_file_observation WHERE file_id=? ORDER BY id DESC LIMIT 100",
            key,
        )
        return info

    @router.post("/cloud-files/{key}/verify")
    async def verify(key: str):
        item = one(db(), "SELECT * FROM cloud_file WHERE id=?", key)
        proof = dict(
            id=item["fid"],
            name=PurePosixPath(item["path"]).name,
            path=item["path"],
            size=item["size"],
            pickcode=item["pickcode"],
        )
        try:
            _, client = services.api_pipeline.drive(item["drive_id"])
            await verify_source(client, proof)
        except (ValueError, RuntimeError, OSError):
            raise HTTPException(409, "无法核验文件，请检查原目录和文件身份") from None
        with write_transaction(db()):
            now = acquisition.stamp()
            if (
                not db()
                .execute(
                    "UPDATE cloud_file SET observed_at=? WHERE id=? AND observed_at=? AND state=?",
                    (now, key, item["observed_at"], item["state"]),
                )
                .rowcount
            ):
                raise HTTPException(409, "文件已变化")
            db().execute(
                "INSERT INTO cloud_file_observation(file_id,path,evidence_json,observed_at) VALUES(?,?,?,?)",
                (key, item["path"], json.dumps(proof), now),
            )
        return {"state": "verified"}

    @router.post("/wash/workspace", response_model=WashWorkspace)
    async def manual_wash_workspace(cmd: WashWorkspaceRequest):
        config, path, _ = wash_context()
        try:
            return await read_snapshot(db(), lambda conn: wash_workspace(conn, cmd, config, path))
        except ValueError as exc:
            if str(exc) == "所选资源已变化，请重新选择":
                raise HTTPException(409, "所选资源已变化，请重新选择") from None
            raise

    def wash_context():
        engine = services.api_pipeline
        from app.application.manual_wash_acquisition import context
        return (*context(engine), getattr(engine, "manual_wash_worker_ready", False) is True)

    def wash_http_error(exc):
        if isinstance(exc, wash_batches.WashMissing):
            return HTTPException(404, "暂未找到本次换版记录")
        return HTTPException(409, "方案、授权或版本已变化，请重新核对")

    @router.post("/wash/catalog-sources", response_model=WashCatalogSources)
    async def wash_catalog_sources(cmd: WashWorkspaceRequest):
        from app.application.manual_wash_discovery import catalog
        cfg,folder,ready = wash_context()
        try:
            return await read_snapshot(db(),lambda conn: catalog(conn,cfg,folder,cmd,ready)[0])
        except (ValueError, RuntimeError, OSError):
            raise HTTPException(409,"未能核对当前媒体库") from None

    @router.post("/wash/source-manifest", response_model=WashManifestResult)
    async def wash_source_manifest(cmd: WashManifestRequest):
        from app.application.manual_wash_discovery import inspect_one, SourceCheckNotStarted
        try:
            return await inspect_one(services.api_pipeline,cmd)
        except SourceCheckNotStarted:
            raise HTTPException(409,"本次核实未发起，请重新查看资源") from None
        except (ValueError, RuntimeError, OSError, httpx.HTTPError, sqlite3.IntegrityError):
            raise HTTPException(409,"清单未核实或账号需等待，未提交获取") from None

    @router.post("/wash/preview", response_model=WashPreview)
    async def preview_wash(cmd: WashPreviewRequest):
        cfg, folder, ready = wash_context()
        try:
            return await read_snapshot(db(), lambda conn: wash_batches.prepare(conn, cmd, cfg, folder, ready))
        except (ValueError, sqlite3.IntegrityError):
            raise HTTPException(409, "方案已变化，请重新预览") from None

    @router.post("/wash/batches", response_model=WashBatchReceipt, status_code=202)
    async def confirm_wash(cmd: WashConsent):
        cfg, folder, ready = wash_context()
        try:
            return await filesystem_work(db(), lambda: None,
                lambda conn, _stop: wash_batches.authorize(conn, cmd, cfg, folder, ready))
        except (ValueError, wash_batches.WashMissing, sqlite3.IntegrityError) as exc:
            raise wash_http_error(exc) from None

    @router.get("/wash/batches/operations/{operation_id}", response_model=WashBatchReceipt)
    async def wash_operation(operation_id: str = Path(min_length=8,max_length=100)):
        cfg, _, _ = wash_context()
        try:
            return await read_snapshot(db(), lambda conn: wash_batches.by_operation(conn, cfg, operation_id))
        except (wash_batches.WashMissing, ValueError) as exc:
            raise wash_http_error(exc) from None

    @router.get("/wash/batches", response_model=WashBatchPage)
    async def wash_history(kind: Literal["movie","tv"] | None = None, tmdbId: int | None = Query(default=None,gt=0),
                           scope: WashScope | None = None, season: int | None = Query(default=None,ge=0),
                           limit: int = Query(default=30,ge=1,le=100)):
        cfg, _, _ = wash_context()
        try:
            return await read_snapshot(db(), lambda conn: wash_batches.history(conn,cfg,kind,tmdbId,scope,season,limit))
        except ValueError as exc:
            raise wash_http_error(exc) from None

    @router.get("/wash/batches/{key}", response_model=WashBatchReceipt)
    async def wash_batch(key: str = Path(min_length=1,max_length=100)):
        cfg, _, _ = wash_context()
        try:
            return await read_snapshot(db(), lambda conn: wash_batches.get(conn,cfg,key))
        except (wash_batches.WashMissing, ValueError) as exc:
            raise wash_http_error(exc) from None

    @router.post("/wash/batches/{key}/cancel", response_model=WashBatchReceipt)
    async def cancel_wash(cmd: WashCancel, key: str = Path(min_length=1,max_length=100)):
        cfg, _, _ = wash_context()
        try:
            return await filesystem_work(db(), lambda: None,
                lambda conn, _stop: wash_batches.cancel(conn,cfg,key,cmd))
        except (wash_batches.WashMissing, ValueError, sqlite3.IntegrityError) as exc:
            raise wash_http_error(exc) from None

    @router.get("/wash/batches/{key}/cancel-operations/{operation_id}", response_model=WashCancelReceipt)
    async def wash_cancel_operation(key: str = Path(min_length=1,max_length=100),
                                    operation_id: str = Path(min_length=8,max_length=100)):
        cfg,_,_=wash_context()
        try:
            return await read_snapshot(db(),lambda conn:wash_batches.cancel_operation(conn,cfg,key,operation_id))
        except (wash_batches.WashMissing,ValueError) as exc:
            raise wash_http_error(exc) from None

    @router.get("/wash/batches/{key}/decisions/{member}", response_model=WashDecision)
    async def wash_decision(key: str, member: str):
        cfg,folder,ready=wash_context()
        try:
            return await read_snapshot(db(), lambda conn: followups.decision(conn,cfg,folder,key,member,ready))
        except (ValueError,wash_batches.WashMissing) as exc:
            raise wash_http_error(exc) from None

    @router.post("/wash/batches/{key}/decisions/{member}", response_model=WashDecisionReceipt)
    async def confirm_wash_decision(key: str, member: str, cmd: WashDecisionCommand):
        cfg,folder,ready=wash_context()
        try:
            return await filesystem_work(db(),lambda:None,
                lambda conn,_stop:followups.confirm_decision(conn,cfg,folder,key,member,cmd,ready))
        except (ValueError,wash_batches.WashMissing,sqlite3.IntegrityError) as exc:
            raise wash_http_error(exc) from None

    @router.get("/wash/batches/{key}/decisions/{member}/operations/{operation_id}", response_model=WashDecisionReceipt)
    async def wash_decision_operation(key: str, member: str, operation_id: str):
        cfg,_,_=wash_context()
        try:
            return await read_snapshot(db(),lambda conn:followups.review_receipt(conn,cfg,key,member,operation_id))
        except (ValueError,wash_batches.WashMissing) as exc:
            raise wash_http_error(exc) from None

    @router.post("/wash/batches/{key}/undo-preview", response_model=WashUndoPreview)
    async def preview_wash_undo(key: str):
        cfg,folder,ready=wash_context()
        try:
            return await read_snapshot(db(),lambda conn:followups.undo_preview(conn,cfg,folder,key,ready))
        except (ValueError,wash_batches.WashMissing) as exc:
            raise wash_http_error(exc) from None

    @router.post("/wash/batches/{key}/undo", response_model=WashBatchReceipt,status_code=202)
    async def confirm_wash_undo(key: str,cmd:WashConsent):
        cfg,folder,ready=wash_context()
        try:
            return await filesystem_work(db(),lambda:None,
                lambda conn,_stop:followups.authorize_undo(conn,cfg,folder,key,cmd,ready))
        except (ValueError,wash_batches.WashMissing,sqlite3.IntegrityError) as exc:
            raise wash_http_error(exc) from None

    @router.get("/upgrade-assets")
    async def inventory():
        result = []
        receipts = {row[0] for row in db().execute(
            "SELECT asset_version_id FROM asset_delivery_receipt WHERE root_id=?", (root(),)
        )}
        for record in upgrades.assets(db(), root()):
            identity = json.loads(record["observation_json"]).get("identity")
            if identity and identity.get("tmdb_id"):
                result.append(
                    dict(
                        id=record["id"],
                        path=record["path"],
                        versionId=record["current_version_id"],
                        bindingVersion=services.api_pipeline.config.inventory.get("bindingVersion"),
                        hasReceipt=record["current_version_id"] in receipts,
                        identity=identity,
                        ownership=record["ownership"] or "unknown",
                        specs=upgrades.specs(record["original_path"] or record["path"]),
                    )
                )
        return result

    @router.post("/upgrade-assets/{key}/bind")
    async def bind_history(key: str, cmd: HistoryBinding):
        engine = services.api_pipeline
        scope = f"{root()}/bind/{key}"
        previous = previous_result(db(), cmd, sha256((scope + cmd.model_dump_json()).encode()).hexdigest())
        if previous is not None:
            return previous
        try:
            inspected = await historical_assets.inspect(engine, key, cmd)
            return execute(db(), scope, cmd, lambda: historical_assets.bind(engine, key, cmd, inspected))
        except (ValueError, RuntimeError, OSError, KeyError, TypeError, httpx.HTTPError):
            raise HTTPException(409, "无法确认历史文件，请核对库存、原始回执和云端文件") from None

    @router.get("/upgrade-capabilities")
    async def upgrade_capabilities():
        import os
        from app.application.automatic_upgrade_budget import require_enabled

        can_acquire = True
        try:
            require_enabled()
        except ValueError:
            can_acquire = False
        return {
            "automaticAcquisition": can_acquire,
            "automaticReplacement": (
                replacement.enabled()
                and os.getenv("AUTOMEDIA_ENABLE_AUTO_REPLACE") == "1"
                and os.getenv("AUTOMEDIA_PAUSE_UPGRADES") != "1"
            ),
        }

    @router.get("/upgrade-rules")
    async def rules():
        records = rows(
            db(),
            "SELECT * FROM upgrade_rule WHERE root_id=? AND deleted_at IS NULL ORDER BY scope",
            root(),
        )
        for rule in records:
            rule["policy"] = json.loads(rule.pop("policy_json"))
        return records

    def change_rule(key, cmd, mode):
        conn = db()
        rid = root()

        def change():
            now = acquisition.stamp()
            if not rid:
                raise HTTPException(409, "请先绑定媒体库")
            if mode != "create":
                rule = one(
                    conn,
                    "SELECT * FROM upgrade_rule WHERE id=? AND root_id=? AND deleted_at IS NULL",
                    key,
                    rid,
                )
                if rule["version"] != cmd.version:
                    raise HTTPException(409, "规则版本已变化")
                if mode == "check":
                    if not rule["enabled"]:
                        raise HTTPException(409, "规则已暂停")
                    conn.execute("UPDATE upgrade_rule SET next_at=? WHERE id=?", (now, key))
                    conn.execute(
                        "INSERT INTO upgrade_rule_check(id,rule_id,rule_version,requested_at) VALUES(?,?,?,?)",
                        (cmd.operationId, key, cmd.version, now),
                    )
                    return {"id": key, "version": cmd.version, "checkId": cmd.operationId}
                conn.execute(
                    "UPDATE upgrade_run SET state='cancelled',version=version+1 WHERE rule_id=? AND state='preview'",
                    (key,),
                )
                if mode == "delete":
                    conn.execute(
                        "UPDATE upgrade_rule SET enabled=0,deleted_at=?,version=version+1 WHERE id=?",
                        (now, key),
                    )
                    return {"id": key, "version": cmd.version + 1}
            elif cmd.version:
                raise HTTPException(409, "新规则版本无效")
            policy = cmd.policy
            if not (
                policy.resolution or policy.dynamic or policy.depth or policy.audio or policy.codec
            ):
                raise HTTPException(422, "请指定目标规格")
            identifier = key or str(uuid4())
            if mode == "create":
                conn.execute(
                    "INSERT INTO upgrade_rule VALUES(?,?,?,1,?,?,?,0,NULL)",
                    (identifier, rid, policy.scope(), cmd.enabled, policy.model_dump_json(), now),
                )
            else:
                conn.execute(
                    """UPDATE upgrade_rule SET scope=?,enabled=?,policy_json=?,next_at=?,misses=0,version=version+1 WHERE id=?""",
                    (policy.scope(), cmd.enabled, policy.model_dump_json(), now, identifier),
                )
            return {"id": identifier, "version": cmd.version + 1}

        return execute(conn, f"{rid}/rules/{key}/{mode}", cmd, change)

    @router.post("/upgrade-rules")
    async def create(cmd: RuleCommand):
        return change_rule("", cmd, "create")

    @router.patch("/upgrade-rules/{key}")
    async def edit(key: str, cmd: RuleCommand):
        return change_rule(key, cmd, "edit")

    @router.delete("/upgrade-rules/{key}")
    async def stop(key: str, cmd: Command):
        return change_rule(key, cmd, "delete")

    @router.post("/upgrade-rules/{key}/check", status_code=202)
    async def schedule(key: str, cmd: Command):
        return change_rule(key, cmd, "check")

    @router.get("/upgrade-rules/{key}/checks/{check_id}", response_model=CheckReceipt)
    async def rule_check(key: str, check_id: str):
        return one(db(), """SELECT c.run_id AS runId,c.execution_run_id AS executionRunId,
            CASE WHEN c.checked_at IS NOT NULL THEN 'checked'
                 WHEN u.version!=c.rule_version OR u.enabled=0 OR u.deleted_at IS NOT NULL THEN 'superseded'
                 ELSE 'scheduled' END AS state
            FROM upgrade_rule_check c JOIN upgrade_rule u ON u.id=c.rule_id
            WHERE u.root_id=? AND u.id=? AND c.id=?""", root(), key, check_id)

    @router.post("/upgrade-runs")
    async def preview(cmd: Preview):
        rid = root()
        if cmd.version or not rid:
            raise HTTPException(409, "请检查媒体库绑定和版本")
        return execute(
            db(),
            rid + "/runs",
            cmd,
            lambda: {"id": upgrades.plan(db(), rid, cmd.policy, cmd.assets), "version": 1},
        )

    @router.get("/upgrade-runs")
    async def runs():
        return rows(
            db(),
            """SELECT r.id,r.rule_id,r.state,r.version,r.created_at,count(i.id) AS items
            FROM upgrade_run r LEFT JOIN upgrade_item i ON i.run_id=r.id
            WHERE r.root_id=? GROUP BY r.id ORDER BY r.created_at DESC,r.id DESC LIMIT 100""",
            root(),
        )

    @router.get("/upgrade-runs/page", response_model=RunPage)
    async def run_history(
        ruleId: str | None = Query(default=None, max_length=100),
        state: str | None = Query(default=None, max_length=40),
        edge: str | None = Query(default=None, max_length=100),
        newer: bool = False, limit: int = Query(default=30, ge=1, le=100),
    ):
        return upgrade_history(db(), root(), ruleId, state, edge, newer, limit)

    @router.get("/upgrade-runs/{key}")
    async def run(key: str):
        record = one(db(), "SELECT * FROM upgrade_run WHERE id=? AND root_id=?", key, root())
        record["writesEnabled"] = replacement.enabled()
        record["acquisitionEnabled"] = upgrade_acquisition.enabled()
        record["trackInspectionEnabled"] = upgrade_track_probe.enabled()
        from app.application.upgrade_catalog_search import review as catalog_review
        if record["rule_id"]:
            record["catalogReview"] = catalog_review(db(), root(), key)
        record["policy"] = json.loads(record.pop("policy_json"))
        record["items"] = rows(
            db(),
            """SELECT i.*,a.path,a.current_version_id!=i.version_id AS stale,
            f.path AS candidate,f.size,p.version AS cancellablePlanVersion
            FROM upgrade_item i JOIN media_asset a ON a.id=i.asset_id
            LEFT JOIN cloud_file f ON f.id=i.file_id
            LEFT JOIN organize_plan p ON p.id=i.id AND p.state='authorized'
              AND p.intent IN ('manual_upgrade','automatic_upgrade')
            WHERE i.run_id=? ORDER BY a.path""",
            key,
        )
        receipts = rows(db(), """SELECT i.id AS item,rc.committed_at AS committedAt,
                rc.new_version=a.current_version_id AS isCurrent,rc.new_version AS newVersion,
                e.state AS oldFileState,e.due_at AS protectedUntil,cf.ownership AS oldOwnership
            FROM upgrade_item i JOIN media_asset a ON a.id=i.asset_id AND a.root_id=?
            JOIN upgrade_receipt rc ON rc.item_id=i.id
            LEFT JOIN recycle_entry e ON e.receipt_id=rc.id
            LEFT JOIN cloud_file cf ON cf.id=e.file_id WHERE i.run_id=? ORDER BY e.id""", root(), key)
        # Historical data may have several protected files. Never infer a deadline for personal files.
        by_item: dict[str, list[dict]] = {}
        for receipt in receipts:
            by_item.setdefault(receipt.pop("item"), []).append(receipt)
        for item in record["items"]:
            item["deliveries"] = by_item.get(item["id"], [])
            item["current"], item["options"] = upgrades.preview_options(db(), item["id"])
            item["acquisitions"] = rows(
                db(),
                """SELECT a.id,
                          CASE WHEN m.outcome='review' OR (a.state='blocked' AND t.state='completed')
                               THEN 'review' ELSE a.state END AS state,
                          a.created_at,a.updated_at
                   FROM upgrade_acquisition a JOIN transfer_job t ON t.id=a.transfer_id
                   LEFT JOIN upgrade_acquisition_member m
                        ON m.acquisition_id=a.id AND m.item_id=?
                   WHERE a.item_id=? OR m.item_id IS NOT NULL ORDER BY a.created_at DESC LIMIT 8""",
                item["id"],item["id"],
            )
        return record

    @router.get("/upgrade-runs/{key}/items/{item_id}/catalog-candidates")
    async def catalog_candidates(key: str, item_id: str):
        with CatalogQuery(db()).snapshot():
            try:
                return {"items": upgrades.catalog_candidates(db(), key, item_id, root())}
            except ValueError:
                raise HTTPException(409, "资产或计划已变化，请重新预览") from None

    @router.post("/upgrade-runs/{key}/items/{item_id}/acquisition-preview", response_model=AcquisitionTicket)
    async def prepare_acquisition(key: str, item_id: str, cmd: AcquisitionPreview):
        engine = services.api_pipeline
        try:
            if not upgrade_acquisition.enabled():
                raise ValueError("获取未开启")
            scope, _ = upgrade_acquisition._current(db(), root(), key, item_id, cmd.resourceId)
            _, client = engine.drive(scope["drive_id"])
            return await upgrade_acquisition.prepare(
                db(), root(), key, item_id, cmd.resourceId, scope["drive_id"], client,
            )
        except (ValueError, RuntimeError, OSError, httpx.HTTPError):
            raise HTTPException(409, "无法核实作品编号、账号或分享文件，未提交获取") from None

    @router.post(
        "/upgrade-runs/{key}/items/{item_id}/acquisition-confirm", status_code=202,
        response_model=AcquisitionAccepted,
    )
    async def confirm_acquisition(key: str, item_id: str, cmd: AcquisitionConsent):
        def action():
            target = (
                getattr(services.api_pipeline.config, "tempDir", None),
                getattr(services.api_pipeline.config, "targetDir", None),
            )
            identifier = upgrade_acquisition.authorize_prepared(
                db(), root(), key, item_id, cmd.previewId, cmd.version,
                upgrade_acquisition.isolated_temp_root(*target),
            )
            return {"id": identifier, "state": "authorized"}

        return execute(db(), root() + "/acquisition/" + key + "/" + item_id, cmd, action)

    @router.get("/upgrade-runs/{key}/acquisition-operations/{operation_id}", response_model=AcquisitionAccepted)
    async def acquisition_receipt(
        key: str, operation_id: str,
        previewId: str = Query(min_length=36, max_length=36),
        version: int = Query(ge=0),
        itemId: str | None = Query(default=None, min_length=1, max_length=100),
    ):
        """Match the same immutable consent digest. A miss is never proof of rejection."""
        if not 8 <= len(operation_id) <= 100:
            raise HTTPException(404, "暂未找到本次授权回执")
        rid = root()
        cmd = AcquisitionConsent(operationId=operation_id, version=version, previewId=previewId, confirm=True)
        scope = f"{rid}/acquisition/{key}/{itemId}" if itemId is not None else f"{rid}/acquisition-group/{key}"
        row = db().execute(
            "SELECT response FROM resource_command WHERE id=? AND digest=?",
            (operation_id, sha256((scope + cmd.model_dump_json()).encode()).hexdigest()),
        ).fetchone()
        if not row:
            raise HTTPException(404, "暂未找到本次授权回执")
        return json.loads(row["response"])

    @router.get("/upgrade-runs/{key}/acquisition-groups", response_model=list[AcquisitionGroup])
    async def acquisition_groups(key: str):
        one(db(),"SELECT id FROM upgrade_run WHERE id=? AND root_id=?",key,root())
        if not upgrade_acquisition.enabled():
            return []
        return [dict(id=g["id"],title=g["title"],count=len(g["selections"]))
                for g in upgrade_acquisition.group_suggestions(db(),root(),key)]

    @router.post("/upgrade-runs/{key}/acquisition-group-preview", response_model=AcquisitionGroupTicket)
    async def preview_acquisition_group(key: str, cmd: AcquisitionGroupRequest):
        engine = services.api_pipeline
        try:
            if not upgrade_acquisition.enabled():
                raise ValueError("获取未开启")
            group = next((g for g in upgrade_acquisition.group_suggestions(db(),root(),key)
                          if g["id"]==cmd.groupId),None)
            if not group:
                raise ValueError("分享范围已变化")
            item,resource=group["selections"][0]
            scope,_=upgrade_acquisition._current(db(),root(),key,item,resource)
            _,client=engine.drive(scope["drive_id"])
            return await upgrade_acquisition.prepare_group(
                db(),root(),key,group["selections"],scope["drive_id"],client,
            )
        except (ValueError,RuntimeError,OSError,httpx.HTTPError):
            raise HTTPException(409,"无法确认同一分享中每集的唯一文件，未提交获取") from None

    @router.post("/upgrade-runs/{key}/acquisition-group-confirm", status_code=202, response_model=AcquisitionAccepted)
    async def confirm_acquisition_group(key: str, cmd: AcquisitionConsent):
        def action():
            config=services.api_pipeline.config
            target=upgrade_acquisition.isolated_temp_root(
                getattr(config,"tempDir",None),getattr(config,"targetDir",None),
            )
            identifier=upgrade_acquisition.authorize_group(db(),root(),key,cmd.previewId,cmd.version,target)
            return {"id":identifier,"state":"authorized"}

        return execute(db(),root()+"/acquisition-group/"+key,cmd,action)

    @router.post("/upgrade-runs/{key}/items/{item_id}/inspect-tracks",status_code=202,response_model=TrackInspectionAccepted)
    async def inspect_tracks(key: str,item_id: str,cmd: TrackInspection):
        return execute(db(),root()+"/track-inspection/"+key+"/"+item_id,cmd,lambda:
            upgrade_track_probe.enqueue(db(),root(),key,item_id,cmd.version,cmd.candidateFileId))

    @router.post("/upgrade-runs/{key}/cancel")
    async def cancel(key: str, cmd: Command):
        def action():
            if (
                not db()
                .execute(
                    """UPDATE upgrade_run SET state='cancelled',version=version+1
                WHERE id=? AND root_id=? AND version=? AND state='preview'""",
                    (key, root(), cmd.version),
                )
                .rowcount
            ):
                raise HTTPException(409, "计划已变化")
            return {"id": key, "version": cmd.version + 1}

        return execute(db(), root() + "/cancel/" + key, cmd, action)

    @router.get("/reviews/inbox", response_model=DecisionPage)
    async def decision_inbox(
        scope: Literal["all", "resources"] = "all",
        decisionId: str | None = Query(default=None, min_length=1, max_length=512),
        cursor: str | None = Query(default=None, max_length=768),
        limit: int = Query(default=40, ge=1, le=100),
    ):
        root_id = root()
        binding = json.dumps([root_id, scope])
        anchor = decode_review_cursor(binding, cursor) if cursor else None
        if decisionId is not None and cursor:
            raise HTTPException(400, "不能同时指定待办和分页位置")
        cfg,folder,ready=wash_context()
        def project(conn):
            try:
                wash_ids=followups.actionable_ids(conn,cfg,folder,ready)
            except (ValueError,sqlite3.OperationalError):
                wash_ids=[]
            return decision_page(conn,root_id,scope,limit,anchor,decision_id=decisionId,wash_ids=wash_ids)
        result = await read_snapshot(db(),project)
        for row in result["items"]:
            row["cursor"] = review_cursor(binding, row["updatedAt"], row["id"])
        if result["nextCursor"]:
            result["nextCursor"] = review_cursor(binding, *result["nextCursor"])
        return result

    @router.get("/reviews/page", response_model=ReviewPage)
    async def paged_reviews(
        cursor: str | None = Query(default=None, max_length=512),
        limit: int = Query(default=50, ge=1, le=100),
    ):
        conn = db()
        root_id = root()
        selected = f"WITH review_rows AS ({UPGRADE_REVIEWS}) "
        where = "WHERE (sort_at,id) < (?,?)" if cursor else ""
        args = decode_review_cursor(root_id, cursor) if cursor else ()
        # Count by the same scope, not by page length. The outer LEFT JOIN
        # preserves the count even when a concurrent decision emptied this page.
        result = rows(
            conn,
            selected + f"""SELECT counted.total, page.* FROM (SELECT COUNT(*) AS total FROM review_rows) counted
                LEFT JOIN (SELECT * FROM review_rows {where} ORDER BY sort_at DESC,id DESC LIMIT ?) page ON 1=1
                ORDER BY page.sort_at DESC,page.id DESC""",
            root_id, *args, limit + 1,
        )
        items = [row for row in result if row["id"] is not None]
        page = items[:limit]
        next_cursor = review_cursor(root_id, page[-1]["sort_at"], page[-1]["id"]) if len(items) > limit else None
        return {
            "items": page, "total": result[0]["total"], "nextCursor": next_cursor,
            "asOf": datetime.now(timezone.utc).isoformat(),
        }

    @router.get("/reviews", response_model=list[ResourceReview])
    async def reviews(scope: Literal["all", "upgrade"] = "all"):
        # Dry view only: a sleeping external request is not a human decision.
        conn = db()
        root_id = root()
        result = rows(
            conn,
            UPGRADE_REVIEWS + " ORDER BY sort_at DESC,id DESC LIMIT 200",
            root_id,
        )
        if scope == "all" and len(result) < 200:
            result.extend(rows(conn,
                """SELECT t.id,NULL AS run_id,t.failure_code AS reason,t.title AS path,
                          CASE WHEN t.failure_code='provider_unconfirmed' THEN 'original_request'
                               WHEN t.failure_code='file_target_conflict' THEN 'identity_conflict'
                               ELSE 'file_selection' END AS category
                   FROM pipeline_task t JOIN subscription s ON s.id=t.subscription_id
                   WHERE t.state='failed'
                     AND t.failure_code IN ('provider_unconfirmed','file_identity_unconfirmed',
                                            'file_target_conflict','file_not_matched')
                     AND NOT EXISTS(SELECT 1 FROM job_run j WHERE j.kind='episode_gap_review'
                         AND j.target_id=t.transfer_job_id AND j.state IN ('queued','running','waiting_retry'))
                   ORDER BY t.updated_at DESC,t.id LIMIT ?""", 200-len(result),
            ))
        return result

    @router.get("/recycle-entries")
    async def recycling():
        return rows(db(), f"""SELECT id,version,state,due_at,path,ownership FROM ({recycle_review.ROWS})
                       ORDER BY due_at,id LIMIT 200""", root())

    def recycle_entry(key):
        return recycle_review.public(one(db(), recycle_review.ROWS + " AND e.id=?", root(), key))

    # Before looking up a v6.0.1 receipt (keep/confirm used an unscoped digest),
    # check the root using the original receipt. Never grant new authority on replay.
    def recycle_scope(key, decision):
        return (root() + "/restore/" if decision == "restore" else "keep/" if decision == "keep" else "recycle/") + key

    @router.get("/recycle-entries/{key}/operations/{operation_id}", response_model=RecycleOperationReceipt)
    async def recycle_receipt(key: str, decision: Literal["keep","restore"],
                              operation_id: str = Path(min_length=8, max_length=100), version: int = Query(ge=0)):
        item = recycle_entry(key)
        cmd = Command(operationId=operation_id,version=version)
        result = previous_result(db(), cmd, command_digest(recycle_scope(key, decision), cmd))
        return {"entry": item, "result": result}

    @router.post("/recycle-entries/{key}/keep")
    async def keep(key: str, cmd: Command):
        recycle_entry(key)

        def action():
            if not recycle_entry(key)["canKeep"]:
                raise HTTPException(409, "文件已变化，请重新核对")
            if (
                not db()
                .execute(
                    """UPDATE recycle_entry SET state='kept',version=version+1
                WHERE id=? AND version=? AND state IN ('protected','review')
                  AND receipt_id IN (SELECT u.id FROM upgrade_receipt u
                    JOIN upgrade_item i ON i.id=u.item_id JOIN upgrade_run r ON r.id=i.run_id WHERE r.root_id=?)""",
                    (key, cmd.version, root()),
                )
                .rowcount
            ):
                raise HTTPException(409, "回收记录已变化")
            return {"id": key, "version": cmd.version + 1}

        return execute(db(), recycle_scope(key, "keep"), cmd, action)

    @router.post("/upgrade-runs/{key}/confirm", status_code=202)
    async def confirm(key: str, cmd: Confirmation):
        return execute(
            db(),
            root() + "/confirm/" + key,
            cmd,
            lambda: replacement.authorize(
                db(), key, cmd.version, [item.model_dump() for item in cmd.items], root()
            ),
        )

    @router.post("/recycle-entries/{key}/restore", status_code=202)
    async def restore(key: str, cmd: Command):
        recycle_entry(key)

        def action():
            if not recycle_entry(key)["canRestore"]:
                raise HTTPException(409, "旧版不可恢复，请重新核对文件和引用")
            return replacement.restore(db(), key, cmd.version, root())

        return execute(db(), recycle_scope(key, "restore"), cmd, action)

    @router.get("/organize-plans/{key}")
    async def detail(key: str):
        record = one(
            db(), "SELECT id,intent,state,version,created_at FROM organize_plan WHERE id=?", key
        )
        record["operations"] = rows(
            db(), "SELECT action,state,created_at FROM cloud_operation WHERE plan_id=?", key
        )
        return record

    @router.post("/organize-plans/{key}/confirm", status_code=202)
    async def resume(key: str, cmd: Command):
        def action():
            if (
                not replacement.enabled()
                or not db()
                .execute(
                    """UPDATE organize_plan SET state='executing',version=version+1
                  WHERE id=? AND version=? AND state='uncertain' AND intent IN ('manual_upgrade','recovery','automatic_upgrade')""",
                    (key, cmd.version),
                )
                .rowcount
            ):
                raise HTTPException(409, "计划或授权已变化")
            return {"id": key, "version": cmd.version + 1}

        return execute(db(), "resume/" + key, cmd, action)

    @router.post("/organize-plans/{key}/cancel")
    async def cancel_unused_plan(key: str, cmd: Command):
        return execute(db(), root()+"/organize-cancel/"+key, cmd,
                       lambda: replacement.cancel_unused(db(), key, cmd.version, root()))

    @router.post("/recycle-entries/{key}/confirm", status_code=202)
    async def confirm_recycle(key: str, cmd: Command):
        recycle_entry(key)

        def action():
            recycle_entry(key)
            from app.application import recycling

            if (
                not recycling.enabled()
                or not db()
                .execute(
                    """UPDATE recycle_entry SET state='authorized',version=version+1,
                due_at=? WHERE id=? AND version=? AND state='review' AND file_id IN
                (SELECT id FROM cloud_file WHERE ownership='user' AND state='protected')""",
                    (acquisition.stamp(), key, cmd.version),
                )
                .rowcount
            ):
                raise HTTPException(409, "回收授权或文件版本已变化")
            # Check the unchanged receipt and every active reference inside the
            # transaction. The worker still verifies everything again before I/O.
            try:
                recycling.eligible(db(), {"id": key, "version": cmd.version + 1}, datetime.now(timezone.utc))
            except (KeyError, TypeError, ValueError):
                raise HTTPException(409, "回收凭据、文件或引用已变化") from None
            return {"id": key, "version": cmd.version + 1}

        return execute(db(), recycle_scope(key, "confirm"), cmd, action)

    return router
