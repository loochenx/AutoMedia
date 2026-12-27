"""Per-member dispatch of a proven, already obtained file.

The existing version switch supplies the STRM CAS and immutable receipt;
the new batch owns every lease, exact source, and one-use cloud write.
No download, file discovery, playback, or generic upgrade resume is used.
"""

from __future__ import annotations

import asyncio
from dataclasses import asdict
from datetime import timedelta
from hashlib import sha256
import json
import logging
from pathlib import Path, PurePosixPath
from uuid import uuid4

import httpx

from app.application import (
    manual_wash as planning,
    manual_wash_batches as batches,
    replacement,
    upgrades,
)
from app.application.verified_media_specs import current_fingerprint
from app.contracts.manual_wash import WashWorkspaceRequest
from app.file_work import filesystem_work
from app.repositories import write_transaction
from app.retry_after import not_before
from app.services.filesystem_catalog.binding import verify_binding
from app.services.filesystem_catalog.reader import RootReader
from app.services.library_inventory import InventoryUnavailable
from app.services.pan115_guard import Pan115CircuitOpenError, Pan115RiskError, Pan115TransientError
from app.services.strm import build_strm_url
from app.services.wash_request_fence import WashReadBudgetExceeded

logger = logging.getLogger("manual_wash")
LEASE_SECONDS = 180
READ_RETRY_SECONDS = 60
INTER_MEMBER_SECONDS = 10
MAX_DIRECTORY_FILES = 200
MAX_MEMBER_GETS = 36
MAX_MEMBER_LIFETIME_GETS = 64
OBSERVE_BACKOFF_MINUTES = (2, 10, 30, 120, 360, 720)


class LeaseLost(ValueError):
    pass


class EvidenceChanged(ValueError):
    pass


class WashLifetimeReadLimit(EvidenceChanged):
    pass


class RestoreSourceUnavailable(EvidenceChanged):
    pass


class AuthorityExpired(ValueError):
    pass


class WaitForProvider(ValueError):
    pass


def now():
    return batches.now_utc()


def _lease_time():
    return (now() + timedelta(seconds=LEASE_SECONDS)).isoformat()


def _schema(conn):
    fields = {r[1] for r in conn.execute("PRAGMA table_info(wash_member)")}
    return {"lease_token", "lease_until", "next_at", "execution_json"} <= fields


def available(conn):
    # The API may advertise the existing-file dispatcher only when the
    # new additive schema and last-socket provider fence are present.
    from app.services.pan115 import Pan115Client

    return (
        _schema(conn)
        and Pan115Client.wash_fence_supported is True
        and bool(
            conn.execute(
                """SELECT 1 FROM schema_migration WHERE version='v139_manual_wash_acquisition'
                AND EXISTS(SELECT 1 FROM schema_migration WHERE version='v140_manual_wash_followups')"""
            ).fetchone()
        )
    )


def _ctx(engine):
    from app.application.manual_wash_acquisition import context

    return context(engine)


def _claim(conn, cfg):
    root, binding = batches._root(cfg)
    stamp = now().isoformat()
    with write_transaction(conn):
        from app.application.manual_wash_discovery import source_check_running

        if source_check_running(conn, now()):
            return None
        if conn.execute(
            "SELECT 1 FROM wash_member WHERE lease_token IS NOT NULL AND lease_until>? LIMIT 1",
            (stamp,),
        ).fetchone():
            return None
        # W3B also uses a global, independently fenced group lease.
        if (
            "lease_until" in {r[1] for r in conn.execute("PRAGMA table_info(wash_group)")}
            and conn.execute(
                "SELECT 1 FROM wash_group WHERE lease_until>? LIMIT 1", (stamp,)
            ).fetchone()
        ):
            return None
        row = conn.execute(
            """SELECT m.id,m.batch_id,m.state,m.legacy_item_id,g.drive_id,g.action,b.deadline_at
            FROM wash_member m JOIN wash_group g ON g.id=m.group_id AND g.active=1
            JOIN wash_batch b ON b.id=m.batch_id
            WHERE b.root_id=? AND b.binding_version=?
            AND m.state IN ('queued','running','waiting')
            AND (g.action='reuse' OR json_extract(m.execution_json,'$.source.file.id') IS NOT NULL)
            AND (m.next_at IS NULL OR m.next_at<=? OR (m.legacy_item_id IS NOT NULL AND b.deadline_at<=?))
            AND (m.lease_until IS NULL OR m.lease_until<=?)
            ORDER BY m.legacy_item_id IS NOT NULL DESC,COALESCE(m.next_at,m.updated_at),m.id LIMIT 1
            """,
            (root, binding, stamp, stamp, stamp),
        ).fetchone()
        if not row:
            return None
        last = conn.execute(
            "SELECT MAX(updated_at) FROM wash_member WHERE state IN ('completed','failed')"
        ).fetchone()[0]
        if (
            row["legacy_item_id"] is None
            and last
            and batches._timestamp(last) + timedelta(seconds=INTER_MEMBER_SECONDS) > now()
        ):
            return None
        if batches._timestamp(row["deadline_at"]) > now() and batches.account_blocked(
            conn, row["drive_id"], now()
        ):
            # Project account wait without probing any cloud endpoint. Honor
            # the longest persisted account/global risk deadline.
            due = now() + timedelta(minutes=5)
            for runtime in conn.execute(
                "SELECT drive_id,circuit_state,circuit_until FROM pan115_runtime_state"
            ):
                if (
                    runtime["drive_id"] == row["drive_id"] or runtime["circuit_state"] == "open"
                ) and runtime["circuit_until"]:
                    try:
                        due = max(due, batches._timestamp(runtime["circuit_until"]))
                    except ValueError:
                        pass
            conn.execute(
                "UPDATE wash_member SET state='waiting',reason='provider_wait',next_at=?,updated_at=? WHERE id=?",
                (due.isoformat(), stamp, row["id"]),
            )
            batches.event(
                conn, row["batch_id"], "waiting", {"reason": "provider_wait"}, member_id=row["id"]
            )
            return None
        token = str(uuid4())
        conn.execute(
            """UPDATE wash_member SET state='running',lease_token=?,lease_until=?,attempts=attempts+1,
            next_at=NULL,updated_at=? WHERE id=?""",
            (token, _lease_time(), stamp, row["id"]),
        )
        return dict(row, token=token)


