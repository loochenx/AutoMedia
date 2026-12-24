"""Provider-scoped receipt verification. No method here can submit a download."""

from __future__ import annotations
from collections import Counter, deque
from datetime import datetime, timezone
import json
from pathlib import PurePosixPath
import sqlite3
from typing import Any, NamedTuple
from uuid import uuid4

from app.services.pan115 import Pan115Client, Pan115DirectoryError, OfflineTaskOutput
from app.application.completed_transfer_manifest import _output_files


def stamp() -> str:
    return datetime.now(timezone.utc).isoformat()


def batch_path(root: str, identifier: str) -> str:
    base = PurePosixPath(root)
    if (
        not base.is_absolute()
        or not base.name
        or ".." in base.parts
        or not identifier
        or "/" in identifier
        or identifier in {".", ".."}
    ):
        raise ValueError("获取目录无效")
    return str(base.parent / "自动获取" / base.name / identifier)


def physical_root(conn: sqlite3.Connection, transfer: Any) -> str:
    row = conn.execute(
        "SELECT * FROM transfer_target_binding WHERE transfer_id=?", (transfer["id"],)
    ).fetchone()
    if row is None:
        return transfer["target_dir"]
    if (
        row["drive_id"] != transfer["drive_id"]
        or row["work_root"] != transfer["target_dir"]
        or row["path"] != batch_path(transfer["target_dir"], transfer["id"])
    ):
        raise ValueError("原获取目录绑定变化")
    return row["path"]


async def bind_empty(
    conn: sqlite3.Connection, client: Any, transfer: dict, expected: list, *, authorize=None
) -> tuple[str, str]:
    path = batch_path(transfer["target_dir"], transfer["id"])
    prior = conn.execute(
        "SELECT * FROM transfer_target_binding WHERE transfer_id=?", (transfer["id"],)
    ).fetchone()
    def still_pending() -> None:
        if authorize is not None:
            authorize()
        row = conn.execute("SELECT state,drive_id,target_dir FROM transfer_job WHERE id=?", (transfer["id"],)).fetchone()
        if (not row or row["state"] != "pending" or row["drive_id"] != transfer["drive_id"]
                or row["target_dir"] != transfer["target_dir"]):
            raise Pan115DirectoryError("获取任务已变化，未创建目录")

    if prior:
        cid = prior["cid"]
    elif isinstance(client, Pan115Client):
        cid = await client.ensure_dir_id(path, before_create=still_pending)
    else:
        still_pending()
        cid = await client.ensure_dir_id(path)
    if not cid or cid == "0" or await client.list_bound_directory(path, cid, max_items=1):
        raise Pan115DirectoryError("获取目录已有内容，未提交请求")
    encoded = json.dumps(sorted(expected), ensure_ascii=False)
    with conn:
        current = conn.execute(
            "SELECT * FROM transfer_job WHERE id=?", (transfer["id"],)
        ).fetchone()
        if (
            not current
            or current["state"] != "pending"
            or current["drive_id"] != transfer["drive_id"]
            or current["target_dir"] != transfer["target_dir"]
        ):
            raise Pan115DirectoryError("获取任务已变化")
        conn.execute(
            """INSERT INTO transfer_target_binding VALUES(?,?,?,?,?,?,?)
          ON CONFLICT(transfer_id) DO NOTHING""",
            (
                transfer["id"],
                transfer["drive_id"],
                transfer["target_dir"],
                path,
                cid,
                encoded,
                stamp(),
            ),
        )
        bound = conn.execute(
            "SELECT * FROM transfer_target_binding WHERE transfer_id=?", (transfer["id"],)
        ).fetchone()
        if (
            physical_root(conn, current) != path
            or bound["cid"] != cid
            or bound["expected_json"] != encoded
        ):
            raise Pan115DirectoryError("目录或分享清单已变化，未提交请求")
    return path, cid


