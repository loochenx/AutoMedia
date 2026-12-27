"""Resumable, conservative manual Temp import. Cloud writes only follow a click."""

import hashlib
import hmac
import json
import re
import secrets
import uuid
from collections import defaultdict
from contextlib import nullcontext
from datetime import timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Callable, Awaitable
from dataclasses import dataclass

from app.job_center.capabilities import JobExecution
from app.services.tmdb import TMDBClient
from app.services.temp_import import TempPan115Client

from app.domain import normalize_title
from app.job_center.constants import _JobDeferred, _json
from app.pipeline_store import iso, utcnow
from app.repositories import CloudDriveRepo, write_transaction
from app.services.strm import signing_key
from app.services.organizer import AutoOrganizer, VIDEO_EXTENSIONS, is_movie_extra
from app.services.scraper import tmdb_id_from_folder
from app.services.season_alias import translate
from app.services.temp_import import (
    cloud_from_snapshot,
    cloud_snapshot,
    confident_movie_match,
    episode_hint,
    fingerprint,
    group_title,
    manual_root,
)


def _json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def _public_source(source: Dict[str, Any]) -> Dict[str, Any]:
    return {key: value for key, value in source.items() if key not in {"pickcode", "parentId"}}


@dataclass(frozen=True)
class TempImportRunDependencies:
    execution: JobExecution
    tmdb: Callable[[], TMDBClient | None]
    subscriptions: Callable[[], list[dict]]
    category: Callable[[dict], str]
    organize: Callable[..., Awaitable[dict]]
    applied_aliases: Callable[[int], dict]
    temp_drive: Callable[[], tuple[dict, TempPan115Client]]
    temp_claim: Callable[[str, list[dict]], dict | None]
    temp_dir_exists: Callable[[TempPan115Client, str], Awaitable[bool]]