def _member(conn, identifier, token):
    row = conn.execute(
        """SELECT m.*,g.active AS group_active,g.action,g.frozen_json AS group_json,g.drive_id,
        b.frozen_json AS batch_json,b.deadline_at,b.root_id,b.binding_version,b.goal
        FROM wash_member m JOIN wash_group g ON g.id=m.group_id JOIN wash_batch b ON b.id=m.batch_id
        WHERE m.id=? AND m.state='running' AND m.lease_token=? AND m.lease_until>? AND g.active=1""",
        (identifier, token, now().isoformat()),
    ).fetchone()
    if row is None:
        raise LeaseLost("换版执行权已变化")
    return row


def _lease(conn, identifier, token):
    with write_transaction(conn):
        row = _member(conn, identifier, token)
        conn.execute(
            "UPDATE wash_member SET lease_until=? WHERE id=? AND lease_token=?",
            (_lease_time(), identifier, token),
        )
        return row


def _marker(data):
    return data["manual_wash"], data["washLease"]


def _owner(conn, data):
    marker, token = _marker(data)
    member = _lease(conn, marker["member_id"], token)
    if (
        member["batch_id"],
        member["legacy_item_id"],
        member["asset_id"],
        member["version_id"],
        member["root_id"],
        member["binding_version"],
        member["goal"],
        member["deadline_at"],
    ) != (
        marker["batch_id"],
        data["id"],
        data["asset_id"],
        data["version_id"],
        data["root_id"],
        data["binding_version"],
        marker["goal"],
        marker["deadline_at"],
    ):
        raise LeaseLost("原批次或执行项已变化")
    return member


def _enabled():
    if not batches.execution_enabled(True):
        raise WaitForProvider("换版执行已暂停")


def _facts(conn, data, member):
    """Revalidate private exact receipts with this plan's own candidate ref."""
    marker, _ = _marker(data)
    frozen = json.loads(member["frozen_json"])
    group = json.loads(member["group_json"])
    if frozen.get("undo"):
        from app.application.manual_wash_followups import prepare_undo

        cfg = dict(
            source="filesystem", rootId=member["root_id"], bindingVersion=member["binding_version"]
        )
        actual = prepare_undo(conn, cfg, marker["folder"], member)
        if (
            actual["source"] != marker["source"]
            or not marker.get("undo")
            or actual["entry"] != data.get("restore")
        ):
            raise EvidenceChanged("还原授权已变化")
        return actual
    source = (
        frozen["source"]
        if member["action"] == "reuse"
        else json.loads(member["execution_json"])["source"]
    )
    req = WashWorkspaceRequest.model_validate(json.loads(member["batch_json"])["request"])
    if source != marker["source"] or req.goal != marker["goal"]:
        raise EvidenceChanged("候选或目标已变化")
    registered = conn.execute(
        "SELECT * FROM asset_root WHERE id=?", (member["root_id"],)
    ).fetchone()
    if (
        not registered
        or registered["binding_version"] != member["binding_version"]
        or registered["path"] != marker["folder"]
    ):
        raise EvidenceChanged("原媒体库绑定已变化")
    if planning.account_digest(conn, group["drive_id"]) != group["account"]:
        raise EvidenceChanged("原账号已变化")
    observation = json.loads(data["observation_json"])
    coords = observation["identity"]
    row = dict(
        id=data["asset_id"],
        version_id=data["version_id"],
        path=data["path"],
        sha256=observation["sha256"],
        kind=coords["kind"],
        tmdb_id=coords["tmdb_id"],
        season=coords.get("season"),
        episode=coords.get("episode"),
    )
    # No inference from a display alias. This is precisely the prior validated asset.
    if planning._ep(row["season"], row["episode"]) != frozen["episode"]:
        raise EvidenceChanged("剧集身份已变化")
    old = planning._current_file(conn, member["root_id"], member["binding_version"], row)
    if (
        old is None
        or old["ownership"] != "system"
        or upgrades._cloud_fact(conn, old["id"]) != frozen["old"]
        or planning.current_receipt_digest(conn, row) != frozen["old_receipt"]
        or planning.inspection_digest(conn, old["id"]) != frozen["old_inspection"]
    ):
        raise EvidenceChanged("原版或交付凭据已变化")
    fmt = planning._format(conn, old["id"])
    candidate = source["file"]
    if not fmt or asdict(fmt) != frozen["old_format"] or not planning._eligible(fmt, req.goal):
        raise EvidenceChanged("原版规格已变化")
    from app.application.manual_wash_followups import allowed_alternate

    measured = planning._format(conn, candidate["id"])
    alternate = allowed_alternate(conn, member["id"], source, fmt, measured, req.goal)
    if candidate["id"] != data["file_id"] or not (
        planning._matches(measured, req.goal, fmt) or alternate
    ):
        raise EvidenceChanged("候选规格不符合已确认目标")
    choices: dict[str, planning.Choice] = {}
    planning._reuse(
        conn,
        req,
        member["root_id"],
        {row["id"]: (frozen["episode"], old, fmt)},
        choices,
        reserved_by=data["id"],
        allow_observed_mismatch=alternate,
    )
    if not any(
        frozen["episode"] in choice.costs() and choice.proofs.get(frozen["episode"]) == source
        for choice in choices.values()
    ):
        raise EvidenceChanged("候选身份、云端或原始凭据已变化")
    return frozen


