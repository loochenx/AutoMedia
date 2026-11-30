"""Explicit, read-only cloud metadata collection through the running account guard."""
import hashlib
import json
import os
from pathlib import Path
import uuid

from app.file_work import file_io
from app.config import AppPaths
from app.db import CloudDriveRepo
from app.services.filesystem_catalog.binding import verify_binding
from app.services.filesystem_catalog.reader import CatalogReadError, RootReader, load_signing_key
from app.services.filesystem_catalog.store import CatalogStore, CatalogStateError
from app.services.pan115 import make_drive_client

from .capabilities import JobExecution

from .constants import _JobDeferred, _json


def report_path(job_id: str) -> Path:
    if str(uuid.UUID(job_id)) != job_id:
        raise ValueError("invalid_size_job_id")
    return AppPaths.ROOT / "video-size-evidence" / (job_id + ".json")


def credential_digest(drive: dict) -> str:
    return hashlib.sha256(json.dumps(drive.get("configs", {}), sort_keys=True).encode()).hexdigest()


def save_report(job_id: str, value: dict) -> None:
    target = report_path(job_id)
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if target.parent.is_symlink():
        raise ValueError("size_report_directory_unsafe")
    temporary = target.parent / ("." + uuid.uuid4().hex)
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, target)  # An existing immutable report is never overwritten.
    finally:
        temporary.unlink(missing_ok=True)


class VideoSizeJobs:
    def __init__(self, execution: JobExecution):
        self.execution = execution

    def context(self, root_id: str, *, require_healthy: bool = False) -> tuple[dict, dict]:
        root = CatalogStore(self.execution.conn).root(root_id)
        configured = str(Path(self.execution.config().localMediaRoot).absolute())
        if root["path"] != configured or (require_healthy and root["health"] != "healthy"):
            raise CatalogStateError("size_root_unavailable_or_changed")
        try:
            with RootReader(Path(configured)) as reader:
                verify_binding(reader, root)
        except (CatalogReadError, OSError):
            raise CatalogStateError("size_root_unavailable_or_changed") from None
        drives = {d["id"]: d for d in CloudDriveRepo(self.execution.conn).fetch_all() if d["kind"] == "pan115"}
        if not drives:
            raise CatalogStateError("size_cloud_account_missing")
        return root, drives

    def enqueue(self, root_id: str, *, selected_refs: list[str] | None = None) -> dict:
        root, drives = self.context(root_id, require_healthy=True)
        if selected_refs is not None and (not 1 <= len(selected_refs) <= 100
            or len(set(selected_refs)) != len(selected_refs)
            or any(not isinstance(ref, str) or not ref or '\x00' in ref
                   or Path(ref).is_absolute() or '..' in Path(ref).parts
                   or str(Path(ref)) != ref or not ref.lower().endswith('.strm') for ref in selected_refs)):
            raise ValueError('size_selected_refs_invalid')
        selection = sorted(selected_refs) if selected_refs is not None else None
        mode = 'read_only' if selection is None else 'selected_' + hashlib.sha256(json.dumps(selection).encode()).hexdigest()
        return self.execution.public(self.execution.jobs.enqueue(
            module="system", kind="strm_video_sizes", title="核验原视频大小" if selection else "核验全库原视频大小",
            source="manual", target_type="asset_root", target_id=root_id,
            mode=mode, priority=50,
            metadata={"bindingVersion": root["binding_version"],
                      "selectedRefs": selection,
                      "credentials": {key: credential_digest(d) for key, d in drives.items()},
                      "signingKey": hashlib.sha256(load_signing_key(AppPaths.STRM_KEY)).hexdigest()},
            progress_total=1, progress_unit="目录",
        ))

    def view(self, root_id: str, job_id: str) -> dict:
        job = self.execution.jobs.get(job_id)
        if job["kind"] != "strm_video_sizes" or job["target_id"] != root_id:
            raise KeyError(job_id)
        path = report_path(job_id)
        if not path.exists():
            return {"jobId": job_id, "ready": False, "state": job["state"]}
        if path.is_symlink() or path.stat().st_size > 64 * 1024 * 1024:
            raise ValueError("invalid_size_report")
        return {"jobId": job_id, "ready": True, "state": job["state"], "report": json.loads(path.read_text())}

    def retry(self, job_id: str) -> dict:
        job = self.execution.jobs.get(job_id)
        if job['kind'] != 'strm_video_sizes' or job['state'] != 'failed':
            raise ValueError('仅失败的大小核验任务可以重试')
        # Collection reports are immutable and named by job ID.
        return self.enqueue(job['target_id'], selected_refs=_json(job['metadata_json']).get('selectedRefs'))

    async def execute(self, job: dict) -> None:
        from app.services.strm_video_sizes import collect_video_sizes
        root, drives = self.context(job["target_id"])
        frozen = _json(job["metadata_json"])

        def context_unchanged():
            current, current_drives = self.context(job["target_id"])
            if (current["binding_version"] != frozen["bindingVersion"]
                or {k: credential_digest(d) for k, d in current_drives.items()} != frozen["credentials"]
                or hashlib.sha256(load_signing_key(AppPaths.STRM_KEY)).hexdigest() != frozen["signingKey"]):
                raise CatalogStateError("size_account_or_binding_changed")

        context_unchanged()
        clients = {key: make_drive_client(d, d.get("configs", {}), None) for key, d in drives.items()}

        async def listing(drive_id: str, parent: str):
            self.execution.checkpoint(job["id"])
            context_unchanged()
            # Same process/account coordinator as playback and transfer. No separate 115 process.
            return await clients[drive_id].list(parent, strict=True, fresh=True)

        async def progress(visited: int, total: int):
            self.execution.checkpoint(job["id"])
            self.execution.jobs.progress(job["id"], "asset_scan",
                                       f"已核验 {visited}/{total} 个云端目录", visited, total)

        report = await collect_video_sizes(Path(root["path"]), load_signing_key(AppPaths.STRM_KEY),
                                           set(drives), listing,
                                           selected_refs=set(frozen['selectedRefs']) if frozen.get('selectedRefs') is not None else None,
                                           checkpoint=lambda: self.execution.checkpoint(job["id"]),
                                           progress=progress)
        context_unchanged()
        self.execution.checkpoint(job["id"])
        report.update(root_id=root["id"], binding_version=root["binding_version"], job_id=job["id"],
                      account_context=frozen["credentials"], media_writes=0, cloud_writes=0,
                      activated=False)
        await file_io(save_report, job["id"], report)
        matched, issues = len(report["entries"]), len(report["issues"])
        detail = f"已核验 {matched} 个视频大小，{issues} 项待核对；尚未修改云端大小"
        self.execution.jobs.progress(job["id"], "asset_publish", detail, matched, matched + issues)
        if not (report["scope_complete"] if frozen.get('selectedRefs') is not None else report["complete"]):
            self.execution.jobs.finish(job["id"], "failed", detail, failure_code="video_size_evidence_incomplete")
            raise _JobDeferred()