async def read_tree(client: Any, path: str, cid: str, *, flat_count: int | None = None) -> list[dict]:
    queue = deque([(path, cid)])
    seen = {cid}
    files: list[dict] = []
    count = 0
    while queue:
        parent, directory = queue.popleft()
        count += 1
        if count > 32:
            raise Pan115DirectoryError("目录超过核对范围")
        for item in await client.list_bound_directory(
            parent, directory, max_items=flat_count + 1 if flat_count is not None else 10002 - len(seen)
        ):
            if (
                (flat_count is not None and (item.is_directory or len(files)>=flat_count))
                or item.id in seen
                or item.parent_id != directory
                or len(seen) > 10000
                or item.name in {".", ".."}
                or "/" in item.name
                or "\\" in item.name
                or item.path != parent + "/" + item.name
            ):
                raise Pan115DirectoryError("文件清单不完整或归属变化")
            seen.add(item.id)
            if item.is_directory:
                queue.append((item.path, item.id))
            else:
                files.append(
                    dict(
                        id=item.id,
                        name=item.name,
                        path=item.path,
                        size=item.size,
                        pickcode=item.pickcode,
                    )
                )
    return sorted(files, key=lambda item: item["id"])


class Observation(NamedTuple):
    state: str
    files: list[dict]
    not_before: str | None = None


def future_provider_deadline(*values: Any) -> str | None:
    """Choose the furthest valid future deadline, never shorten an existing one."""
    now = datetime.now(timezone.utc)
    dates = []
    for value in values:
        if not isinstance(value, str):
            continue
        try:
            parsed = datetime.fromisoformat(value)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            parsed = parsed.astimezone(timezone.utc)
        except (ValueError, OverflowError):
            continue
        if parsed > now:
            dates.append(parsed)
    return max(dates).isoformat() if dates else None


def preserve_provider_deadline(conn: sqlite3.Connection, transfer: Any, deadline: str) -> bool:
    """CAS a scheduling fact only. Never replace submission or file evidence."""
    current = conn.execute("SELECT * FROM transfer_job WHERE id=?", (transfer["id"],)).fetchone()
    # Preserve a late scheduling hint even if another observer updated unrelated
    # evidence, but never apply a previous submission's hint to a replacement.
    if current is None or any(current[key] != transfer[key] for key in (
        "url_hash", "drive_id", "target_dir", "submitted_at", "provider_receive_id"
    )):
        return False
    due = future_provider_deadline(current["provider_next_check_at"], deadline)
    if due:
        if due == current["provider_next_check_at"]:
            return True
        return conn.execute(
            """UPDATE transfer_job SET provider_next_check_at=?,updated_at=?
               WHERE id=? AND updated_at=?""", (due, stamp(), transfer["id"], current["updated_at"]),
        ).rowcount == 1
    return False