def _read_local(conn, data):
    marker, _ = _marker(data)
    root = conn.execute("SELECT * FROM asset_root WHERE id=?", (data["root_id"],)).fetchone()
    if (
        root is None
        or root["path"] != marker["folder"]
        or root["binding_version"] != data["binding_version"]
    ):
        raise EvidenceChanged("媒体库绑定已变化")
    with RootReader(Path(root["path"])) as reader:
        verify_binding(reader, dict(root))
        return reader.read(data["path"], 65536)


def _artifact(actual):
    return dict(
        sha256=sha256(actual.data).hexdigest(),
        size=actual.size,
        device=actual.device,
        inode=actual.inode,
        mtime_ns=actual.mtime_ns,
        ctime_ns=actual.ctime_ns,
    )


def _local_intent(conn, data, payload):
    marker, _ = _marker(data)
    records = conn.execute(
        """SELECT l.* FROM local_mutation_intent l
        JOIN wash_event e ON e.member_id=? AND e.event='local_authorized'
          AND json_extract(e.detail_json,'$.intentId')=l.id
        WHERE l.owner_id=? AND l.root_id=? AND l.binding_version=? AND l.path=?
          AND l.base_version_id=? AND l.operation='write'
          AND l.expected_sha256=? AND l.expected_size=? AND l.state IN ('prepared','applied')
        ORDER BY l.created_at DESC""",
        (
            marker["member_id"],
            data["id"],
            data["root_id"],
            data["binding_version"],
            data["path"],
            data["version_id"],
            sha256(payload.encode()).hexdigest(),
            len(payload.encode()),
        ),
    ).fetchall()
    return any(json.loads(row["before_json"]) == marker["artifact"] for row in records)


def validate_local(conn, data, actual, payload):
    marker, _ = _marker(data)
    if actual.data == payload.encode():
        if not _local_intent(conn, data, payload):
            raise EvidenceChanged("无法证明本次换版的 STRM 写入")
        return "new"
    if _artifact(actual) != marker["artifact"]:
        raise EvidenceChanged("原版 STRM 已变化")
    return "old"


def _payload(data):
    return build_strm_url(
        data["manual_wash"]["redirect"],
        data["dest"],
        data["new"]["pickcode"],
        data["new"]["drive_id"],
    )


def _required_operations(data):
    if data["manual_wash"].get("undo"):
        return set()
    source = PurePosixPath(data["new"]["path"])
    stage = str(source.with_name(PurePosixPath(data["dest"]).name))
    return {"rename", "move"} if stage != data["dest"] else {"rename"}


def _all_cloud_verified(conn, data):
    if data["manual_wash"].get("undo"):
        return (
            bool(
                conn.execute(
                    """SELECT 1 FROM wash_event WHERE member_id=? AND event='restore_verified'
               AND json_extract(detail_json,'$.itemId')=?""",
                    (data["manual_wash"]["member_id"], data["id"]),
                ).fetchone()
            )
            and not conn.execute(
                "SELECT 1 FROM cloud_operation WHERE plan_id=?", (data["id"],)
            ).fetchone()
        )
    rows = conn.execute(
        "SELECT action,state,request_json FROM cloud_operation WHERE plan_id=?", (data["id"],)
    ).fetchall()
    return {
        r["action"]
        for r in rows
        if r["state"] == "verified" and json.loads(r["request_json"]).get("sentAt")
    } == _required_operations(data)


def require_authority(conn, data, *, intent_id=None):
    """New write boundary, also run in the last-socket callback."""
    with write_transaction(conn):
        member = _owner(conn, data)
        _enabled()
        if batches._timestamp(member["deadline_at"]) <= now():
            raise AuthorityExpired("本次授权已到期")
        if batches.account_blocked(conn, member["drive_id"], now()):
            raise WaitForProvider("账号暂不可操作")
        _facts(conn, data, member)
        if validate_local(conn, data, _read_local(conn, data), _payload(data)) != "old":
            raise EvidenceChanged("原版已切换，不能再次操作云端")
        if intent_id is not None:
            if not _all_cloud_verified(conn, data):
                raise EvidenceChanged("云端精确操作未全部核实")
            row = conn.execute(
                "SELECT * FROM local_mutation_intent WHERE id=? AND owner_id=? AND state='prepared'",
                (intent_id, data["id"]),
            ).fetchone()
            if (
                not row
                or row["base_version_id"] != data["version_id"]
                or json.loads(row["before_json"]) != data["manual_wash"]["artifact"]
            ):
                raise EvidenceChanged("本次 STRM 写入前置凭据已变化")
            batches.event(
                conn,
                member["batch_id"],
                "local_authorized",
                {"intentId": intent_id},
                member_id=member["id"],
            )


def require_receipt_authority(conn, data):
    # Reconcile a previously authorized, actually applied local sidecar
    # even if its deadline later expires; this makes no new physical write.
    _owner(conn, data)
    if not _all_cloud_verified(conn, data) or not _local_intent(conn, data, _payload(data)):
        raise EvidenceChanged("缺少已发操作或本地写入凭据")


