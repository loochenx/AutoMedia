"""Exact one-source acquisition for a signed manual wash batch, never a general download API.

Persist the legacy acquisition + transfer in the consent transaction. Only the
owning group's worker can spend it. Legacy transfer completion alone cannot stage
a replacement: match the scoped receipt, the current STRM and inspected tracks.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import asdict
from datetime import timedelta
import json
from pathlib import PurePosixPath
import re
import sqlite3
from uuid import uuid4

import httpx

from app.application import acquisition, manual_wash as planning, manual_wash_batches as batches
from app.application import upgrade_acquisition as legacy
from app.contracts.manual_wash import WashWorkspaceRequest
from app.repositories import write_transaction
from app.retry_after import not_before
from app.services import wash_request_fence
from app.services.pan115 import Pan115Client
from app.services.library_inventory import InventoryUnavailable

LEASE = timedelta(minutes=10)
INTERVAL = timedelta(minutes=2)
# At most six original-receipt checks; not one read every two minutes forever.
OBSERVE_BACKOFF_MINUTES = (10, 30, 120, 360, 720)


def context(engine):
    cfg = dict(engine.config.inventory or {})
    try:
        cfg["manualWashTarget"] = legacy.isolated_temp_root(
            getattr(engine.config, "tempDir", None), getattr(engine.config, "targetDir", None)
        )
    except ValueError:
        cfg["manualWashTarget"] = None
    folder = engine.config.localMediaRoot or ""
    cfg["manualWashFolder"] = folder
    return cfg, folder


def provider_for(engine, drive_id):
    # Do not silently fall back to an unpaced adapter or to the old unjournalled
    # ensure_dir_id path. All actual calls go through the same official account.
    drive, client = engine.drive(drive_id)
    if (
        drive.get("kind") != "pan115"
        or drive.get("id") != drive_id
        or not isinstance(client, Pan115Client)
        or client.instance_id != drive_id
        or client._directory_conn is not engine.conn
        or not getattr(client, "wash_fence_supported", False)
    ):
        raise ValueError("当前账号不支持精确获取")
    return client


def _strict_file(file):
    return (
        isinstance(file, dict)
        and isinstance(file.get("fid"), str)
        and re.fullmatch(r"[1-9][0-9]{0,19}", file["fid"]) is not None
        and type(file.get("size")) is int
        and file["size"] > 0
    )


def _selection(conn, group, now, *, tickets):
    entries = group["members"]
    selected = [entry["source"]["member"] for entry in entries]
    if not group["target"] or group["action"] != "acquire" or not 1 <= len(selected) <= 40:
        raise ValueError("无可用获取目录或精确范围")
    if any(
        not _strict_file(m["file"])
        or m.get("automatic_rule")
        or m["file"] != e["source"]["file"]
        or m["drive_id"] != group["drive_id"]
        or m["version_id"] != e["version_id"]
        for m, e in zip(selected, entries, strict=True)
    ):
        raise ValueError("实际文件选择或账号不准确")
    if group["additional_bytes"] != sum(m["file"]["size"] for m in selected):
        raise ValueError("实际获取体积已变化")
    for entry, m in zip(entries, selected, strict=True):
        if not conn.execute(
            "SELECT 1 FROM upgrade_item WHERE id=? AND asset_id=? AND version_id=?",
            (m["item_id"], entry["asset_id"], entry["version_id"]),
        ).fetchone():
            raise ValueError("来源未绑定到原集")
        if tickets:
            p = entry["source"]
            t = conn.execute(
                "SELECT * FROM upgrade_acquisition_preview WHERE id=?", (p["ticket_id"],)
            ).fetchone()
            if (
                not t
                or t["expires_at"] != p["ticket_expires"]
                or batches._timestamp(t["expires_at"]) <= now
            ):
                raise ValueError("清单已过期")
            full = legacy._members(json.loads(t["scope_json"]))
            if full.count(m) != 1 or legacy._hash(full) != p["manifest_hash"]:
                raise ValueError("清单已变化")
    return legacy._select_members(conn, selected)


def admissible(conn, group, now):
    if not legacy.enabled() or not {"execution_json", "lease_until"}.issubset(
        r[1] for r in conn.execute("PRAGMA table_info(wash_member)")
    ):
        return False
    try:
        chosen, _ = _selection(conn, group, now, tickets=True)
        return not legacy._other_transfer(conn, chosen[0])
    except (ValueError, KeyError, TypeError):
        return False


def assert_permission_owner(conn, members, wash_group_id=None):
    from app.application.wash_reservations import reservation_predicate

    assets = {m["item_id"] for m in members}
    owners: set[str] = set()
    for item in assets:
        owners.update(
            r[0]
            for r in conn.execute(
                f"""SELECT wm.group_id FROM wash_member wm JOIN upgrade_item i ON i.asset_id=wm.asset_id
               WHERE i.id=? AND {reservation_predicate("wm")}""",
                (item,),
            )
        )
    owners.update(
        r[0]
        for r in conn.execute(
            """SELECT id FROM wash_group WHERE action='acquire' AND active=1 AND drive_id=? AND share_hash=?""",
            (members[0]["drive_id"], members[0]["share_hash"]),
        )
    )
    if wash_group_id is None:
        if owners:
            raise ValueError("该来源或在库版本属于已确认的换版")
        return
    group = conn.execute("SELECT * FROM wash_group WHERE id=?", (wash_group_id,)).fetchone()
    if (
        not group
        or not conn.in_transaction
        or group["transfer_id"]
        or owners != {wash_group_id}
        or [e["source"]["member"] for e in json.loads(group["frozen_json"])["members"]] != members
    ):
        raise ValueError("不能复用其他批次的许可")


def bind_permission(conn, group_id, group, now):
    if not conn.in_transaction:
        raise ValueError("获取必须绑定同一授权事务")
    selected, url = _selection(conn, group, now, tickets=True)
    key = legacy._insert_permission(conn, selected, url, group["target"], wash_group_id=group_id)
    conn.execute(
        "UPDATE wash_group SET transfer_id=? WHERE id=? AND transfer_id IS NULL", (key, group_id)
    )
    # Never consume unrelated preview members. A reused ticket remains non-authoritative;
    # legacy dedup checks the durable exact ownership, including across restart.


def settle_unissued(conn, batch_id):
    for r in conn.execute(
        """SELECT g.transfer_id FROM wash_group g JOIN upgrade_acquisition a
           ON a.id=g.transfer_id AND a.state='authorized' JOIN transfer_job t ON t.id=a.transfer_id
           AND t.state='pending' AND t.submitted_at IS NULL WHERE g.batch_id=? AND g.action='acquire'
           AND NOT EXISTS (SELECT 1 FROM wash_member m WHERE m.group_id=g.id
             AND m.state IN ('queued','running','waiting','review'))""",
        (batch_id,),
    ).fetchall():
        conn.execute("UPDATE upgrade_acquisition SET state='cancelled' WHERE id=?", (r[0],))
        conn.execute("UPDATE transfer_job SET state='cancelled' WHERE id=?", (r[0],))


def authorize_owner(conn, key, guard, phase):
    group = conn.execute(
        "SELECT id FROM wash_group WHERE action='acquire' AND transfer_id=?", (key,)
    ).fetchone()
    if group:
        if not isinstance(guard, Owner) or guard.conn is not conn or guard.gid != group["id"]:
            raise ValueError("获取仅可由其原换版批次执行")
        guard.validate(phase)
    elif guard is not None:
        raise ValueError("批次未绑定原获取")


class Owner:
    def __init__(self, engine, gid, token):
        self.engine, self.conn, self.gid, self.token = engine, engine.conn, gid, token
        self.sent = False
        self.reads = self.share_pages = 0

    def validate(self, phase):
        cfg, folder = context(self.engine)
        now = batches.now_utc()
        group = self.conn.execute(
            """SELECT g.*, b.deadline_at,b.frozen_json AS intent,b.root_id,b.binding_version,
                     a.state AS op_state,a.scope_json,t.url,t.selected_file_ids_json,t.submitted_at,t.state AS transfer_state,
                     t.target_dir,t.drive_id AS transfer_drive,t.share_hash AS transfer_share,t.provider_next_check_at
                 FROM wash_group g JOIN wash_batch b ON b.id=g.batch_id JOIN upgrade_acquisition a ON a.id=g.transfer_id
                 AND a.transfer_id=g.transfer_id JOIN transfer_job t ON t.id=a.transfer_id
                 WHERE g.id=? AND g.active=1 AND g.action='acquire' AND g.lease_token=?
                   AND julianday(g.lease_until)>julianday(?)""",
            (self.gid, self.token, now.isoformat()),
        ).fetchone()
        if not group:
            raise RuntimeError("换版执行租约已变化")
        # Every outbound phase, including receipt observation and coordinator
        # queue waits, is inside the original consent deadline.
        if batches._timestamp(group["deadline_at"]) <= now:
            raise ValueError("换版授权已到期")
        frozen = json.loads(group["frozen_json"])
        request = WashWorkspaceRequest.model_validate(json.loads(group["intent"])["request"])
        if (
            not batches.execution_enabled(
                getattr(self.engine, "manual_wash_worker_ready", False) is True
            )
            or not legacy.enabled()
        ):
            raise RuntimeError("执行暂停")
        if batches.account_blocked(
            self.conn, group["drive_id"], now
        ) or acquisition.future_provider_deadline(group["provider_next_check_at"]):
            raise RuntimeError("等待账号或原请求恢复")
        if (
            batches._root(cfg) != (group["root_id"], group["binding_version"])
            or planning.account_digest(self.conn, group["drive_id"]) != frozen["account"]
            or cfg.get("manualWashTarget") != frozen["target"]
        ):
            raise ValueError("原媒体库、账号或暂存目录已变化")
        chosen = [e["source"]["member"] for e in frozen["members"]]
        target = PurePosixPath(frozen["target"])
        if (
            legacy._members(json.loads(group["scope_json"])) != chosen
            or json.loads(group["selected_file_ids_json"]) != [m["file"]["fid"] for m in chosen]
            or group["transfer_drive"] != frozen["drive_id"]
            or group["transfer_share"] != chosen[0]["share_hash"]
            or group["target_dir"] != str(target.parent / "洗版候选" / target.name)
            or any(not _strict_file(m["file"]) for m in chosen)
        ):
            raise ValueError("原获取与冻结范围不一致")
        if phase != "observe":
            _, url = _selection(self.conn, frozen, now, tickets=False)
            if url != group["url"] or legacy._other_transfer(
                self.conn, chosen[0], group["transfer_id"]
            ):
                raise ValueError("来源已有其他获取")
            active = self.conn.execute(
                "SELECT frozen_json,state,legacy_item_id FROM wash_member WHERE group_id=?",
                (self.gid,),
            ).fetchall()
            if (
                len(active) != len(chosen)
                or any(m["state"] != "waiting" or m["legacy_item_id"] for m in active)
                or Counter(batches.digest(json.loads(m["frozen_json"])) for m in active)
                != Counter(batches.digest(e) for e in frozen["members"])
            ):
                raise ValueError("授权集数已变化")
            for e in frozen["members"]:
                batches.current_input(self.conn, *batches._root(cfg), folder, request, e)
            if phase == "send" and (group["op_state"] != "authorized" or group["submitted_at"]):
                raise ValueError("请求已消耗")
            if phase == "consumed" and (
                group["op_state"] != "observe_only"
                or not group["submitted_at"]
                or group["transfer_state"] != "submitting"
            ):
                raise ValueError("原请求未确认")
        elif group["op_state"] != "observe_only":
            raise ValueError("原请求不可核查")
        # Local proof reads themselves take time; do not allow a long
        # validation to pass a different deadline than the first check.
        if batches._timestamp(group["deadline_at"]) <= batches.now_utc():
            raise ValueError("换版授权已到期")
        return group, chosen

    def http(self, drive, method, path, kwargs):
        if method == "GET":
            phase = self.phase()
            row, _ = self.validate(phase)
            target = PurePosixPath(acquisition.batch_path(row["target_dir"], row["transfer_id"]))
            allowed = {str(target)}
            if phase == "send":
                allowed.update(str(p) for p in target.parents if str(p) != "/")
            params = kwargs.get("params") or {}
            if drive != row["drive_id"] or self.reads >= 48:
                raise ValueError("超出本次账号或读取上限")
            self.reads += 1
            if path == "/files/getid" and params.get("path") in allowed:
                return
            if path == "/files":
                listing = wash_request_fence.listed_directory()
                limit = str(params.get("limit", ""))
                if (
                    listing
                    and listing[0] in allowed
                    and listing[1] == params.get("cid")
                    and listing[1] not in ("", "0")
                    and params.get("offset") == "0"
                    and limit.isascii()
                    and limit.isdigit()
                    and 1 <= int(limit) <= 50
                ):
                    return
            if (
                path == "/history/receive_list"
                and phase == "observe"
                and params == {"offset": "0", "limit": "100"}
            ):
                return
            if phase == "send" and path in {"/share/snap", "/webapi/share/snap"}:
                share, code = Pan115Client._share_credentials(row["url"])
                if (
                    params.get("share_code") == share
                    and params.get("receive_code") == code
                    and self.share_pages < 8
                    and params.get("limit") == "100"
                ):
                    self.share_pages += 1
                    return
            raise ValueError("不读取其他来源、根目录或超额分页")
        if (
            method == "POST"
            and path in {"/share/receive", "/webapi/share/receive"}
            and not self.sent
        ):
            row, selected = self.validate("consumed")
            binding = self.conn.execute(
                "SELECT cid FROM transfer_target_binding WHERE transfer_id=?", (row["transfer_id"],)
            ).fetchone()
            share, code = Pan115Client._share_credentials(row["url"])
            if (
                drive != row["drive_id"]
                or not binding
                or kwargs.get("data")
                != {
                    "share_code": share,
                    "receive_code": code,
                    "cid": binding["cid"],
                    "file_id": ",".join(m["file"]["fid"] for m in selected),
                }
            ):
                raise ValueError("分享实际请求不属于本批")
            self.sent = True
            return
        if method == "POST" and path == "/files/add":
            row, _ = self.validate("send")
            data = kwargs.get("data") or {}
            target = PurePosixPath(acquisition.batch_path(row["target_dir"], row["transfer_id"]))
            possible = {str(target), *(str(p) for p in target.parents if str(p) != "/")}
            if drive == row["drive_id"] and any(
                self.conn.execute(
                    "SELECT 1 FROM cloud_directory_intent WHERE drive_id=? AND path=? AND parent_cid=? AND cid IS NULL",
                    (drive, p, data.get("pid")),
                ).fetchone()
                for p in possible
                if PurePosixPath(p).name == data.get("cname")
            ):
                return
        raise ValueError("超出本次换版许可，未再次提交")

    def pin_receipt(self, receipt):
        # Unknown submission can be recovered by verified history, not by
        # names in a directory. Across observations require the very same
        # remote operation ID. The original two-sample rule still applies.
        if (
            not self.conn.in_transaction
            or not isinstance(receipt, str)
            or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", receipt)
        ):
            return False
        return bool(
            self.conn.execute(
                """UPDATE wash_group SET observed_receipt_id=? WHERE id=? AND lease_token=?
               AND (observed_receipt_id IS NULL OR observed_receipt_id=?)""",
                (receipt, self.gid, self.token, receipt),
            ).rowcount
        )

    def phase(self):
        row = self.conn.execute(
            "SELECT a.state FROM wash_group g JOIN upgrade_acquisition a ON a.id=g.transfer_id WHERE g.id=?",
            (self.gid,),
        ).fetchone()
        return "send" if row and row[0] == "authorized" else "observe"


def _received_source(conn, cfg, folder, live, *, allow_mismatch):
    old = json.loads(live["frozen_json"])
    req = WashWorkspaceRequest.model_validate(json.loads(live["batch_json"])["request"])
    group = json.loads(live["group_json"])
    root, binding = batches._root(cfg)
    if (
        (root, binding) != (live["root_id"], live["binding_version"])
        or planning.account_digest(conn, group["drive_id"]) != group["account"]
        or group["target"] != cfg.get("manualWashTarget")
    ):
        raise batches.WashConflict("原账号或媒体库变化")
    current, fmt = batches.current_input(conn, root, binding, folder, req, old)
    results: dict = {}
    planning._reuse(
        conn,
        req,
        root,
        {old["asset_id"]: (old["episode"], current, fmt)},
        results,
        allow_observed_mismatch=allow_mismatch,
    )
    proofs = [
        p
        for choice in results.values()
        if (p := choice.proofs.get(old["episode"]))
        and p["acquisition_id"] == p["transfer_id"] == live["transfer_id"]
        and p["member"] == old["source"]["member"]
    ]
    if len(proofs) != 1:
        raise batches.WashConflict("未核实该集的原获取凭据")
    source = proofs[0]
    got = planning._format(conn, source["file"]["id"])
    return old, group, req, source, fmt, got


def _live(conn, member):
    return conn.execute(
        """SELECT m.*,g.action,g.active,g.frozen_json AS group_json,g.drive_id,g.transfer_id,
                             b.frozen_json AS batch_json,b.root_id,b.binding_version,b.goal,b.deadline_at
                      FROM wash_member m JOIN wash_group g ON g.id=m.group_id JOIN wash_batch b ON b.id=m.batch_id
                      WHERE m.id=? AND g.action='acquire'""",
        (member,),
    ).fetchone()


def prepare_acquired_member(conn, cfg, folder, member_id, *, worker_ready):
    if not conn.in_transaction or not batches.execution_enabled(worker_ready):
        raise batches.WashConflict("换版未授权")
    live = _live(conn, member_id)
    now = batches.now_utc()
    if (
        not live
        or not live["active"]
        or live["state"] not in {"queued", "running", "waiting"}
        or live["receipt_id"]
        or batches._timestamp(live["deadline_at"]) <= now
        or batches.account_blocked(conn, live["drive_id"], now)
    ):
        raise batches.WashConflict("本集暂不可切换")
    from app.application.manual_wash_followups import allowed_alternate

    old, group, req, source, fmt, got = _received_source(
        conn, cfg, folder, live, allow_mismatch=True
    )
    saved = conn.execute(
        "SELECT * FROM wash_acquisition_evidence WHERE member_id=?",
        (member_id,),
    ).fetchone()
    if (
        not saved
        or not (
            planning._matches(got, req.goal, fmt)
            if saved["result"] == "matched"
            else allowed_alternate(conn, member_id, source, fmt, got, req.goal)
        )
        or json.loads(saved["source_json"]) != source
        or saved["cloud_file_id"] != source["file"]["id"]
        or saved["transfer_id"] != live["transfer_id"]
        or batches._current_legacy_busy(conn, old, source["file"])
    ):
        raise batches.WashConflict("候选或凭据已变化")
    return dict(
        batch_id=live["batch_id"],
        member_id=member_id,
        root_id=live["root_id"],
        binding_version=live["binding_version"],
        deadline_at=live["deadline_at"],
        goal=req.goal,
        current=old["old"],
        candidate=source["file"],
        evidence={**old, "source": source},
        group=group,
    )


def _set(conn, member, state, reason):
    now = batches.now_utc().isoformat()
    if conn.execute(
        """UPDATE wash_member SET state=?,reason=?,updated_at=? WHERE id=? AND legacy_item_id IS NULL
           AND state IN ('queued','waiting') AND (state!=? OR reason IS NOT ?)""",
        (state, reason, now, member["id"], state, reason),
    ).rowcount:
        batches.event(conn, member["batch_id"], reason or state, member_id=member["id"], at=now)


def acceptable_mismatch(current, observed, goal):
    """Only offer a real gain with a proved, non-downgrading difference.

    For v1 the one supported exception is 4K HEVC SDR rather than requested
    HDR10, from an existing SDR file. Never approve unknown HDR, inferior
    dimensions/depth, another codec, or a no-op same-format replacement.
    """
    if goal != "4k_hdr10_hevc" or observed is None or current is None:
        return False
    return (
        observed.dynamic == current.dynamic == "SDR"
        and (current.resolution < 2160 or (current.resolution == 2160 and current.codec != "H.265"))
        and planning._matches(
            observed.__class__(**{**asdict(observed), "dynamic": "HDR10"}), goal, current
        )
    )


def _handoff(engine, gid, state):
    conn = engine.conn
    cfg, folder = context(engine)
    for row in conn.execute(
        """SELECT m.id FROM wash_member m WHERE m.group_id=? AND m.state='waiting'
                 AND m.legacy_item_id IS NULL AND NOT EXISTS
                 (SELECT 1 FROM wash_acquisition_evidence e WHERE e.member_id=m.id)""",
        (gid,),
    ).fetchall():
        m = _live(conn, row[0])
        if state in {"blocked", "cancelled"}:
            _set(conn, m, "failed", "acquisition_scope_changed")
            continue
        if state != "candidate":
            continue
        if batches._timestamp(m["deadline_at"]) <= batches.now_utc():
            _set(conn, m, "failed", "authorization_expired")
            continue
        try:
            old, _, req, source, fmt, got = _received_source(
                conn, cfg, folder, m, allow_mismatch=True
            )
        except InventoryUnavailable:
            _set(conn, m, "waiting", "inventory_wait")
            continue
        except (ValueError, KeyError, TypeError):
            _set(conn, m, "failed", "acquired_identity_unconfirmed")
            continue
        # Reserve the proven cloud identity even while its track evidence is
        # unavailable. This is explicitly NOT a staging signal (no $.source).
        conn.execute(
            """UPDATE wash_member SET execution_json=json_set(COALESCE(execution_json,'{}'),
                        '$.received.file.id',?) WHERE id=?""",
            (source["file"]["id"], m["id"]),
        )
        # Generic HDR cannot prove a conflict against HDR10. Weak/unknown
        # tracks are not a genuine manual decision and never become consent.
        if got is None or (got.dynamic == "HDR" and planning.GOALS[req.goal][2] == "HDR10"):
            _set(conn, m, "waiting", "acquired_specs_unverified")
            continue
        result = "matched" if planning._matches(got, req.goal, fmt) else "mismatch"
        if result == "mismatch" and not acceptable_mismatch(fmt, got, req.goal):
            _set(conn, m, "failed", "acquired_not_an_upgrade")
            continue
        facts = {"expected": req.goal, "measured": asdict(got), "original": old["old_format"]}
        conn.execute(
            "INSERT INTO wash_acquisition_evidence VALUES(?,?,?,?,?,?,?)",
            (
                m["id"],
                source["transfer_id"],
                source["file"]["id"],
                batches.canonical(source),
                batches.canonical(facts),
                result,
                batches.now_utc().isoformat(),
            ),
        )
        conn.execute(
            """UPDATE wash_member SET execution_json=json_set(COALESCE(execution_json,'{}'),
                  '$.source',json(?),'$.specs',json(?)) WHERE id=?""",
            (batches.canonical(source), batches.canonical(facts), m["id"]),
        )
        _set(
            conn,
            m,
            "queued" if result == "matched" else "review",
            "acquired_verified" if result == "matched" else "acquired_specs_mismatch",
        )


def _finish_without_switch(conn, gid, bid, reason):
    # Only the *wash* ends. The "possibly issued" original transfer/receipt
    # stays reserved and is never reclassified as a failed/unsent operation.
    for member in conn.execute(
        """SELECT * FROM wash_member WHERE group_id=? AND state IN ('waiting','queued')
          AND legacy_item_id IS NULL AND receipt_id IS NULL""",
        (gid,),
    ).fetchall():
        _set(conn, member, "failed", reason)
    batches._release_groups(conn, bid)


def _claim(engine):
    conn = engine.conn
    now = batches.now_utc()
    cfg, _ = context(engine)
    with write_transaction(conn):
        from app.application.manual_wash_discovery import source_check_running

        if source_check_running(conn, now):
            return None
        # W3A owns member leases; do not execute against a partial migration.
        if not {"lease_until", "execution_json"}.issubset(
            r[1] for r in conn.execute("PRAGMA table_info(wash_member)")
        ):
            return None
        # Even a very long provider Retry-After must not keep a manual wash
        # apparently running after its deadline. This step is entirely local.
        expired = conn.execute(
            """SELECT g.id,g.batch_id,a.state FROM wash_group g JOIN wash_batch b ON b.id=g.batch_id
                 JOIN upgrade_acquisition a ON a.id=g.transfer_id
                WHERE b.root_id=? AND b.binding_version=? AND g.active=1 AND g.action='acquire'
                  AND a.state IN ('authorized','observe_only') AND julianday(b.deadline_at)<=julianday(?)
                  AND (g.lease_until IS NULL OR julianday(g.lease_until)<=julianday(?))
                ORDER BY b.deadline_at,g.id LIMIT 1""",
            (*batches._root(cfg), now.isoformat(), now.isoformat()),
        ).fetchone()
        if expired:
            _finish_without_switch(
                conn,
                expired["id"],
                expired["batch_id"],
                "original_receipt_unconfirmed"
                if expired["state"] == "observe_only"
                else "authorization_expired",
            )
            return expired, None
        row = conn.execute(
            """SELECT g.id,g.transfer_id,g.drive_id,a.state,b.id AS batch_id FROM wash_group g
               JOIN wash_batch b ON b.id=g.batch_id AND b.root_id=? AND b.binding_version=?
               JOIN upgrade_acquisition a ON a.id=g.transfer_id JOIN transfer_job t ON t.id=a.transfer_id
               WHERE g.action='acquire' AND g.active=1
               AND (g.next_at IS NULL OR julianday(g.next_at)<=julianday(?))
               AND (a.next_check_at IS NULL OR julianday(a.next_check_at)<=julianday(?))
               AND (t.provider_next_check_at IS NULL OR julianday(t.provider_next_check_at)<=julianday(?))
               AND NOT EXISTS(SELECT 1 FROM wash_group x WHERE julianday(x.lease_until)>julianday(?))
               AND NOT EXISTS(SELECT 1 FROM wash_member x WHERE julianday(x.lease_until)>julianday(?))
               AND EXISTS(SELECT 1 FROM wash_member m WHERE m.group_id=g.id AND m.state IN ('queued','waiting')
                   AND m.legacy_item_id IS NULL AND NOT EXISTS(SELECT 1 FROM wash_acquisition_evidence e WHERE e.member_id=m.id))
               ORDER BY COALESCE(g.next_at,b.consent_at),g.id LIMIT 1""",
            (*batches._root(cfg), *[now.isoformat()] * 5),
        ).fetchone()
        if not row:
            return None
        if row["state"] in {"authorized", "observe_only"} and batches.account_blocked(
            conn, row["drive_id"], now
        ):
            # Preserve queued cancellation and do not touch the provider or issue an
            # operation just because an account-wide circuit is open.
            deadlines = [
                r[0]
                for r in conn.execute(
                    "SELECT circuit_until FROM pan115_runtime_state WHERE drive_id=? OR circuit_state='open'",
                    (row["drive_id"],),
                )
            ]
            due = acquisition.future_provider_deadline((now + INTERVAL).isoformat(), *deadlines)
            conn.execute("UPDATE wash_group SET next_at=? WHERE id=?", (due, row["id"]))
            return None
        token = str(uuid4())
        conn.execute(
            "UPDATE wash_group SET lease_token=?,lease_until=?,next_at=? WHERE id=?",
            (token, (now + LEASE).isoformat(), (now + INTERVAL).isoformat(), row["id"]),
        )
        for m in conn.execute(
            "SELECT * FROM wash_member WHERE group_id=? AND state='queued' AND legacy_item_id IS NULL AND NOT EXISTS (SELECT 1 FROM wash_acquisition_evidence e WHERE e.member_id=wash_member.id)",
            (row["id"],),
        ).fetchall():
            _set(conn, m, "waiting", "checking_original_acquisition")
        return row, Owner(engine, row["id"], token)


async def step(engine) -> bool:
    """At most one due exact batch; never sweep the remote account or start a playback probe."""
    if (
        not batches.execution_enabled(getattr(engine, "manual_wash_worker_ready", False) is True)
        or not legacy.enabled()
    ):
        return False
    conn = engine.conn
    claim = _claim(engine)
    if claim is None:
        return False
    row, guard = claim
    if guard is None:
        return True
    due = None
    try:
        state = row["state"]
        if state in {"authorized", "observe_only"}:
            guard.validate("send" if state == "authorized" else "observe")
            client = provider_for(engine, row["drive_id"])
            with wash_request_fence.scope(guard.http):
                state = await legacy.advance(conn, row["transfer_id"], client, wash_guard=guard)
        with write_transaction(conn):
            if conn.execute(
                "SELECT 1 FROM wash_group WHERE id=? AND lease_token=?", (guard.gid, guard.token)
            ).fetchone():
                _handoff(engine, guard.gid, state)
                batches._release_groups(conn, row["batch_id"])
    except InventoryUnavailable:
        # A preceding member may have invalidated the local inventory. Wait
        # for its normal publication; neither an identity failure nor a retry.
        with write_transaction(conn):
            for m in conn.execute(
                "SELECT * FROM wash_member WHERE group_id=? AND state='waiting'",
                (guard.gid,),
            ).fetchall():
                _set(conn, m, "waiting", "inventory_wait")
    except (ValueError, RuntimeError, OSError, httpx.HTTPError, sqlite3.IntegrityError) as exc:
        delay = getattr(exc, "retry_after", None)
        if isinstance(delay, (float, int)) and delay > 0:
            due = not_before(batches.now_utc(), delay).isoformat()
        # Never abandon a consumed permission. An expired/changed pre-submit
        # binding, on the other hand, must terminate without a remote request.
        if isinstance(exc, ValueError):
            with write_transaction(conn):
                if conn.execute(
                    """SELECT 1 FROM wash_group WHERE id=? AND lease_token=?""",
                    (guard.gid, guard.token),
                ).fetchone():
                    if conn.execute(
                        """UPDATE upgrade_acquisition SET state='blocked' WHERE id=? AND state='authorized'""",
                        (row["transfer_id"],),
                    ).rowcount:
                        conn.execute(
                            "UPDATE transfer_job SET state='cancelled' WHERE id=? AND state='pending'",
                            (row["transfer_id"],),
                        )
                        _handoff(engine, guard.gid, "blocked")
                        batches._release_groups(conn, row["batch_id"])
    finally:
        with write_transaction(conn):
            pending = conn.execute(
                """SELECT g.observation_attempts FROM wash_group g JOIN upgrade_acquisition a ON a.id=g.transfer_id
                    WHERE g.id=? AND g.active=1 AND g.lease_token=? AND a.state='observe_only'""",
                (guard.gid, guard.token),
            ).fetchone()
            if pending and row["state"] == "observe_only":
                attempts = pending[0] + 1
                conn.execute(
                    "UPDATE wash_group SET observation_attempts=? WHERE id=? AND lease_token=?",
                    (attempts, guard.gid, guard.token),
                )
                if attempts > len(OBSERVE_BACKOFF_MINUTES):
                    _finish_without_switch(
                        conn, guard.gid, row["batch_id"], "original_receipt_unconfirmed"
                    )
                else:
                    due = acquisition.future_provider_deadline(
                        due,
                        (
                            batches.now_utc()
                            + timedelta(minutes=OBSERVE_BACKOFF_MINUTES[attempts - 1])
                        ).isoformat(),
                    )
            conn.execute(
                """UPDATE wash_group SET lease_until=NULL,lease_token=NULL,
                     next_at=CASE WHEN ?>COALESCE(next_at,'') THEN ? ELSE next_at END
                     WHERE id=? AND lease_token=?""",
                (due, due, guard.gid, guard.token),
            )
    return True