async def observe(client: Any, transfer: dict, binding: Any, *, exact_selection: bool = False,
                  exact_receipt: dict | None = None) -> Observation:
    result = (transfer.get("submit_result") or {}).get("result", {})
    provider = transfer.get("provider_receive_id") or result.get("provider_receive_id")
    path, cid = binding["path"], binding["cid"]
    if (
        not cid
        or result.get("target_cid") not in (None, "", cid)
        or result.get("provider_target_cid") not in (None, "", cid)
        or result.get("provider_receive_id") not in (None, "", provider)
        or not transfer.get("submitted_at")
        or transfer.get("provider_target_cid") not in (None, "", cid)
    ):
        return Observation("conflict", [])
    due = future_provider_deadline(transfer.get("provider_next_check_at"))
    if due:
        return Observation("pending", [], due)
    if result.get("type") == "offline":
        if not provider:
            return Observation("unknown", [])
        row = await client.offline_task_status(
            provider, original_target=cid, submitted_at=transfer["submitted_at"]
        )
        due = future_provider_deadline(row.get("providerNextCheckAt"))
        if due and row["state"] != "failed":
            return Observation("pending", [], due)
        if row["state"] != "completed":
            return Observation(row["state"], [])
        if not row.get("outputId") or not row.get("outputSize"):
            return Observation("unknown", [])
        files = await _output_files(
            client, path, cid, OfflineTaskOutput(row["outputId"], row["outputSize"])
        )
    elif result.get("type") == "share" and result.get("share_code"):
        row = await client.share_receive_status(
            result["share_code"],
            cid,
            submitted_at=transfer["submitted_at"],
            provider_receive_id=provider,
            exact_request=True,
        )
        if row["state"] == "completed" and (not row.get("found") or (provider and row.get("providerReceiveId") != provider)):
            return Observation("conflict", [])
        if row.get("providerTargetCid") not in (None, "", cid) or (
            provider and row.get("found") and row.get("providerReceiveId") != provider
        ):
            return Observation("conflict", [])
        due = future_provider_deadline(row.get("providerNextCheckAt"))
        if due and row["state"] != "failed":
            return Observation("pending", [], due)
        expected = json.loads(binding["expected_json"])
        # A matching file list alone is evidence only inside the immutable,
        # isolated directory recorded before this exact submission.
        frozen_batch = (
            "transfer_id" in binding.keys()
            and binding["transfer_id"] == transfer["id"]
            and binding["drive_id"] == transfer["drive_id"]
            and binding["work_root"] == transfer["target_dir"]
            and path == batch_path(transfer["target_dir"], transfer["id"])
            and transfer["provider_target_cid"] == cid
            and datetime.fromisoformat(binding["created_at"])
            <= datetime.fromisoformat(transfer["submitted_at"])
        )
        if exact_selection and (not frozen_batch or not expected or len(expected)>40
                or row["state"] != "completed" or not row.get("found") or not row.get("providerReceiveId")):
            # A matching name/size in an empty-when-bound directory alone
            # cannot complete a manual wash after a lost write response.
            return Observation("unknown", [])
        if row["state"] != "completed" and not (
            not provider
            and frozen_batch
            and expected
            and row["state"] == "not_found"
            and result.get("accepted") is not False
            and not result.get("duplicate")
        ):
            return Observation(row["state"], [])
        files = await read_tree(client, path, cid, flat_count=len(expected) if exact_selection else None)
        by_id = {f["id"]: f for f in files}
        confirmed = set()
        # Compare both independent provider responses. A later partial receipt
        # cannot erase an earlier conflicting destination ID or fingerprint.
        for refs in (result.get("provider_file_refs"), row.get("providerFileRefs")):
            for ref in refs or []:
                if not isinstance(ref, dict):
                    return Observation("conflict", [])
                if not ref.get("id"):
                    continue
                actual = by_id.get(str(ref["id"]))
                if not actual or any(
                    ref.get(k) not in (None, "", actual[k]) for k in ("size", "name", "pickcode")
                ):
                    return Observation("conflict", [])
                confirmed.add(actual["id"])
        if expected:
            if Counter(map(tuple, expected)) != Counter((f["name"], f["size"]) for f in files):
                return Observation("incomplete", [])
        elif not confirmed or set(by_id) != confirmed:
            return Observation("unknown", [])
    else:
        return Observation("unknown", [])
    if not files or any(not f["pickcode"] or not f["id"] or f["size"] <= 0 for f in files):
        return Observation("incomplete", [])
    if exact_selection and exact_receipt is not None and result.get("type") == "share":
        exact_receipt["id"] = row["providerReceiveId"]
    return Observation("verified", files)


def register_files(conn: sqlite3.Connection, transfer: Any, files: list[dict]) -> None:
    """Caller commits the observations together with the transfer."""
    root = physical_root(conn, transfer)
    for f in files:
        if not f["path"].startswith(root + "/") or not f["pickcode"] or f["size"] <= 0:
            raise ValueError("文件证据不足")
        previous = conn.execute(
            "SELECT * FROM cloud_file WHERE drive_id=? AND fid=?", (transfer["drive_id"], f["id"])
        ).fetchone()
        if previous:
            if (previous["transfer_id"], previous["size"], previous["pickcode"]) != (
                transfer["id"],
                f["size"],
                f["pickcode"],
            ):
                raise ValueError("云端文件已有冲突的归属证据")
            continue
        identifier = str(uuid4())
        now = stamp()
        conn.execute(
            """INSERT INTO cloud_file VALUES(?,?,?,?,?,?,?,?,'system','candidate',NULL,?)""",
            (
                identifier,
                transfer["drive_id"],
                f["id"],
                transfer["id"],
                f["path"],
                f["path"],
                f["size"],
                f["pickcode"],
                now,
            ),
        )
        conn.execute(
            "INSERT INTO cloud_file_observation(file_id,path,evidence_json,observed_at) VALUES(?,?,?,?)",
            (identifier, f["path"], json.dumps(f, ensure_ascii=False), now),
        )
        conn.execute(
            "INSERT INTO cloud_file_reference VALUES(?,'transfer',?,0)",
            (identifier, transfer["id"]),
        )