def finish_member(conn, data, version, at):
    marker, token = _marker(data)
    # Cloud FID, size and code were independently reobserved after the
    # journaled move; carry only the prior actual header evidence to the
    # new fingerprint. No new file read or claimed specs.
    previous = marker["source_fingerprint"]
    current = current_fingerprint(conn, data["file_id"])
    if not current:
        raise EvidenceChanged("新版本文件指纹无效")
    conn.execute(
        """INSERT OR IGNORE INTO media_specs_evidence(file_id,fingerprint,payload_sha256,method,tracks_json,observed_at)
        SELECT file_id,?,payload_sha256,method,tracks_json,? FROM media_specs_evidence
        WHERE file_id=? AND fingerprint=? AND method IN ('inspected_header_v1','hdr10_static_v1','coded_dimensions_v1')""",
        (current, at, data["file_id"], previous),
    )
    if (
        conn.execute(
            """UPDATE wash_member SET state='completed',receipt_id=?,reason=NULL,
        lease_token=NULL,lease_until=NULL,next_at=NULL,updated_at=?
        WHERE id=? AND batch_id=? AND lease_token=? AND state='running' AND legacy_item_id=?""",
            (data["id"], at, marker["member_id"], marker["batch_id"], token, data["id"]),
        ).rowcount
        != 1
    ):
        raise LeaseLost("换版回执所有者已变化")
    batches.event(
        conn,
        marker["batch_id"],
        "completed",
        {"receiptId": data["id"], "newVersion": version},
        member_id=marker["member_id"],
        at=at,
    )
    batches._release_groups(conn, marker["batch_id"])


def _stage(conn, engine, claim):
    cfg, folder = _ctx(engine)
    with write_transaction(conn):
        live = _member(conn, claim["id"], claim["token"])
        if live["action"] == "acquire" and json.loads(live["group_json"])["target"] != cfg.get(
            "manualWashTarget"
        ):
            raise EvidenceChanged("原获取目录已变化")
        if live["legacy_item_id"]:
            row = conn.execute(
                "SELECT plan_json FROM organize_plan WHERE id=? AND intent='manual_wash' AND state IN ('authorized','executing','uncertain')",
                (live["legacy_item_id"],),
            ).fetchone()
            if row is None:
                raise EvidenceChanged("已冻结执行计划不存在")
            data = json.loads(row["plan_json"])
        else:
            if batches._timestamp(live["deadline_at"]) <= now():
                raise AuthorityExpired("本次授权已到期")
            original = json.loads(live["frozen_json"])
            undo = bool(original.get("undo"))
            if undo:
                from app.application.manual_wash_followups import prepare_undo

                verified = prepare_undo(conn, cfg, folder, live)
                prepared = dict(
                    evidence=verified,
                    goal=live["goal"],
                    candidate=verified["source"]["file"],
                    root_id=live["root_id"],
                )
            elif live["action"] == "acquire":
                from importlib import import_module

                manual_wash_acquisition = import_module("app.application.manual_wash_acquisition")
                prepared = manual_wash_acquisition.prepare_acquired_member(
                    conn, cfg, folder, live["id"], worker_ready=True
                )
            else:
                prepared = batches.prepare_existing_member(
                    conn, cfg, folder, live["id"], worker_ready=True
                )
            frozen = prepared["evidence"]
            goal = prepared["goal"]
            req = WashWorkspaceRequest.model_validate(json.loads(live["batch_json"])["request"])
            height, codec, dynamic = planning.GOALS[goal]
            # Legacy policy is descriptive here; the actual condition uses
            # exact format proof above and in every physical-write fence.
            policy = upgrades.Policy.model_validate(
                dict(
                    kind=req.kind,
                    tmdbId=req.tmdbId,
                    season=req.season,
                    resolution=height,
                    codec=codec,
                    dynamic=["HDR" if dynamic == "HDR10" else dynamic],
                )
            )
            run, item = str(uuid4()), str(uuid4())
            candidate = prepared["candidate"]
            asset = next(
                (
                    r
                    for r in upgrades.assets(conn, prepared["root_id"])
                    if r["id"] == live["asset_id"]
                ),
                None,
            )
            if not asset or asset["current_version_id"] != live["version_id"]:
                raise EvidenceChanged("原版已变化")
            conn.execute(
                "INSERT INTO upgrade_run VALUES(?,?,NULL,NULL,?,'preview',1,?)",
                (run, prepared["root_id"], policy.model_dump_json(), now().isoformat()),
            )
            conn.execute(
                "INSERT INTO upgrade_item VALUES(?,?,?,?,?,NULL,'review','upgrade')",
                (item, run, live["asset_id"], live["version_id"], candidate["id"]),
            )
            spec, _ = upgrades._spec_evidence(conn, candidate["id"], candidate["original_path"])
            if not undo:
                upgrades.freeze_options(
                    conn,
                    item,
                    asset,
                    [
                        dict(
                            fileId=candidate["id"],
                            path=candidate["path"],
                            size=candidate["size"],
                            reason="upgrade",
                            **spec,
                        )
                    ],
                )
            source = (
                frozen["source"]
                if live["action"] == "reuse"
                else json.loads(live["execution_json"])["source"]
            )
            marker = dict(
                member_id=live["id"],
                batch_id=live["batch_id"],
                lease_token=claim["token"],
                goal=goal,
                deadline_at=live["deadline_at"],
                source=source,
                artifact=frozen["artifact"],
                folder=folder,
                redirect=engine.config.redirectBaseURL,
                source_fingerprint=current_fingerprint(conn, candidate["id"]),
                undo=undo,
            )
            replacement.authorize(
                conn,
                run,
                1,
                [dict(id=item, versionId=live["version_id"], fileId=candidate["id"])],
                prepared["root_id"],
                manual_wash=marker,
                restore=frozen["entry"] if undo else None,
            )
            if (
                undo
                and conn.execute(
                    "UPDATE recycle_entry SET state='restoring',version=version+1 WHERE id=? AND version=? AND state=?",
                    (frozen["entry"], frozen["entry_version"], frozen["entry_state"]),
                ).rowcount
                != 1
            ):
                raise EvidenceChanged("原版保护已变化")
            conn.execute(
                "UPDATE wash_member SET legacy_item_id=? WHERE id=? AND lease_token=?",
                (item, live["id"], claim["token"]),
            )
            data = json.loads(
                conn.execute("SELECT plan_json FROM organize_plan WHERE id=?", (item,)).fetchone()[
                    0
                ]
            )
            batches.event(conn, live["batch_id"], "staged", {"itemId": item}, member_id=live["id"])
        if (
            data["manual_wash"]["folder"] != folder
            or data["manual_wash"]["redirect"] != engine.config.redirectBaseURL
        ):
            raise EvidenceChanged("原媒体库设置已变化")
        conn.execute(
            "UPDATE organize_plan SET state='executing' WHERE id=? AND intent='manual_wash'",
            (data["id"],),
        )
        conn.execute("UPDATE upgrade_item SET state='executing' WHERE id=?", (data["id"],))
        data["washLease"] = claim["token"]
        return data