class TempImportRun:
    SCAN_CHUNK = 25
    PLAN_CHUNK = 8
    AUTO_BATCH = 20

    def __init__(self, dependencies: TempImportRunDependencies):
        self.dependencies = dependencies
        self.conn = dependencies.execution.conn

    SCOPE_TTL_SECONDS = 300

    def _scope(self) -> dict:
        # Resolve the user's saved scope locally (no cloud request). Settings
        # publication and start both execute synchronously on the API event loop.
        raw = str(self.dependencies.execution.config().tempDir or "").strip()
        parts = raw.strip("/").split("/")
        if (not raw.startswith("/") or raw.startswith("//") or raw == "/"
                or any(part in {".", ".."} for part in parts)
                or "\\" in raw or "\x00" in raw or not any(parts)):
            raise ValueError("请先配置有效的 115 临时目录")
        normalized = "/" + "/".join(part for part in parts if part)
        drives = [drive for drive in CloudDriveRepo(self.conn).fetch_all() if drive["kind"] == "pan115"]
        drive = next((item for item in drives if item.get("is_default")), None) or (drives[0] if drives else None)
        if not drive:
            raise ValueError("请先配置 115 云盘")
        # Bind the account configuration without returning credentials or even
        # their raw digest; credential replacement requires a fresh confirmation.
        revision = self._sign("account", drive.get("configs", {}))
        return {"root": manual_root(normalized), "driveId": drive["id"],
                "accountRevision": revision}

    def bound_drive(self, scope: dict) -> tuple[dict, TempPan115Client]:
        drive, client = self.dependencies.temp_drive()
        if drive["id"] != scope["driveId"] or self._sign("account", drive.get("configs", {})) != scope["accountRevision"]:
            raise ValueError("入库账号已变化，请重新核对")
        return drive, client

    @staticmethod
    def _sign(purpose: str, value: Any) -> str:
        body = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return hmac.new(signing_key(), ("temp-import:" + purpose + ":" + body).encode(), hashlib.sha256).hexdigest()

    def _latest_run(self):
        # These scan jobs are retained, including hidden history. Admission
        # order, rather than wall-clock timestamps or UUID ordering, prevents
        # an older confirmation anchor from becoming current after clock skew.
        return self.conn.execute(
            "SELECT id,state,updated_at,metadata_json FROM job_run WHERE kind='temp_import_run' "
            "ORDER BY rowid DESC LIMIT 1"
        ).fetchone()

    def _scope_conflict(self, scope: dict, latest) -> str | None:
        if latest and latest["state"] in {"failed", "queued", "running", "waiting_retry", "waiting_user"}:
            metadata = _json(latest["metadata_json"])
            if (latest["state"] != "failed" or metadata.get("phase") != "done") and metadata.get("sourceScope") != scope:
                return str(latest["id"])
        return None

    def _confirmation_basis(self, scope: dict, latest) -> dict:
        conflict = self._scope_conflict(scope, latest)
        metadata = _json(latest["metadata_json"]) if latest else {}
        active = bool(latest and latest["state"] in {"queued", "running", "waiting_retry", "waiting_user"})
        if conflict and active:
            raise ValueError("另一入库范围仍有作业进行中，请等待完成")
        resume = bool(latest and not conflict and latest["state"] == "failed" and metadata.get("phase") != "done")
        accepted = metadata.get("sourceConfirmation")
        # Anchor each intention to the exact previous run/revision. Include the
        # last acceptance fingerprint so even a second failure of the same job
        # at an identical clock tick cannot resurrect an already used intent.
        return {"intent": "resume" if resume else "dedup" if active else "new",
                "target": latest["id"] if latest else None,
                "state": latest["state"] if latest else None,
                "revision": latest["updated_at"] if latest else None,
                "generation": accepted.get("fingerprint") if isinstance(accepted, dict) else None,
                "fresh": bool(conflict)}

    def _token(self, scope: dict, basis: dict, until: int, nonce: str) -> str:
        action = basis["intent"]
        return f"{until}.{nonce}.{action}." + self._sign("confirmation-v2", [scope, basis, until, nonce])

    def _check_token(self, token: str) -> tuple[int, str]:
        try:
            raw_until, nonce, action, signature = token.split(".")
            until = int(raw_until)
        except ValueError:
            raise ValueError("入库范围确认已失效，请重新核对") from None
        now = int(utcnow().timestamp())
        if (not token.isascii() or not now <= until <= now + self.SCOPE_TTL_SECONDS
                or not re.fullmatch(r"[0-9a-f]{16}", nonce)
                or action not in {"new", "resume", "dedup"}
                or not re.fullmatch(r"[0-9a-f]{64}", signature)):
            raise ValueError("入库范围确认已失效，请重新核对")
        return until, nonce

    def _receipt(self, job_id: str) -> Dict[str, Any]:
        return self.dependencies.execution.public({
            "job": self.dependencies.execution.jobs.get(job_id),
            "deduplicated": True,
        })

    async def preview_sources(self) -> Dict[str, Any]:
        scope = self._scope()
        # A preview is a snapshot of the user's intent at the time they asked
        # for the sample, not authority for a new generation that happens to
        # exist when the remote response finally comes back.
        basis = self._confirmation_basis(scope, self._latest_run())
        _, client = self.bound_drive(scope)
        try:
            sample = await client.directory_sample(scope["root"])
        except FileNotFoundError:
            sample = {"sampleFolders": 0, "sampleFiles": 0, "total": 0, "partial": False}
        # No open transaction spans the remote read. Reject a result if settings
        # or drive credentials changed while the listing response was in flight.
        current = self._scope()
        if current != scope:
            raise ValueError("入库范围或账号已变化，请重新核对")
        if self._confirmation_basis(current, self._latest_run()) != basis:
            raise ValueError("入库作业状态已变化，请重新核对")
        resume = basis["intent"] == "resume"
        response = {"root": scope["root"], **sample, "startFresh": basis["fresh"], "resumeExisting": resume}
        if resume or basis["intent"] == "dedup" or sample["sampleFolders"] or sample["sampleFiles"]:
            until = int(utcnow().timestamp()) + self.SCOPE_TTL_SECONDS
            response["scopeToken"] = self._token(scope, basis, until, secrets.token_hex(8))
        return response

    def start(self, scope_token: str | None = None, *, start_fresh: bool = False) -> Dict[str, Any]:
        with write_transaction(self.conn):
            scope = self._scope()
            latest = self._latest_run()
            basis = self._confirmation_basis(scope, latest)
            confirmation = None
            if scope_token is not None:
                until, nonce = self._check_token(scope_token)
                # The accepted job retains its signed basis and one fingerprint
                # within the same transaction as enqueue/retry. Other previews
                # of that exact basis are the same intention, not a new scan,
                # even if a worker has already completed the accepted run.
                if latest:
                    metadata = _json(latest["metadata_json"])
                    record = metadata.get("sourceConfirmation")
                    prior = record.get("basis") if isinstance(record, dict) else None
                    if (metadata.get("sourceScope") == scope and isinstance(prior, dict)
                            and prior.get("intent") in {"new", "resume"}
                            and hmac.compare_digest(scope_token, self._token(scope, prior, until, nonce))):
                        if start_fresh != prior["fresh"]:
                            raise ValueError("入库确认方式已变化，请重新核对")
                        return self._receipt(latest["id"])
                if not hmac.compare_digest(scope_token, self._token(scope, basis, until, nonce)):
                    raise ValueError("入库范围、账号或作业状态已变化，请重新核对")
                if start_fresh != basis["fresh"]:
                    raise ValueError("原入库作业的目录或账号不同，请重新核对后选择新扫描")
                confirmation = {"basis": basis, "fingerprint": hashlib.sha256(scope_token.encode("ascii")).hexdigest()}
            elif basis["fresh"] or start_fresh:
                # Internal invocations keep the existing same-scope behavior,
                # but may not recover a different/unknown historical scope.
                raise ValueError("原入库作业的目录或账号不同，请重新核对后选择新扫描")

            if basis["intent"] == "dedup":
                return self._receipt(basis["target"])
            if basis["intent"] == "resume":
                job = self.dependencies.execution.jobs.retry(basis["target"])
                if confirmation:
                    metadata = _json(job["metadata_json"])
                    metadata["sourceConfirmation"] = confirmation
                    # Do not use update_metadata: it commits the outer
                    # transaction and changes the lease of a running job.
                    self.conn.execute("UPDATE job_run SET metadata_json=? WHERE id=?",
                                      (_json_text(metadata), job["id"]))
                return self._receipt(job["id"])
            metadata = {"phase": "scan", "sidecars": 0, "sourceScope": scope}
            if confirmation:
                metadata["sourceConfirmation"] = confirmation
            result = self.dependencies.execution.jobs.enqueue(
                module="system", kind="temp_import_run", title="人工视频入库",
                source="manual", target_type="cloud_temp_manual", target_id="all",
                priority=20, metadata=metadata,
                progress_unit="目录", indeterminate=True,
            )
            persisted = _json(result["job"]["metadata_json"]).get("sourceScope")
            if persisted != scope or result["deduplicated"]:
                raise ValueError("原入库作业的目录或账号不同，请重新核对")
            self.conn.execute(
                "INSERT OR IGNORE INTO temp_import_directory(run_id,path) VALUES(?,?)",
                (result["job"]["id"], scope["root"]),
            )
            return self.dependencies.execution.public(result)

    def require_scope(self, run_id: str, *, legacy_allowed: bool = False) -> dict:
        scope = _json(self.dependencies.execution.jobs.get(run_id)["metadata_json"]).get("sourceScope")
        # Existing historical groups retain their exact-file review workflow.
        # They have no new scope assertion to validate; unlike a scan they
        # already name the individual files. Never infer a scope for recovery.
        if scope is None and legacy_allowed:
            return {}
        current = self._scope()
        if scope != current:
            raise ValueError("原入库作业的目录或账号已变化，请重新核对")
        return current

    def latest(self) -> Dict[str, Any]:
        row = self._latest_run()
        return self.view(row["id"]) if row else {"runId": None}

    @staticmethod
    def _postprocess_failure_reason(error: object) -> str:
        detail = str(error or "元数据整理未完成")
        return f"元数据整理失败：{detail}"

    def _repair_postprocess_failures(self, run_id: str) -> None:
        """Expose failures saved by older apply jobs which predate group-level state."""
        rows = self.conn.execute(
            """SELECT group_id,metadata_json FROM temp_import_group
               WHERE run_id=? AND status IN ('imported','queued')""",
            (run_id,),
        ).fetchall()
        job_ids = [
            metadata["jobId"]
            for row in rows
            if isinstance((metadata := _json(row["metadata_json"])).get("jobId"), str)
            and metadata["jobId"]
        ]
        jobs_by_id = {
            job["id"]: job
            for job in (self.conn.execute(
                "SELECT id,state,metadata_json FROM job_run WHERE id IN ({})".format(
                    ",".join("?" for _ in job_ids) or "NULL"
                ),
                job_ids,
            ).fetchall() if job_ids else [])
        }
        repairs = []
        for row in rows:
            job_id = _json(row["metadata_json"]).get("jobId")
            job = jobs_by_id.get(job_id)
            if not job or job["state"] != "failed":
                continue
            apply_data = _json(job["metadata_json"])
            if (apply_data.get("postprocess") or {}).get(row["group_id"]) != "failed":
                continue
            error = (apply_data.get("postprocessErrors") or {}).get(row["group_id"])
            repairs.append((self._postprocess_failure_reason(error), run_id, row["group_id"]))
        if not repairs:
            return
        # A read may be reached while an API command owns the transaction. Join
        # it with a savepoint so repair visibility never publishes that command.
        savepoint = f"temp_import_postprocess_{uuid.uuid4().hex}"
        outer_transaction = self.conn.in_transaction
        if outer_transaction:
            self.conn.execute(f"SAVEPOINT {savepoint}")
        try:
            self.conn.executemany(
                """UPDATE temp_import_group SET status='failed',reason=?
                   WHERE run_id=? AND group_id=? AND status IN ('imported','queued')""",
                repairs,
            )
        except BaseException:
            if outer_transaction:
                self.conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                self.conn.execute(f"RELEASE SAVEPOINT {savepoint}")
            else:
                self.conn.rollback()
            raise
        if outer_transaction:
            self.conn.execute(f"RELEASE SAVEPOINT {savepoint}")
        else:
            self.conn.commit()

    def view(self, run_id: str) -> Dict[str, Any]:
        job = self.dependencies.execution.jobs.get(run_id)
        if job["kind"] != "temp_import_run":
            raise KeyError(run_id)
        self._repair_postprocess_failures(run_id)
        counts = {
            row["status"]: row["n"]
            for row in self.conn.execute(
                "SELECT status,COUNT(*) n FROM temp_import_group WHERE run_id=? GROUP BY status",
                (run_id,),
            )
        }
        dirs = self.conn.execute(
            "SELECT COUNT(*) total, SUM(state='done') done FROM temp_import_directory WHERE run_id=?",
            (run_id,),
        ).fetchone()
        files = self.conn.execute(
            "SELECT COUNT(*) total FROM temp_import_file WHERE run_id=?", (run_id,)
        ).fetchone()
        data = _json(job["metadata_json"])
        return {
            "runId": run_id,
            "state": job["state"],
            "stage": job["stage"],
            "phase": data.get("phase"),
            "error": job.get("failure_detail"),
            "directories": {"done": dirs["done"] or 0, "total": dirs["total"]},
            "videos": files["total"],
            "sidecars": data.get("sidecars", 0),
            "counts": counts,
        }

    def groups(self, run_id: str, status: str, offset: int, limit: int) -> Dict[str, Any]:
        self.view(run_id)
        allowed = {
            "attention",
            "all",
            "imported",
            "needs_identification",
            "recycle",
            "unsupported",
            "failed",
            "queued",
        }
        if status not in allowed:
            raise ValueError("筛选状态无效")
        where = (
            ""
            if status == "all"
            else (
                "AND status IN ('needs_identification','recycle','unsupported','failed')"
                if status == "attention"
                else "AND status=?"
            )
        )
        params: list[Any] = [run_id] + ([] if status in {"all", "attention"} else [status])
        total = self.conn.execute(
            f"SELECT COUNT(*) FROM temp_import_group WHERE run_id=? {where}", params
        ).fetchone()[0]
        rows = self.conn.execute(
            f"SELECT * FROM temp_import_group WHERE run_id=? {where} ORDER BY folder LIMIT ? OFFSET ?",
            [*params, limit, offset],
        ).fetchall()
        return {
            "total": total,
            "offset": offset,
            "limit": limit,
            "items": [self._group_public(row) for row in rows],
        }

    @staticmethod
    def _group_public(row: Any) -> Dict[str, Any]:
        data = _json(row["metadata_json"])
        return {
            "groupId": row["group_id"],
            "folder": row["folder"],
            "query": row["query"],
            "status": row["status"],
            "reason": row["reason"],
            "fileCount": row["file_count"],
            "revision": row["revision"],
            "candidates": _json(row["candidates_json"]),
            "selection": data.get("selection"),
            "jobId": data.get("jobId"),
        }

    def group(self, run_id: str, group_id: str) -> Dict[str, Any]:
        self._repair_postprocess_failures(run_id)
        row = self.conn.execute(
            "SELECT * FROM temp_import_group WHERE run_id=? AND group_id=?", (run_id, group_id)
        ).fetchone()
        if not row:
            raise KeyError(group_id)
        files = self.conn.execute(
            "SELECT * FROM temp_import_file WHERE run_id=? AND group_id=? ORDER BY source_json",
            (run_id, group_id),
        ).fetchall()
        result = self._group_public(row)
        result["files"] = []
        for item in files:
            plan = _json(item["plan_json"])
            result["files"].append(
                {
                    "fileId": item["file_id"],
                    "source": _public_source(_json(item["source_json"])),
                    "status": item["status"],
                    "error": item["error"],
                    "season": plan.get("season"),
                    "episode": plan.get("episode"),
                    "target": (plan.get("plan") or {}).get("cloudPath"),
                    "sameEpisode": plan.get("sameEpisode", []),
                    "recycle": plan.get("recycle", []),
                    "result": {
                        key: value
                        for key, value in _json(item["result_json"]).items()
                        if key != "actualPickcode"
                    },
                }
            )
        return result

    def _defer(self, run_id: str, phase: str, detail: str) -> None:
        self.dependencies.execution.jobs.defer(
            run_id, phase, detail, iso(utcnow() + timedelta(seconds=2))
        )
        raise _JobDeferred()

    async def execute(self, job: Dict[str, Any]) -> None:
        run_id = job["id"]
        data = _json(self.dependencies.execution.jobs.get(run_id)["metadata_json"])
        self.require_scope(run_id)
        phase = data.get("phase", "scan")
        if phase == "scan":
            await self._scan(run_id, data)
            return
        if phase == "plan":
            await self._plan_chunk(run_id, data)
            return
        if phase == "schedule":
            self._schedule(run_id, data)

    @staticmethod
    def _collection_name(name: str) -> bool:
        return bool(
            re.search(r"电影|剧集|动漫|国漫|综艺|动画|movie|series|tv", name, re.I)
        ) and not bool(re.search(r"(?:19|20)\d{2}|\{tmdb-\d+\}", name))

    def _group_key(self, run_id: str, path: str, root: str) -> str:
        parts = path.removeprefix(root.rstrip("/") + "/").split("/")
        if len(parts) == 1:
            return Path(parts[0]).stem
        first = root.rstrip("/") + "/" + parts[0]
        collection = self.conn.execute(
            "SELECT is_collection FROM temp_import_directory WHERE run_id=? AND path=?",
            (run_id, first),
        ).fetchone()
        if collection and collection["is_collection"] and len(parts) > 2:
            return parts[0] + "/" + parts[1]
        return parts[0]

    async def _scan(self, run_id: str, data: Dict[str, Any]) -> None:
        scope = self.require_scope(run_id)
        _, client = self.bound_drive(scope)
        root = scope["root"]
        pending = self.conn.execute(
            "SELECT path FROM temp_import_directory WHERE run_id=? AND state='pending' ORDER BY path LIMIT ?",
            (run_id, self.SCAN_CHUNK),
        ).fetchall()
        if not pending:
            data["phase"] = "plan"
            self.dependencies.execution.jobs.update_metadata(run_id, data)
            self._defer(run_id, "plan", "目录已扫完，正在识别作品")
        for row in pending:
            self.dependencies.execution.checkpoint(run_id)
            path = row["path"]
            self.require_scope(run_id)
            if path != root and not path.startswith(root + "/"):
                raise ValueError("原入库作业的目录已变化，请重新核对")
            try:
                entries = await client.list(path, strict=True)
            except FileNotFoundError:
                entries = []
            self.require_scope(run_id)
            folders = [item for item in entries if item.is_directory]
            videos = [
                item
                for item in entries
                if not item.is_directory and Path(item.name).suffix.lower() in VIDEO_EXTENSIONS
            ]
            sidecars = len(entries) - len(folders) - len(videos)
            first_level = str(Path(path).parent) == root
            is_collection = first_level and (
                self._collection_name(Path(path).name) or (len(folders) > 1 and not videos)
            )
            with self.conn:
                self.conn.execute(
                    "UPDATE temp_import_directory SET state='done',is_collection=? WHERE run_id=? AND path=?",
                    (int(is_collection), run_id, path),
                )
                for folder in folders:
                    self.conn.execute(
                        "INSERT OR IGNORE INTO temp_import_directory(run_id,path) VALUES(?,?)",
                        (run_id, folder.path),
                    )
                for item in videos:
                    key = self._group_key(run_id, item.path, root)
                    group_id = hashlib.sha256(key.encode()).hexdigest()[:16]
                    bdmv = "/BDMV/" in item.path.upper() or item.path.upper().endswith("/BDMV")
                    title_root = root + "/" + key.split("/", 1)[0] if "/" in key else root
                    self.conn.execute(
                        """INSERT OR IGNORE INTO temp_import_group
                           (run_id,group_id,folder,query,status,reason)
                           VALUES(?,?,?,?,'discovered',?)""",
                        (
                            run_id,
                            group_id,
                            key,
                            group_title(item.path, title_root),
                            "BDMV 原盘暂不支持" if bdmv else None,
                        ),
                    )
                    inserted = self.conn.execute(
                        """INSERT OR IGNORE INTO temp_import_file
                           (run_id,file_id,group_id,source_json) VALUES(?,?,?,?)""",
                        (run_id, item.id, group_id, _json_text(cloud_snapshot(item))),
                    )
                    if inserted.rowcount:
                        self.conn.execute(
                            "UPDATE temp_import_group SET file_count=file_count+1 WHERE run_id=? AND group_id=?",
                            (run_id, group_id),
                        )
            data["sidecars"] = int(data.get("sidecars") or 0) + sidecars
        self.dependencies.execution.jobs.update_metadata(run_id, data)
        count = self.conn.execute(
            "SELECT COUNT(*) total,SUM(state='done') done FROM temp_import_directory WHERE run_id=?",
            (run_id,),
        ).fetchone()
        self.dependencies.execution.jobs.progress(
            run_id,
            "scan",
            f"已扫描 {count['done']}/{count['total']} 个目录",
            count["done"],
            count["total"],
        )
        self._defer(run_id, "scan", "继续扫描人工入库目录")

    async def _plan_chunk(self, run_id: str, data: Dict[str, Any]) -> None:
        rows = self.conn.execute(
            "SELECT * FROM temp_import_group WHERE run_id=? AND status='discovered' ORDER BY folder LIMIT ?",
            (run_id, self.PLAN_CHUNK),
        ).fetchall()
        if not rows:
            data["phase"] = "schedule"
            self.dependencies.execution.jobs.update_metadata(run_id, data)
            self._defer(run_id, "schedule", "已识别全部作品，正在比较重复版本")
        for row in rows:
            self.dependencies.execution.checkpoint(run_id)
            if row["reason"] and "BDMV" in row["reason"]:
                self._set_status(run_id, row["group_id"], "unsupported", row["reason"])
                continue
            try:
                group = await self._recognize(run_id, row)
                if not group.get("selected"):
                    self._set_status(run_id, row["group_id"], "needs_identification", "请核对作品")
                    continue
                plan = await self._plan_group(run_id, row, group)
                self._save_plan(run_id, row["group_id"], group, plan)
            except Exception as exc:
                from app.services.pan115_guard import safe_error_text

                self._set_status(run_id, row["group_id"], "failed", safe_error_text(exc))
        done = self.conn.execute(
            "SELECT COUNT(*) FROM temp_import_group WHERE run_id=? AND status!='discovered'",
            (run_id,),
        ).fetchone()[0]
        total = self.conn.execute(
            "SELECT COUNT(*) FROM temp_import_group WHERE run_id=?", (run_id,)
        ).fetchone()[0]
        self.dependencies.execution.jobs.progress(
            run_id, "plan", f"已识别 {done}/{total} 组", done, total
        )
        self._defer(run_id, "plan", "继续识别作品和季集")

    def _set_status(self, run_id: str, group_id: str, status: str, reason: str) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE temp_import_group SET status=?,reason=?,revision=revision+1 WHERE run_id=? AND group_id=?",
                (status, reason, run_id, group_id),
            )

    async def _recognize(self, run_id: str, row: Any) -> Dict[str, Any]:
        tmdb = self.dependencies.tmdb()
        folder = row["folder"]
        query = row["query"]
        files = self.conn.execute(
            "SELECT source_json FROM temp_import_file WHERE run_id=? AND group_id=?",
            (run_id, row["group_id"]),
        ).fetchall()
        sources = [_json(item["source_json"]) for item in files]
        subscriptions = [dict(item) for item in self.dependencies.subscriptions()]
        claimed = [self.dependencies.temp_claim(item["name"], subscriptions) for item in sources]
        known = {int(item["tmdb_id"]): item for item in claimed if item}
        declared = tmdb_id_from_folder(folder)
        subscription = (
            next(iter(known.values()))
            if len(known) == 1
            else next(
                (item for item in subscriptions if declared and int(item["tmdb_id"]) == declared),
                None,
            )
        )
        kind_hint = (
            "movie"
            if "电影" in folder or (subscription and subscription.get("kind") == "movie")
            else "tv"
        )
        candidates = []
        if tmdb and query:
            for kind in [kind_hint] if "电影" in folder or "剧集" in folder else ["tv", "movie"]:
                found = (
                    await tmdb.search_movie(query)
                    if kind == "movie"
                    else await tmdb.search_tv(query)
                )
                for candidate in found[:5]:
                    item = candidate.to_dict()
                    item["kind"] = kind
                    item["exact"] = normalize_title(item["title"]) == normalize_title(query)
                    candidates.append(item)
        candidates.sort(key=lambda item: (not item["exact"], item["kind"] != kind_hint))
        with self.conn:
            self.conn.execute(
                "UPDATE temp_import_group SET candidates_json=? WHERE run_id=? AND group_id=?",
                (_json_text(candidates[:8]), run_id, row["group_id"]),
            )
        group = {
            "groupId": row["group_id"],
            "folder": folder,
            "query": query,
            "fileCount": len(sources),
            "candidates": candidates[:8],
            "selected": bool(subscription),
            "tmdbId": int(subscription["tmdb_id"]) if subscription else None,
            "kind": subscription.get("kind") if subscription else kind_hint,
            "category": self.dependencies.category(subscription)
            if subscription
            else (
                "电影"
                if kind_hint == "movie"
                else "动漫"
                if "动漫" in folder or "国漫" in folder
                else "剧集"
            ),
            "title": subscription.get("title") if subscription else None,
            "releaseDate": (subscription.get("release_date") or subscription.get("first_air_date"))
            if subscription
            else None,
            "matchSource": "subscription" if subscription else None,
        }
        if subscription:
            folder_years = set(re.findall(r"(?<!\d)(?:19|20)\d{2}(?!\d)", folder))
            year_conflict = bool(
                folder_years
                and (len(folder_years) != 1 or str(group["releaseDate"] or "")[:4] not in folder_years)
            )
            kind_conflict = ("电影" in folder and group["kind"] != "movie") or (
                "剧集" in folder and group["kind"] == "movie"
            )
            title_conflict = normalize_title(query) != normalize_title(group["title"] or "")
            if year_conflict or kind_conflict or title_conflict:
                group["selected"] = False
                group["matchSource"] = "conflicting_subscription"
        if not subscription:
            film = confident_movie_match(group)
            if not film and kind_hint == "movie" and len(sources) == 1:
                # A release filename can supply the year when the work folder
                # omits it. Require one exact TMDB title and release year.
                years = set(re.findall(r"(?<!\d)(?:19|20)\d{2}(?!\d)", sources[0]["name"]))
                matches = [
                    item
                    for item in candidates
                    if item["kind"] == "movie"
                    and item["exact"]
                    and len(years) == 1
                    and str(item.get("releaseDate") or "").startswith(next(iter(years)))
                ]
                if len(matches) == 1:
                    film = matches[0]
            if film:
                group.update(
                    {
                        "selected": True,
                        "tmdbId": int(film["id"]),
                        "kind": "movie",
                        "category": "电影",
                        "title": film["title"],
                        "releaseDate": film["releaseDate"],
                        "matchSource": "exact_year",
                    }
                )
            elif declared and tmdb:
                matching = [item for item in candidates if item["id"] == declared and item["exact"]]
                if len(matching) == 1:
                    item = matching[0]
                    group.update(
                        {
                            "selected": True,
                            "tmdbId": declared,
                            "kind": item["kind"],
                            "category": "电影" if item["kind"] == "movie" else "剧集",
                            "title": item["title"],
                            "releaseDate": item.get("releaseDate"),
                            "matchSource": "folder_tmdb",
                        }
                    )
            if not group["selected"]:
                # A TV title needs an exact unique title, matching year, and
                # explicit season/episode evidence. Fuzzy matches never move.
                years = set(re.findall(r"(?<!\d)(?:19|20)\d{2}(?!\d)", folder))
                matches = [
                    item
                    for item in candidates
                    if item["kind"] == "tv"
                    and item["exact"]
                    and len(years) == 1
                    and str(item.get("releaseDate") or "").startswith(next(iter(years)))
                ]
                if len(matches) == 1 and all(
                    episode_hint(item["name"], folder) for item in sources
                ):
                    item = matches[0]
                    group.update(
                        {
                            "selected": True,
                            "tmdbId": int(item["id"]),
                            "kind": "tv",
                            "category": "动漫" if "动漫" in folder or "国漫" in folder else "剧集",
                            "title": item["title"],
                            "releaseDate": item.get("releaseDate"),
                            "matchSource": "exact_year",
                        }
                    )
        return group

    async def _plan_group(
        self,
        run_id: str,
        group_row: Any,
        selection: Dict[str, Any],
        overrides: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> List[Dict[str, Any]]:
        scope = self.require_scope(run_id, legacy_allowed=True)
        _, client = self.bound_drive(scope) if scope else self.dependencies.temp_drive()
        rows = self.conn.execute(
            "SELECT * FROM temp_import_file WHERE run_id=? AND group_id=? ORDER BY file_id",
            (run_id, group_row["group_id"]),
        ).fetchall()
        planned = []
        for item in rows:
            source_row = _json(item["source_json"])
            source = cloud_from_snapshot(source_row)
            entry = {
                "fileId": item["file_id"],
                "groupId": group_row["group_id"],
                "source": source_row,
                "status": "unresolved",
                "plan": None,
                "sameEpisode": [],
                "recycle": [],
            }
            override = (overrides or {}).get(item["file_id"], {})
            if override.get("skip"):
                entry["status"] = "skipped"
                planned.append(entry)
                continue
            current = next(
                (
                    one
                    for one in await client.list(str(Path(source.path).parent), strict=True)
                    if one.id == source.id
                ),
                None,
            )
            if current is None or fingerprint([cloud_snapshot(current)]) != fingerprint(
                [source_row]
            ):
                entry["error"] = "源文件已变化，请重新运行整理入库"
                planned.append(entry)
                continue
            if not source.pickcode:
                entry["error"] = "115 未提供播放凭证"
                planned.append(entry)
                continue
            season = episode = None
            if selection["kind"] == "movie":
                if is_movie_extra(source.name):
                    entry["error"] = "样片或预告不能作为正片入库"
                    planned.append(entry)
                    continue
            else:
                hint = episode_hint(source.name, group_row["folder"], selection.get("targetSeason"))
                if hint:
                    season, episode = hint
                    if (
                        selection.get("targetSeason") is not None
                        or selection.get("episodeOffset") is not None
                    ):
                        season = (
                            int(selection["targetSeason"])
                            if selection.get("targetSeason") is not None
                            else season
                        )
                        episode += int(selection.get("episodeOffset") or 0)
                    else:
                        mapped = translate(
                            self.dependencies.applied_aliases(selection["tmdbId"]), season, episode
                        )
                        if mapped:
                            season, episode = mapped
                if override.get("season") is not None:
                    season = int(override["season"])
                if override.get("episode") is not None:
                    episode = int(override["episode"])
                if (
                    season is None
                    or episode is None
                    or not 0 <= season <= 99
                    or not 1 <= episode <= 9999
                ):
                    entry["error"] = "无法确定季集，请填写"
                    planned.append(entry)
                    continue
            task = {
                "title": selection["title"],
                "tmdb_id": selection["tmdbId"],
                "media_kind": selection["kind"],
                "season": season,
                "episode": episode,
            }
            metadata = {
                "title": selection["title"],
                "tmdb_id": selection["tmdbId"],
                "release_date": selection.get("releaseDate"),
            }
            plan = await self.dependencies.organize(
                client,
                current,
                task,
                selection["category"],
                self.dependencies.execution.config().targetDir,
                metadata=metadata,
                rule="quality",
                dry_run=True,
            )
            target_items = (
                await client.list(plan["targetFolder"], strict=True)
                if (await self.dependencies.temp_dir_exists(client, plan["targetFolder"]))
                else []
            )
            rivals = AutoOrganizer._same_media(target_items, task, source.id)
            entry.update(
                {
                    "status": "ready",
                    "plan": plan,
                    "season": season,
                    "episode": episode,
                    "sameEpisode": [
                        {"id": r.id, "name": r.name, "path": r.path, "size": r.size} for r in rivals
                    ],
                    "recycle": plan.get("removed") or [],
                    "sourceFingerprint": fingerprint([cloud_snapshot(current)]),
                    "rivalsFingerprint": fingerprint([cloud_snapshot(r) for r in rivals]),
                }
            )
            planned.append(entry)
        return planned

    def _save_plan(
        self,
        run_id: str,
        group_id: str,
        selection: Dict[str, Any],
        files: List[Dict[str, Any]],
        *,
        commit: bool = True,
    ) -> None:
        ready = [row for row in files if row["status"] == "ready"]
        identities = [
            (selection["kind"], selection["tmdbId"], row.get("season"), row.get("episode"))
            for row in ready
        ]
        duplicate = len(identities) != len(set(identities))
        recycle = any(
            row["recycle"] or row["sameEpisode"] or (row["plan"] or {}).get("keptExisting")
            for row in ready
        )
        unresolved = any(row["status"] == "unresolved" for row in files)
        if duplicate or unresolved:
            status, reason = (
                "needs_identification",
                "同组有重复版本或季集不明确" if duplicate else "有视频需要核对",
            )
        elif recycle:
            status, reason = "recycle", "库中已有文件，请跳过冲突项或修正季集"
        else:
            status, reason = "auto_ready", ""
        with self.conn if commit else nullcontext():
            for row in files:
                self.conn.execute(
                    "UPDATE temp_import_file SET status=?,plan_json=?,error=? WHERE run_id=? AND file_id=?",
                    (row["status"], _json_text(row), row.get("error"), run_id, row["fileId"]),
                )
            self.conn.execute(
                """UPDATE temp_import_group SET status=?,reason=?,metadata_json=?,revision=revision+1
                   WHERE run_id=? AND group_id=?""",
                (status, reason, _json_text({"selection": selection}), run_id, group_id),
            )

    def _schedule(self, run_id: str, data: Dict[str, Any]) -> None:
        # The *whole* root has been scanned and planned. Compare Temp identities
        # before a single cloud write is queued.
        rows = self.conn.execute(
            "SELECT group_id,metadata_json FROM temp_import_group WHERE run_id=? AND status='auto_ready'",
            (run_id,),
        ).fetchall()
        identities: Dict[tuple, set[str]] = defaultdict(set)
        for group in rows:
            selected = _json(group["metadata_json"])["selection"]
            for file in self.conn.execute(
                "SELECT plan_json FROM temp_import_file WHERE run_id=? AND group_id=?",
                (run_id, group["group_id"]),
            ):
                plan = _json(file["plan_json"])
                identities[
                    (selected["kind"], selected["tmdbId"], plan.get("season"), plan.get("episode"))
                ].add(group["group_id"])
        collisions = (
            set().union(*(groups for groups in identities.values() if len(groups) > 1))
            if identities
            else set()
        )
        # A second, unresolved folder with the same title is still a possible
        # duplicate. Hold the recognized copy until a person checks both.
        all_names: Dict[str, List[tuple[str, Optional[str]]]] = defaultdict(list)
        for item in self.conn.execute(
            "SELECT group_id,query,folder FROM temp_import_group WHERE run_id=?", (run_id,)
        ):
            years = set(re.findall(r"(?<!\d)(?:19|20)\d{2}(?!\d)", item["folder"]))
            all_names[normalize_title(item["query"])].append(
                (item["group_id"], next(iter(years)) if len(years) == 1 else None)
            )
        for similar in all_names.values():
            for index, (left_id, left_year) in enumerate(similar):
                for right_id, right_year in similar[index + 1 :]:
                    if not left_year or not right_year or left_year == right_year:
                        collisions.update((left_id, right_id))
        for group_id in collisions:
            current = self.conn.execute(
                "SELECT status FROM temp_import_group WHERE run_id=? AND group_id=?",
                (run_id, group_id),
            ).fetchone()
            if current and current["status"] == "unsupported":
                continue
            self._set_status(
                run_id, group_id, "needs_identification", "Temp 内有同一作品或同集的多个版本"
            )
        safe = [row["group_id"] for row in rows if row["group_id"] not in collisions]
        for start in range(0, len(safe), self.AUTO_BATCH):
            self._enqueue_apply(run_id, safe[start : start + self.AUTO_BATCH], "auto")
        data["phase"] = "done"
        self.dependencies.execution.jobs.update_metadata(run_id, data)
        self.dependencies.execution.jobs.progress(
            run_id, "done", f"扫描完成，{len(safe)} 组已排队入库", len(safe), len(safe)
        )

    def _enqueue_apply(
        self, run_id: str, group_ids: List[str], mode: str, *, commit: bool = True
    ) -> Dict[str, Any]:
        with self.conn if commit else nullcontext():
            if commit and not self.conn.in_transaction:
                self.conn.execute("BEGIN IMMEDIATE")
            return self._enqueue_apply_locked(run_id, group_ids, mode)

    def _enqueue_apply_locked(self, run_id: str, group_ids: List[str], mode: str) -> Dict[str, Any]:
        self.require_scope(run_id, legacy_allowed=True)
        groups = []
        files: List[Dict[str, Any]] = []
        for group_id in group_ids:
            group = self.conn.execute(
                "SELECT * FROM temp_import_group WHERE run_id=? AND group_id=?", (run_id, group_id)
            ).fetchone()
            if group is None:
                raise KeyError(group_id)
            if group["status"] in {"queued", "imported"}:
                raise ValueError("该组已提交入库")
            selection = _json(group["metadata_json"]).get("selection")
            if not selection:
                raise ValueError("作品尚未选择")
            groups.append({"groupId": group_id, **selection})
            files.extend(
                _json(row["plan_json"])
                for row in self.conn.execute(
                    "SELECT plan_json FROM temp_import_file WHERE run_id=? AND group_id=?",
                    (run_id, group_id),
                )
            )
        result = self.dependencies.execution.jobs.enqueue(
            module="system",
            kind="temp_import_apply",
            title="人工视频入库",
            source="manual",
            target_type="cloud_temp_import_run",
            target_id=run_id + ":" + ":".join(group_ids),
            mode=mode,
            priority=20,
            metadata={"runId": run_id, "groupIds": group_ids, "postprocess": {}},
            progress_total=len(files),
            progress_unit="文件",
            commit=False,
        )
        for group_id in group_ids:
            current = self.conn.execute(
                "SELECT metadata_json FROM temp_import_group WHERE run_id=? AND group_id=?",
                (run_id, group_id),
            ).fetchone()
            metadata = _json(current["metadata_json"])
            metadata["jobId"] = result["job"]["id"]
            self.conn.execute(
                "UPDATE temp_import_group SET status='queued',metadata_json=? WHERE run_id=? AND group_id=?",
                (_json_text(metadata), run_id, group_id),
            )
        return self.dependencies.execution.public(result)

    def load_apply(self, data: Dict[str, Any]) -> Dict[str, Any]:
        run_id = data["runId"]
        groups = []
        files = []
        for group_id in data["groupIds"]:
            group = self.conn.execute(
                "SELECT metadata_json FROM temp_import_group WHERE run_id=? AND group_id=?",
                (run_id, group_id),
            ).fetchone()
            groups.append({"groupId": group_id, **_json(group["metadata_json"])["selection"]})
            for row in self.conn.execute(
                "SELECT plan_json,result_json FROM temp_import_file WHERE run_id=? AND group_id=?",
                (run_id, group_id),
            ):
                files.append({**_json(row["plan_json"]), **_json(row["result_json"])})
        return {**data, "groups": groups, "files": files}

    async def import_group(
        self, run_id: str, group_id: str, payload: Dict[str, Any]
    ) -> Dict[str, Any]:
        tmdb = self.dependencies.tmdb()
        row = self.conn.execute(
            "SELECT * FROM temp_import_group WHERE run_id=? AND group_id=?", (run_id, group_id)
        ).fetchone()
        if not row:
            raise KeyError(group_id)
        if row["status"] in {"queued", "imported"}:
            raise ValueError("该组已提交入库")
        if row["status"] == "unsupported":
            raise ValueError("BDMV 原盘暂不支持")
        if int(payload.get("revision", -1)) != row["revision"]:
            raise ValueError("分组已变化，请刷新")
        tmdb_id = int(payload.get("tmdbId") or 0)
        kind = str(payload.get("kind") or "")
        category = str(payload.get("category") or "")
        if (
            tmdb_id <= 0
            or kind not in {"tv", "movie"}
            or category not in {"电影", "剧集", "动漫", "综艺"}
        ):
            raise ValueError("请选择有效的作品和分类")
        if (kind == "movie") != (category == "电影"):
            raise ValueError("电影与分类不一致")
        if not tmdb:
            raise ValueError("TMDB 未配置")
        detail = await tmdb.media_details(kind, tmdb_id)
        if int(detail.get("id") or 0) != tmdb_id or not detail.get("title"):
            raise ValueError("TMDB 作品无效")
        selection = {
            "tmdbId": tmdb_id,
            "kind": kind,
            "category": category,
            "title": detail["title"],
            "releaseDate": detail.get("releaseDate"),
            "targetSeason": payload.get("targetSeason"),
            "episodeOffset": payload.get("episodeOffset"),
            "matchSource": "manual",
        }
        overrides = {str(item.get("fileId")): item for item in payload.get("overrides", [])}
        files = await self._plan_group(run_id, row, selection, overrides)
        if not any(item["status"] == "ready" for item in files):
            raise ValueError("没有可入库的视频，请核对季集")
        if any(item["status"] == "unresolved" for item in files):
            raise ValueError("仍有视频无法确定季集或源文件已变化，请逐个核对")
        identities = [
            (kind, tmdb_id, item.get("season"), item.get("episode"))
            for item in files
            if item["status"] == "ready"
        ]
        if len(identities) != len(set(identities)):
            raise ValueError("同组有重复版本，请跳过其中一份")
        years = set(re.findall(r"(?<!\d)(?:19|20)\d{2}(?!\d)", row["folder"]))
        mismatch = normalize_title(row["query"]) != normalize_title(selection["title"]) or bool(
            years and (len(years) != 1 or str(selection["releaseDate"] or "")[:4] not in years)
        )
        recycle = any(
            item["recycle"] or item["sameEpisode"] or (item["plan"] or {}).get("keptExisting")
            for item in files
            if item["status"] == "ready"
        )
        conflict = {
            "selection": selection,
            "mismatch": mismatch,
            "recycle": recycle,
            "files": [
                {
                    "fileId": item["fileId"],
                    "source": _public_source(item["source"]),
                    "target": (item["plan"] or {}).get("cloudPath"),
                    "sameEpisode": item["sameEpisode"],
                    "toRecycle": item["recycle"],
                }
                for item in files
                if item["status"] == "ready"
            ],
        }
        token = hashlib.sha256(_json_text(conflict).encode()).hexdigest()
        if recycle:
            if payload.get("confirmToken"):
                raise ValueError("人工入库不替换或回收文件，请跳过冲突项或修正季集")
            return {"requiresConfirmation": True, "conflict": conflict}
        if mismatch and payload.get("confirmToken") != token:
            return {"requiresConfirmation": True, "token": token, "conflict": conflict}
        # A second request recomputes the entire list. Any changed source or
        # library rival yields a different token and cannot silently proceed.
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            current = self.conn.execute(
                "SELECT revision,status FROM temp_import_group WHERE run_id=? AND group_id=?",
                (run_id, group_id),
            ).fetchone()
            if (
                current is None
                or current["revision"] != row["revision"]
                or current["status"] in {"queued", "imported"}
            ):
                raise ValueError("分组已变化，请刷新")
            self._save_plan(run_id, group_id, selection, files, commit=False)
            return self._enqueue_apply(run_id, [group_id], "manual", commit=False)

    def mirror_apply(self, data: Dict[str, Any], job_id: str) -> None:
        run_id = data["runId"]
        with self.conn:
            for item in data.get("files", []):
                result = {
                    key: item[key]
                    for key in (
                        "status",
                        "actualPath",
                        "actualPickcode",
                        "error",
                        "strmDone",
                        "postprocessError",
                        "removed",
                        "writeAttempted",
                        "localPath",
                        "strmSha256",
                        "rootId",
                        "bindingVersion",
                    )
                    if key in item
                }
                self.conn.execute(
                    "UPDATE temp_import_file SET status=?,error=?,result_json=? WHERE run_id=? AND file_id=?",
                    (
                        item["status"],
                        item.get("error") or item.get("postprocessError"),
                        _json_text(result),
                        run_id,
                        item["fileId"],
                    ),
                )
            for group in data.get("groups", []):
                members = [item for item in data["files"] if item["groupId"] == group["groupId"]]
                postprocess = (data.get("postprocess") or {}).get(group["groupId"])
                postprocess_error = (data.get("postprocessErrors") or {}).get(group["groupId"])
                if any(item["status"] == "stale" for item in members):
                    status = "needs_identification"
                    reason = "源文件或库已变化，请重新核对本组"
                elif any(
                    item["status"] in {"failed", "uncertain"} or item.get("postprocessError")
                    for item in members
                ):
                    status = "failed"
                    reason = None
                elif postprocess == "failed":
                    status = "failed"
                    reason = self._postprocess_failure_reason(postprocess_error)
                elif members and all(
                    item["status"] in {"moved", "deduped", "skipped"} for item in members
                ):
                    status = (
                        "imported"
                        if all(
                            item.get("strmDone") or item["status"] != "moved" for item in members
                        )
                        else "queued"
                    )
                    reason = None
                else:
                    status = "queued"
                    reason = None
                self.conn.execute(
                    "UPDATE temp_import_group SET status=?,reason=? WHERE run_id=? AND group_id=?",
                    (
                        status,
                        reason,
                        run_id,
                        group["groupId"],
                    ),
                )

    async def retry(self, run_id: str, group_id: str) -> Dict[str, Any]:
        group = self.group(run_id, group_id)
        job_id = group.get("jobId")
        if not job_id:
            row = self.conn.execute(
                "SELECT * FROM temp_import_group WHERE run_id=? AND group_id=?", (run_id, group_id)
            ).fetchone()
            if row["status"] != "failed":
                raise ValueError("仅失败项目可以重试")
            try:
                selection = await self._recognize(run_id, row)
                if not selection.get("selected"):
                    self._set_status(run_id, group_id, "needs_identification", "请核对作品")
                else:
                    files = await self._plan_group(run_id, row, selection)
                    self._save_plan(run_id, group_id, selection, files)
                    self._set_status(
                        run_id, group_id, "needs_identification", "已重新核对，请确认本组"
                    )
            except Exception as exc:
                from app.services.pan115_guard import safe_error_text

                self._set_status(run_id, group_id, "failed", safe_error_text(exc))
            return {"groupId": group_id, "status": self.group(run_id, group_id)["status"]}
        pending = self.dependencies.execution.jobs.get(job_id)
        if pending["state"] != "failed":
            raise ValueError("仅失败作业可以重试")
        data = _json(pending["metadata_json"])
        data["moveCursor"] = 0
        self.dependencies.execution.jobs.update_metadata(job_id, data)
        job = self.dependencies.execution.jobs.retry(job_id)
        return {"jobId": job["id"], "state": job["state"]}