def _read_gate(conn, data, *, observe=False):
    with write_transaction(conn):
        member = _owner(conn, data)
        _enabled()
        if batches._timestamp(member["deadline_at"]) <= now():
            raise AuthorityExpired("本次授权到期，不再读取网盘")
        if batches.account_blocked(conn, member["drive_id"], now()):
            raise WaitForProvider("账号暂不可操作")
        if not observe:
            require_authority(conn, data)
        elif (
            planning.account_digest(conn, member["drive_id"])
            != json.loads(member["group_json"])["account"]
        ):
            raise EvidenceChanged("原账号已变化，不能核对原请求")


def _authorize_member_read(conn, data):
    """Count real queued GET attempts durably, including retry and restart."""
    with write_transaction(conn):
        _read_gate(conn, data, observe=True)
        member = _owner(conn, data)
        saved = json.loads(member["execution_json"] or "{}")
        count = int(saved.get("physicalGetAttempts", 0))
        if count >= MAX_MEMBER_LIFETIME_GETS:
            raise WashLifetimeReadLimit("本集网盘核对次数已达上限")
        saved["physicalGetAttempts"] = count + 1
        conn.execute(
            "UPDATE wash_member SET execution_json=? WHERE id=? AND lease_token=?",
            (json.dumps(saved), member["id"], data["washLease"]),
        )


async def _directory(conn, client, data, path, *, observe=False):
    parsed = PurePosixPath(path)
    if (
        not parsed.is_absolute()
        or str(parsed) != path
        or ".." in parsed.parts
        or not parsed.name
        or chr(92) in path
        or chr(0) in path
    ):
        raise EvidenceChanged("云端路径不安全")
    parent = str(parsed.parent)
    _read_gate(conn, data, observe=observe)
    cid = await client._get_dir_id(parent, fresh=True)
    _read_gate(conn, data, observe=observe)
    if not cid or cid == "0":
        raise EvidenceChanged("不能核对根目录或未绑定目录")
    rows = await client.list_bound_directory(parent, cid, max_items=MAX_DIRECTORY_FILES + 1)
    _read_gate(conn, data, observe=observe)
    if (
        len(rows) > MAX_DIRECTORY_FILES
        or len({f.id for f in rows}) != len(rows)
        or any(f.parent_id != cid or str(PurePosixPath(f.path).parent) != parent for f in rows)
    ):
        raise EvidenceChanged("目录过大或文件身份不唯一，保留原版")
    return cid, rows


def _exact(rows, expected):
    matching = [f for f in rows if f.id == expected["id"] and not f.is_directory]
    return (
        len(matching) == 1
        and {
            "id": matching[0].id,
            "path": matching[0].path,
            "name": matching[0].name,
            "size": matching[0].size,
            "pickcode": matching[0].pickcode,
        }
        == expected
    )


async def _verify(conn, client, data, file, path, *, observe=False):
    cid, rows = await _directory(conn, client, data, path, observe=observe)
    if not _exact(rows, replacement.proof(file, path)):
        raise EvidenceChanged("实际文件身份、大小或路径不符")
    return cid, rows


def _journal(conn, data, action):
    return conn.execute(
        "SELECT * FROM cloud_operation WHERE id=?", (data["id"] + "/" + action,)
    ).fetchone()


def _send_once(conn, data, action, source, target, cid):
    with write_transaction(conn):
        require_authority(conn, data)
        row = _journal(conn, data, action)
        saved = json.loads(row["request_json"]) if row else {}
        if (
            not row
            or row["state"] != "submitting"
            or saved.get("sentAt")
            or (saved.get("source"), saved.get("target"), saved.get("cid")) != (source, target, cid)
        ):
            raise LeaseLost("云端操作已经发出或请求已变化")
        saved["sentAt"] = now().isoformat()
        conn.execute(
            "UPDATE cloud_operation SET request_json=? WHERE id=? AND state='submitting'",
            (json.dumps(saved), row["id"]),
        )
        marker, _ = _marker(data)
        batches.event(
            conn,
            marker["batch_id"],
            "cloud_issued",
            {"action": action},
            member_id=marker["member_id"],
        )


async def _mutate(conn, client, data, action, source, target):
    previous = _journal(conn, data, action)
    if previous and previous["state"] == "verified":
        return
    request = json.loads(previous["request_json"]) if previous else None
    if request and (request["source"], request["target"]) != (source, target):
        raise EvidenceChanged("持久云端操作范围已变化")
    if request and request.get("unfencedResult"):
        raise WaitForProvider("原操作发出边界无法核实")
    if request and request.get("sentAt"):
        # Timeout/crash after the durable send boundary: observe only this
        # exact original operation, never call rename/move a second time.
        try:
            cid, _ = await _verify(conn, client, data, data["new"], target, observe=True)
        except EvidenceChanged as exc:
            raise WaitForProvider("原操作仍待核实") from exc
        if cid != request["cid"]:
            raise EvidenceChanged("原目标目录已变化")
    else:
        require_authority(conn, data)
        source_cid, source_rows = await _verify(conn, client, data, data["new"], source)
        if PurePosixPath(source).parent == PurePosixPath(target).parent:
            cid, rows = source_cid, source_rows
        else:
            cid, rows = await _directory(conn, client, data, target)
        if any(f.path.casefold() == target.casefold() for f in rows):
            raise EvidenceChanged("目标已存在")
        # Within this prewrite fence, the same freshly bound directory
        # listing also proves the old file. Never reuse across a write.
        old_path = data["old"]["path"]
        old_parent = PurePosixPath(old_path).parent
        if old_parent == PurePosixPath(target).parent:
            if not _exact(rows, replacement.proof(data["old"], old_path)):
                raise EvidenceChanged("原版文件身份已变化")
        elif old_parent == PurePosixPath(source).parent:
            if not _exact(source_rows, replacement.proof(data["old"], old_path)):
                raise EvidenceChanged("原版文件身份已变化")
        else:
            await _verify(conn, client, data, data["old"], old_path)
        with write_transaction(conn):
            require_authority(conn, data)
            if previous:
                if request is None or request["cid"] != cid:
                    raise EvidenceChanged("原目标目录已变化")
            else:
                conn.execute(
                    "INSERT INTO cloud_operation VALUES(?,?,?,'submitting',?,?)",
                    (
                        data["id"] + "/" + action,
                        data["id"],
                        action,
                        json.dumps(dict(source=source, target=target, cid=cid)),
                        now().isoformat(),
                    ),
                )
        if getattr(client, "wash_fence_supported", False) is not True:
            raise EvidenceChanged("云盘客户端未支持写入授权边界")

        def send():
            _send_once(conn, data, action, source, target, cid)

        if action == "rename":
            await client.rename_file(
                data["new"]["fid"], PurePosixPath(target).name, authorize_send=send
            )
        else:
            await client.move_file_id(data["new"]["fid"], cid, authorize_send=send)
        row = _journal(conn, data, action)
        if not json.loads(row["request_json"]).get("sentAt"):
            # An integration protocol violation is never authorization to
            # resend a possibly issued provider action.
            with write_transaction(conn):
                _owner(conn, data)
                conn.execute(
                    """UPDATE cloud_operation SET request_json=json_set(request_json,'$.sentAt',?,'$.unfencedResult',1)
                    WHERE id=? AND state='submitting'""",
                    (now().isoformat(), row["id"]),
                )
            raise WaitForProvider("客户端未核实发出边界")
        try:
            bound, _ = await _verify(conn, client, data, data["new"], target, observe=True)
        except EvidenceChanged as exc:
            raise WaitForProvider("原操作仍待核实") from exc
        if bound != cid:
            raise EvidenceChanged("实际文件目录已变化")
    with write_transaction(conn):
        _owner(conn, data)
        row = _journal(conn, data, action)
        if row is None or not json.loads(row["request_json"]).get("sentAt"):
            raise EvidenceChanged("原操作凭据缺失")
        conn.execute("UPDATE cloud_operation SET state='verified' WHERE id=?", (row["id"],))


def _issued(conn, item):
    if not item:
        return False
    return bool(
        conn.execute(
            """SELECT 1 FROM cloud_operation WHERE plan_id=? AND json_extract(request_json,'$.sentAt') IS NOT NULL
        UNION ALL SELECT 1 FROM local_mutation_intent l JOIN wash_event e ON json_extract(e.detail_json,'$.intentId')=l.id
        WHERE l.owner_id=? AND e.event='local_authorized' LIMIT 1""",
            (item, item),
        ).fetchone()
    )


def _defer(conn, claim, reason, delay):
    with write_transaction(conn):
        row = _member(conn, claim["id"], claim["token"])
        issued = _issued(conn, row["legacy_item_id"])
        pending = (
            row["legacy_item_id"]
            and conn.execute(
                """SELECT 1 FROM cloud_operation WHERE plan_id=? AND state='submitting'
               AND json_extract(request_json,'$.sentAt') IS NOT NULL""",
                (row["legacy_item_id"],),
            ).fetchone()
        )
        if batches._timestamp(row["deadline_at"]) <= now():
            if issued or pending:
                _stop_ambiguous_locked(conn, row, claim)
            else:
                _fail_unused_locked(conn, row, claim, "authorization_expired")
            return
        if pending or issued:
            progress = json.loads(row["execution_json"] or "{}")
            attempts = int(progress.get("originalObservationFailures", 0)) + 1
            progress["originalObservationFailures"] = attempts
            conn.execute(
                "UPDATE wash_member SET execution_json=? WHERE id=?",
                (json.dumps(progress), row["id"]),
            )
            if attempts > len(OBSERVE_BACKOFF_MINUTES):
                _stop_ambiguous_locked(conn, row, claim)
                return
            delay = max(delay, OBSERVE_BACKOFF_MINUTES[attempts - 1] * 60)
            reason = "original_request_unknown"
        due = not_before(now(), delay).isoformat()
        # Never shorten existing delays, including lengthy provider Retry-After.
        if row["next_at"] and row["next_at"] > due:
            due = row["next_at"]
        conn.execute(
            """UPDATE wash_member SET state='waiting',reason=?,lease_token=NULL,lease_until=NULL,
            next_at=?,updated_at=? WHERE id=? AND lease_token=?""",
            (reason, due, now().isoformat(), row["id"], claim["token"]),
        )
        if row["legacy_item_id"]:
            conn.execute(
                "UPDATE organize_plan SET state='uncertain' WHERE id=? AND intent='manual_wash'",
                (row["legacy_item_id"],),
            )
            conn.execute(
                "UPDATE upgrade_item SET state='uncertain',reason=? WHERE id=?",
                (reason, row["legacy_item_id"]),
            )
        batches.event(conn, row["batch_id"], "waiting", {"reason": reason}, member_id=row["id"])


def _stop_ambiguous_locked(conn, row, claim):
    # No automatic network reads after the signed period or bounded checks.
    # Keep the original uncertain plan, active candidate ref and journal.
    # Old and new authorize routes continue to reject the reserved asset.
    at = now().isoformat()
    if row["legacy_item_id"]:
        conn.execute(
            "UPDATE organize_plan SET state='uncertain' WHERE id=? AND intent='manual_wash'",
            (row["legacy_item_id"],),
        )
        conn.execute(
            "UPDATE upgrade_item SET state='uncertain',reason='original_request_unconfirmed' WHERE id=?",
            (row["legacy_item_id"],),
        )
        if conn.execute(
            "SELECT 1 FROM cloud_operation WHERE plan_id=? AND json_extract(request_json,'$.sentAt') IS NOT NULL",
            (row["legacy_item_id"],),
        ).fetchone():
            conn.execute(
                """UPDATE cloud_file SET state='unknown' WHERE state='candidate'
                AND id=(SELECT file_id FROM upgrade_item WHERE id=?)""",
                (row["legacy_item_id"],),
            )
    conn.execute(
        """UPDATE wash_member SET state='failed',reason='original_request_unconfirmed',
        lease_token=NULL,lease_until=NULL,next_at=NULL,updated_at=? WHERE id=? AND lease_token=?""",
        (at, row["id"], claim["token"]),
    )
    batches.event(
        conn,
        row["batch_id"],
        "original_observation_stopped",
        {"reservationRetained": True},
        member_id=row["id"],
        at=at,
    )
    batches._release_groups(conn, row["batch_id"])


def _stop_ambiguous(conn, claim):
    with write_transaction(conn):
        _stop_ambiguous_locked(conn, _member(conn, claim["id"], claim["token"]), claim)


def _fail_unused_locked(conn, row, claim, reason):
    if _issued(conn, row["legacy_item_id"]):
        return False  # An uncertain original operation must not be released.
    if row["legacy_item_id"]:
        identifier = row["legacy_item_id"]
        conn.execute(
            "UPDATE organize_plan SET state='cancelled',version=version+1 WHERE id=? AND intent='manual_wash'",
            (identifier,),
        )
        conn.execute(
            "UPDATE upgrade_item SET state='cancelled',reason=? WHERE id=?",
            (reason, identifier),
        )
        conn.execute(
            "UPDATE upgrade_run SET state='cancelled',version=version+1 WHERE id=(SELECT run_id FROM upgrade_item WHERE id=?)",
            (identifier,),
        )
        conn.execute(
            "UPDATE cloud_file_reference SET active=0 WHERE kind='upgrade' AND owner=?",
            (identifier,),
        )
        frozen = json.loads(row["frozen_json"])
        if frozen.get("undo"):
            conn.execute(
                """UPDATE recycle_entry SET state=?,version=version+1
                WHERE id=? AND version=? AND state='restoring'""",
                (
                    frozen.get("entry_state", "protected"),
                    frozen["entry"],
                    frozen["entry_version"] + 1,
                ),
            )
            if reason == "protected_file_unavailable":
                conn.execute(
                    "UPDATE cloud_file SET state='unknown' WHERE id=? AND state='protected'",
                    (frozen["source"]["file"]["id"],),
                )
    conn.execute(
        """UPDATE wash_member SET state='failed',reason=?,lease_token=NULL,lease_until=NULL,
        next_at=NULL,updated_at=? WHERE id=? AND lease_token=?""",
        (reason, now().isoformat(), row["id"], claim["token"]),
    )
    batches.event(conn, row["batch_id"], "failed", {"reason": reason}, member_id=row["id"])
    batches._release_groups(conn, row["batch_id"])
    return True


def _fail_unused(conn, claim, reason):
    with write_transaction(conn):
        return _fail_unused_locked(conn, _member(conn, claim["id"], claim["token"]), claim, reason)


def _settle_known_unapplied(conn, claim, reason):
    """Settle a cloud-only partial attempt without a new cloud/local write.

    All issued operations have an exact verified result. Candidate path may
    have moved, so retain an observation and mark its metadata unknown;
    do not make that candidate silently eligible in a new wash or recycle.
    """
    with write_transaction(conn):
        row = _member(conn, claim["id"], claim["token"])
        item = row["legacy_item_id"]
        if not item:
            return False
        if conn.execute(
            "SELECT 1 FROM wash_event WHERE member_id=? AND event='local_authorized'", (row["id"],)
        ).fetchone():
            return False
        plan = conn.execute(
            "SELECT plan_json FROM organize_plan WHERE id=? AND intent='manual_wash'", (item,)
        ).fetchone()
        if plan is None:
            return False
        data = json.loads(plan["plan_json"])
        data["washLease"] = claim["token"]
        issued = [
            r
            for r in conn.execute(
                "SELECT * FROM cloud_operation WHERE plan_id=? ORDER BY created_at,id", (item,)
            )
            if json.loads(r["request_json"]).get("sentAt")
        ]
        if not issued or any(r["state"] != "verified" for r in issued):
            return False
        try:
            if validate_local(conn, data, _read_local(conn, data), _payload(data)) != "old":
                return False
        except (OSError, ValueError):
            return False
        latest = next((r for r in issued if r["action"] == "move"), issued[-1])
        observed = json.loads(latest["request_json"])["target"]
        if upgrades._cloud_fact(conn, data["file_id"]) != data["manual_wash"]["source"]["file"]:
            return False
        at = now().isoformat()
        conn.execute(
            "UPDATE cloud_file SET state='unknown',observed_at=? WHERE id=?", (at, data["file_id"])
        )
        conn.execute(
            """INSERT INTO cloud_file_observation(file_id,path,evidence_json,observed_at)
            VALUES(?,?,?,?)""",
            (data["file_id"], observed, json.dumps({"wash": item, "lastVerifiedOnly": True}), at),
        )
        conn.execute(
            "UPDATE cloud_file_reference SET active=0 WHERE kind='upgrade' AND owner=?", (item,)
        )
        conn.execute(
            "UPDATE organize_plan SET state='cancelled',version=version+1 WHERE id=? AND intent='manual_wash'",
            (item,),
        )
        conn.execute(
            "UPDATE upgrade_item SET state='cancelled',reason=? WHERE id=?", (reason, item)
        )
        conn.execute(
            "UPDATE upgrade_run SET state='cancelled',version=version+1 WHERE id=(SELECT run_id FROM upgrade_item WHERE id=?)",
            (item,),
        )
        conn.execute(
            """UPDATE wash_member SET state='failed',reason=?,lease_token=NULL,lease_until=NULL,
            next_at=NULL,updated_at=? WHERE id=? AND lease_token=?""",
            (reason, at, row["id"], claim["token"]),
        )
        batches.event(
            conn,
            row["batch_id"],
            "failed",
            {"reason": reason, "candidateHeld": True},
            member_id=row["id"],
        )
        batches._release_groups(conn, row["batch_id"])
        return True


async def step(engine):
    conn = engine.conn
    if not available(conn) or not batches.execution_enabled(True):
        return False
    cfg, folder = _ctx(engine)
    if not cfg.get("rootId") or not folder:
        return False
    if batches.settle_expired_unused(conn, cfg):
        return True
    from app.application.manual_wash_followups import settle_reviews

    if settle_reviews(conn, cfg, folder, True):
        return True
    claim = _claim(conn, cfg)
    if claim is None:
        return False
    try:
        data = _stage(conn, engine, claim)
        # If a process stopped after the local write, settle that original
        # receipt without issuing another remote read/write or local write.
        local = validate_local(conn, data, _read_local(conn, data), _payload(data))
        if local == "new":
            await filesystem_work(
                conn, lambda: None, lambda own, stop: replacement.publish(own, engine.config, data)
            )
            return True
        from app.application.manual_wash_acquisition import provider_for
        from app.services.wash_request_fence import read_budget

        client = provider_for(engine, data["old"]["drive_id"])
        if getattr(client, "wash_fence_supported", False) is not True:
            raise EvidenceChanged("云盘客户端未支持写入授权边界")
        with read_budget(MAX_MEMBER_GETS, lambda: _authorize_member_read(conn, data)):
            if not data["manual_wash"].get("undo"):
                source = PurePosixPath(data["new"]["path"])
                stage = str(source.with_name(PurePosixPath(data["dest"]).name))
                await _mutate(conn, client, data, "rename", str(source), stage)
                if stage != data["dest"]:
                    await _mutate(conn, client, data, "move", stage, data["dest"])
            require_authority(conn, data)
            try:
                _, rows = await _verify(conn, client, data, data["new"], data["dest"])
            except EvidenceChanged as error:
                if data["manual_wash"].get("undo"):
                    raise RestoreSourceUnavailable("受保护的原版文件未核实") from error
                raise
            old_path = data["old"]["path"]
            if PurePosixPath(old_path).parent == PurePosixPath(data["dest"]).parent:
                if not _exact(rows, replacement.proof(data["old"], old_path)):
                    raise EvidenceChanged("原版文件身份已变化")
            else:
                await _verify(conn, client, data, data["old"], old_path)
            if data["manual_wash"].get("undo"):
                with write_transaction(conn):
                    require_authority(conn, data)
                    marker, _ = _marker(data)
                    batches.event(
                        conn,
                        marker["batch_id"],
                        "restore_verified",
                        {"itemId": data["id"]},
                        member_id=marker["member_id"],
                    )
        await filesystem_work(
            conn, lambda: None, lambda own, stop: replacement.publish(own, engine.config, data)
        )
    except asyncio.CancelledError:
        # Leave its durable lease/issued marker intact. A later owner may
        # observe that same request after the lease, never submit it again.
        raise
    except LeaseLost:
        pass  # The new owner is authoritative.
    except AuthorityExpired:
        if not _fail_unused(conn, claim, "authorization_expired") and not _settle_known_unapplied(
            conn, claim, "authorization_expired"
        ):
            _stop_ambiguous(conn, claim)
    except InventoryUnavailable:
        _defer(conn, claim, "inventory_wait", READ_RETRY_SECONDS)
    except (
        Pan115CircuitOpenError,
        Pan115RiskError,
        Pan115TransientError,
        httpx.TimeoutException,
        httpx.NetworkError,
        TimeoutError,
    ) as error:
        hint = getattr(error, "retry_after", None)
        _defer(conn, claim, "provider_wait", max(READ_RETRY_SECONDS, hint or 0))
    except WashReadBudgetExceeded:
        _defer(conn, claim, "execution_wait", 600)
    except WaitForProvider:
        _defer(conn, claim, "provider_wait", READ_RETRY_SECONDS)
    except WashLifetimeReadLimit:
        if not _fail_unused(conn, claim, "read_limit_reached") and not _settle_known_unapplied(
            conn, claim, "read_limit_reached"
        ):
            _stop_ambiguous(conn, claim)
    except RestoreSourceUnavailable:
        if not _fail_unused(conn, claim, "protected_file_unavailable"):
            _stop_ambiguous(conn, claim)
    except (EvidenceChanged, batches.WashConflict, ValueError):
        if not _fail_unused(conn, claim, "evidence_changed") and not _settle_known_unapplied(
            conn, claim, "evidence_changed"
        ):
            _defer(conn, claim, "original_request_unknown", 3600)
    except Exception as exc:
        logger.warning("manual wash member execution deferred (%s)", type(exc).__name__)
        _defer(conn, claim, "execution_wait", READ_RETRY_SECONDS)
    return True
