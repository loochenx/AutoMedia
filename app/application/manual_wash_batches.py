"""Stateless preview, durable exact consent and queue for manual batches.

Only an explicitly installed, safety-gated executor may consume this queue.
This module never calls a provider, changes a STRM, activates a legacy organize
plan, or changes a rule. For an approved acquisition it reserves one unsent
transfer atomically with the owning group; only that group can submit it.
"""

from __future__ import annotations

import base64
from collections import Counter
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import hmac
import json
import os
import secrets
import sqlite3
from typing import Any
from uuid import uuid4

from app.application import manual_wash as planning, upgrades, replacement
from app.contracts.manual_wash import (
    WashBatchMember,
    WashBatchPage,
    WashBatchReceipt,
    WashBatchState,
    WashCancel,
    WashCancelReceipt,
    WashConsent,
    WashCounts,
    WashPreview,
    WashPreviewRequest,
    WashPreviewUnavailable,
    WashWorkspaceRequest,
)
from app.repositories import write_transaction
from app.security import SecurityManager
from app.services.library_inventory import FilesystemLibrary

ACTIVE = ("queued", "running", "waiting", "review")
MAX_MEMBERS = 1000
MAX_GROUPS = 40
PREVIEW_TTL = timedelta(minutes=10)
# Explicit independent runtime gate; legacy enable is not consent for batches.
ENV_SWITCH = "AUTOMEDIA_ENABLE_MANUAL_WASH"
TOKEN_PURPOSE = b"automedia-manual-wash-preview-v1\0"


class WashConflict(ValueError):
    pass


class WashMissing(LookupError):
    pass


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def digest(value: Any) -> str:
    return sha256(canonical(value).encode()).hexdigest()


def preview_key() -> bytes:
    # Domain separation and password rotation invalidate old preview tickets.
    # Existing instance key is created during normal application startup.
    return SecurityManager().manual_wash_preview_key()


def _encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode().rstrip("=")


def _decode(value: str) -> bytes:
    if not value or not value.isascii():
        raise ValueError
    raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    if _encode(raw) != value:
        raise ValueError
    return raw


def _signed(payload: dict) -> str:
    body = _encode(canonical(payload).encode())
    return body + "." + _encode(hmac.digest(preview_key(), TOKEN_PURPOSE + body.encode(), "sha256"))


def _parsed(token: str) -> dict:
    try:
        body, mac = token.split(".")
        actual = _decode(mac)
        expected = hmac.digest(preview_key(), TOKEN_PURPOSE + body.encode("ascii"), "sha256")
        if not hmac.compare_digest(actual, expected):
            raise ValueError
        result = json.loads(_decode(body))
        if (
            not isinstance(result, dict)
            or result.get("v") != 1
            or set(result)
            != {"v", "nonce", "root", "binding", "command", "expires", "deadline", "admissible"}
        ):
            raise ValueError
        return result
    except (AttributeError, TypeError, ValueError, UnicodeError):
        raise WashConflict("确认已变化，请重新预览") from None


def _timestamp(value: str) -> datetime:
    result = datetime.fromisoformat(value)
    if result.tzinfo is None:
        raise ValueError("invalid timestamp")
    return result.astimezone(timezone.utc)


def _root(config: dict) -> tuple[str, int]:
    root, binding = config.get("rootId"), config.get("bindingVersion")
    if (
        config.get("source") != "filesystem"
        or not isinstance(root, str)
        or not root
        or type(binding) is not int
        or binding <= 0
    ):
        raise WashConflict("媒体库绑定已变化，请重新预览")
    return root, binding


def execution_enabled(worker_ready: bool) -> bool:
    # No existing worker advertises readiness until the dispatcher is
    # installed, reviewed and tested. Never enqueue unserviceable work.
    return (
        worker_ready
        and os.getenv(ENV_SWITCH) == "1"
        and replacement.enabled()
        and os.getenv("AUTOMEDIA_PAUSE_UPGRADES") != "1"
    )


def account_blocked(conn: sqlite3.Connection, drive_id: str, now: datetime) -> bool:
    """Respect persisted risk and full deadline (no truncation or early retry).

    A risk-open account suspends new wash writes globally. An ordinary
    transient deadline/credential error suspends its specific account.
    """
    for row in conn.execute("SELECT * FROM pan115_runtime_state"):
        if row["drive_id"] != drive_id and row["circuit_state"] != "open":
            continue
        if row["drive_id"] == drive_id and row["credential_valid"] == 0:
            return True
        if row["circuit_until"]:
            try:
                if _timestamp(row["circuit_until"]) > now:
                    return True
            except ValueError:
                return True
        elif row["circuit_state"] == "open":
            return True
    return False


def _current_legacy_busy(conn, member, candidate):
    from app.application.wash_reservations import legacy_busy

    return legacy_busy(conn, member["asset_id"], candidate)


def _active_conflict(conn, member, candidate):
    from app.application.wash_reservations import active_conflict

    return active_conflict(conn, member["asset_id"], candidate)


def unavailable(
    conn,
    projection: planning.Projection,
    cmd: WashPreviewRequest,
    worker_ready: bool,
    now: datetime,
) -> WashPreviewUnavailable | None:
    groups = projection.frozen["groups"]
    if not groups and any(
        member.reason
        in {"active_batch", "original_request_unconfirmed", "original_receipt_unconfirmed"}
        for member in projection.view.plan.retainedMembers
    ):
        return "active_batch"
    if (
        not projection.frozen["complete"]
        or not (1 <= len(groups) <= MAX_GROUPS)
        or not (1 <= len(projection.view.plan.episodeKeys) <= MAX_MEMBERS)
    ):
        return "insufficient_evidence"
    if projection.view.plan.additionalBytes > cmd.maxAdditionalBytes:
        return "budget_exceeded"
    if not execution_enabled(worker_ready):
        return "execution_disabled"
    from app.application import manual_wash_acquisition as intake

    if any(g["action"] == "acquire" and not intake.admissible(conn, g, now) for g in groups):
        return "acquisition_not_ready"
    for group in groups:
        if account_blocked(conn, group["drive_id"], now):
            return "account_blocked"
        for member in group["members"]:
            if _active_conflict(
                conn, member, {**member["source"]["file"], "drive_id": group["drive_id"]}
            ):
                return "active_batch"
    return None


def prepare(
    conn, cmd: WashPreviewRequest, cfg: dict, folder: str, worker_ready: bool
) -> WashPreview:
    root, binding = _root(cfg)
    projection = planning.projection(conn, cmd.workspace, cfg, folder)
    if cmd.workspace.goal is None or projection.view.planHash != cmd.expectedPlanHash:
        raise WashConflict("方案已变化，请重新预览")
    now = now_utc()
    expires, deadline = now + PREVIEW_TTL, now + timedelta(hours=cmd.deadlineHours)
    reason = unavailable(conn, projection, cmd, worker_ready, now)
    payload: dict[str, Any] = dict(
        admissible=reason is None,
        v=1,
        nonce=secrets.token_hex(32),
        root=root,
        binding=binding,
        command=cmd.model_dump(),
        expires=expires.isoformat(),
        deadline=deadline.isoformat(),
    )
    # No full evidence or provider path in the token, only the signed
    # canonical public request and its exact private projection hash.
    token = _signed(payload)
    return WashPreview(
        previewId=token,
        intentHash=digest(payload),
        expiresAt=payload["expires"],
        deadlineAt=payload["deadline"],
        workspace=projection.view,
        maxAdditionalBytes=cmd.maxAdditionalBytes,
        protectionUntil=None,
        canConfirm=reason is None,
        unavailableReason=reason,
    )


def event(conn, batch_id, name, detail=None, member_id=None, at=None):
    conn.execute(
        "INSERT INTO wash_event(batch_id,member_id,event,detail_json,created_at) VALUES(?,?,?,?,?)",
        (batch_id, member_id, name, canonical(detail or {}), at or now_utc().isoformat()),
    )


def _batch(conn, cfg, identifier):
    root, binding = _root(cfg)
    row = conn.execute(
        "SELECT * FROM wash_batch WHERE id=? AND root_id=? AND binding_version=?",
        (identifier, root, binding),
    ).fetchone()
    if row is None:
        raise WashMissing("未找到本次换版记录")
    return row


def _operation(conn, cfg, operation_id, action, payload_hash=None):
    root, binding = _root(cfg)
    row = conn.execute(
        """SELECT o.*,b.root_id,b.binding_version FROM wash_operation o JOIN wash_batch b ON b.id=o.batch_id
        WHERE o.id=?""",
        (operation_id,),
    ).fetchone()
    if row is None:
        if conn.execute(
            "SELECT 1 FROM wash_review_operation WHERE id=?", (operation_id,)
        ).fetchone():
            raise WashConflict("操作标识已使用")
        return None
    if (row["root_id"], row["binding_version"], row["action"]) != (root, binding, action) or (
        payload_hash is not None and row["payload_hash"] != payload_hash
    ):
        raise WashConflict("操作标识已使用，请重新核对")
    return row["batch_id"]


def _record_operation(conn, op, batch, action, proof, now, *, result=None):
    conn.execute(
        """INSERT INTO wash_operation(id,batch_id,action,payload_hash,created_at,result_json)
           VALUES(?,?,?,?,?,?)""",
        (
            op,
            batch,
            action,
            proof,
            now.isoformat(),
            canonical(result) if result is not None else None,
        ),
    )


def authorize(
    conn, cmd: WashConsent, cfg: dict, folder: str, worker_ready: bool
) -> WashBatchReceipt:
    # Serialize read/validate/consume under BEGIN IMMEDIATE. Even an expired
    # replay of an already accepted operation may read its durable receipt.
    root, binding = _root(cfg)
    proof = digest(cmd.model_dump())
    with write_transaction(conn):
        found = _operation(conn, cfg, cmd.operationId, "confirm", proof)
        if found:
            return get(conn, cfg, found)
        payload = _parsed(cmd.previewId)
        if not isinstance(payload["command"], dict) or "workspace" not in payload["command"]:
            raise WashConflict("确认用途已变化")
        if digest(payload) != cmd.intentHash or (payload["root"], payload["binding"]) != (
            root,
            binding,
        ):
            raise WashConflict("确认范围已变化，请重新预览")
        existing = conn.execute(
            "SELECT id,intent_hash FROM wash_batch WHERE nonce=?", (payload["nonce"],)
        ).fetchone()
        now = now_utc()
        if existing is not None:
            # Same signed intent submitted with a new operation ID: same batch,
            # never a second grant, even if the old preview is now expired.
            if existing["intent_hash"] != cmd.intentHash:
                raise WashConflict("确认已变化")
            _batch(conn, cfg, existing["id"])
            _record_operation(conn, cmd.operationId, existing["id"], "confirm", proof, now)
            return get(conn, cfg, existing["id"])
        if (
            payload["admissible"] is not True
            or _timestamp(payload["expires"]) <= now
            or _timestamp(payload["deadline"]) <= now
        ):
            raise WashConflict("确认已过期，请重新预览")
        request = WashPreviewRequest.model_validate(payload["command"])
        projection = planning.projection(conn, request.workspace, cfg, folder)
        if request.workspace.goal is None or projection.view.planHash != request.expectedPlanHash:
            raise WashConflict("方案已变化，请重新预览")
        reason = unavailable(conn, projection, request, worker_ready, now)
        if reason is not None:
            raise WashConflict("当前方案不可执行，请重新核对")
        # Time can pass while re-reading local STRM facts inside the lock.
        now = now_utc()
        if _timestamp(payload["expires"]) <= now:
            raise WashConflict("确认已过期，请重新预览")
        batch_id = str(uuid4())
        req = request.workspace
        conn.execute(
            "INSERT INTO wash_batch VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                batch_id,
                root,
                binding,
                req.kind,
                req.tmdbId,
                req.scope,
                req.season,
                req.goal,
                req.mode,
                payload["nonce"],
                cmd.intentHash,
                canonical(projection.frozen),
                request.maxAdditionalBytes,
                projection.view.plan.additionalBytes,
                now.isoformat(),
                payload["deadline"],
            ),
        )
        for group in projection.frozen["groups"]:
            # Exactly one selected source/account group; no expansion after consent.
            anchor = group["members"][0]["source"]
            group_id = str(uuid4())
            conn.execute(
                "INSERT INTO wash_group(id,batch_id,source_id,drive_id,share_hash,action,frozen_json,transfer_id,active) VALUES(?,?,?,?,?,?,?,?,1)",
                (
                    group_id,
                    batch_id,
                    group["source_id"],
                    group["drive_id"],
                    anchor["member"]["share_hash"],
                    group["action"],
                    canonical(group),
                    anchor.get("transfer_id"),
                ),
            )
            for member in group["members"]:
                conn.execute(
                    """INSERT INTO wash_member(
                    id,batch_id,group_id,episode_key,asset_id,version_id,candidate_file_id,frozen_json,state,updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,'queued',?)""",
                    (
                        str(uuid4()),
                        batch_id,
                        group_id,
                        member["episode"],
                        member["asset_id"],
                        member["version_id"],
                        member["source"]["file"].get("id"),
                        canonical(member),
                        now.isoformat(),
                    ),
                )
            if group["action"] == "acquire":
                from app.application.manual_wash_acquisition import bind_permission

                bind_permission(conn, group_id, group, now)
        _record_operation(conn, cmd.operationId, batch_id, "confirm", proof, now)
        event(conn, batch_id, "authorized", {"intentHash": cmd.intentHash}, at=now.isoformat())
        return get(conn, cfg, batch_id)


def _aggregate(counts: Counter) -> WashBatchState:
    if counts["running"]:
        return "running"
    if counts["waiting"] or counts["review"]:
        return "waiting"
    if counts["queued"]:
        return (
            "queued"
            if not (counts["completed"] or counts["failed"] or counts["cancelled"])
            else "running"
        )
    if counts["completed"]:
        return "partial" if counts["failed"] or counts["cancelled"] else "completed"
    if counts["failed"]:
        return "failed"
    return "cancelled"


def get(conn, cfg, identifier) -> WashBatchReceipt:
    row = _batch(conn, cfg, identifier)
    from app.application import manual_wash_followups as followups
    from app.application.manual_wash_dispatch import available

    members = []
    counts: Counter = Counter()
    cancellable = False
    frozen_batch = json.loads(row["frozen_json"])
    is_undo = frozen_batch.get("batchType") == "undo"
    root_record = conn.execute(
        "SELECT path FROM asset_root WHERE id=?", (row["root_id"],)
    ).fetchone()
    folder = cfg.get("manualWashFolder", root_record["path"] if root_record else "")
    ready = available(conn)
    for m in conn.execute(
        """SELECT m.*,g.action AS group_action FROM wash_member m JOIN wash_group g ON g.id=m.group_id
        WHERE m.batch_id=?""",
        (identifier,),
    ):
        cancellable = cancellable or (
            (
                m["state"] == "queued"
                or (
                    m["state"] == "waiting"
                    and m["reason"] in {"inventory_wait", "provider_wait"}
                    and (
                        m["group_action"] == "reuse"
                        or json.loads(m["execution_json"] or "{}")
                        .get("source", {})
                        .get("file", {})
                        .get("id")
                        is not None
                    )
                    and not m["lease_token"]
                )
            )
            and m["legacy_item_id"] is None
            and m["receipt_id"] is None
        )
        decision_id = None
        if m["state"] == "review" and m["reason"] == "acquired_specs_mismatch":
            try:
                view = followups.decision(conn, cfg, folder, identifier, m["id"], ready)
                if view.canAccept:
                    decision_id = view.id
            except (ValueError, TypeError, KeyError, OSError):
                pass
        visible_state = m["state"]
        visible_reason = m["reason"]
        if visible_state == "review" and not decision_id:
            visible_state, visible_reason = "waiting", "decision_evidence_wait"
        counts[visible_state] += 1
        reason = (
            followups.restore_reason(conn, row, m, folder, ready)
            if m["state"] == "completed"
            else "not_completed"
        )
        members.append(
            WashBatchMember(
                episodeKey=m["episode_key"],
                state=visible_state,
                reason=visible_reason,
                decisionId=decision_id,
                canRestore=reason is None,
                receiptId=m["receipt_id"],
                restoreReason=reason,
            )
        )
    protect = conn.execute(
        """SELECT count(DISTINCT m.id) AS count,MIN(e.due_at) AS due
        FROM wash_member m JOIN recycle_entry e ON e.receipt_id=m.receipt_id
        WHERE m.batch_id=? AND m.state='completed' AND e.state='protected'""",
        (identifier,),
    ).fetchone()
    return WashBatchReceipt(
        id=identifier,
        batchType="undo" if is_undo else "upgrade",
        originBatchId=frozen_batch.get("originBatchId") if is_undo else None,
        kind=row["kind"],
        tmdbId=row["tmdb_id"],
        scope=row["scope"],
        season=row["season"],
        goal=row["goal"],
        mode=row["mode"],
        createdAt=row["consent_at"],
        deadlineAt=row["deadline_at"],
        state=_aggregate(counts),
        counts=WashCounts(
            total=len(members),
            **{
                state: counts[state]
                for state in (
                    "queued",
                    "running",
                    "waiting",
                    "review",
                    "completed",
                    "failed",
                    "cancelled",
                )
            },
        ),
        members=sorted(members, key=lambda m: planning._order(m.episodeKey)),
        additionalBytes=row["additional_bytes"],
        maxAdditionalBytes=row["max_additional_bytes"],
        protectionUntil=protect["due"]
        if counts["completed"] > 0 and protect["count"] == counts["completed"]
        else None,
        canCancel=cancellable,
    )


def by_operation(conn, cfg, operation_id):
    identifier = _operation(conn, cfg, operation_id, "confirm")
    if identifier is None:
        raise WashMissing("暂未找到本次确认记录")
    return get(conn, cfg, identifier)


def history(conn, cfg, kind, tmdb_id, scope, season, limit):
    root, binding = _root(cfg)
    result = conn.execute(
        """SELECT id FROM wash_batch WHERE root_id=? AND binding_version=?
        AND (? IS NULL OR kind=?) AND (? IS NULL OR tmdb_id=?)
        AND (? IS NULL OR scope=?) AND (? IS NULL OR season=?)
        ORDER BY consent_at DESC,id DESC LIMIT ?""",
        (root, binding, kind, kind, tmdb_id, tmdb_id, scope, scope, season, season, limit),
    )
    return WashBatchPage(items=[get(conn, cfg, row["id"]) for row in result])


def _release_groups(conn, batch_id):
    # Complete cancellation never resets a possibly-issued provider request.
    from app.application.manual_wash_acquisition import settle_unissued

    settle_unissued(conn, batch_id)
    conn.execute(
        """UPDATE wash_group SET active=0 WHERE batch_id=? AND active=1
        AND NOT EXISTS (SELECT 1 FROM wash_member m WHERE m.group_id=wash_group.id
        AND (m.state IN ('queued','running','waiting','review') OR m.reason='original_request_unconfirmed'))""",
        (batch_id,),
    )


def cancel(conn, cfg, identifier, cmd: WashCancel):
    with write_transaction(conn):
        _batch(conn, cfg, identifier)
        proof = digest([identifier, cmd.model_dump()])
        previous = _operation(conn, cfg, cmd.operationId, "cancel", proof)
        if previous:
            return get(conn, cfg, previous)
        now = now_utc()
        # Never cancel a claimed/possibly issued operation or release its
        # reservation. Other members remain independently observable.
        eligible = conn.execute(
            """SELECT m.id FROM wash_member m JOIN wash_group g ON g.id=m.group_id WHERE m.batch_id=?
            AND (m.state='queued' OR (
                m.state='waiting'
                AND m.reason IN ('inventory_wait','provider_wait')
                AND (g.action='reuse' OR json_extract(m.execution_json,'$.source.file.id') IS NOT NULL)
                AND m.lease_token IS NULL
            ))
            AND m.legacy_item_id IS NULL AND m.receipt_id IS NULL""",
            (identifier,),
        ).fetchall()
        for row in eligible:
            conn.execute(
                "UPDATE wash_member SET state='cancelled',reason='cancelled',updated_at=? WHERE id=?",
                (now.isoformat(), row["id"]),
            )
            event(conn, identifier, "cancelled", member_id=row["id"], at=now.isoformat())
        _release_groups(conn, identifier)
        result = get(conn, cfg, identifier)
        _record_operation(
            conn,
            cmd.operationId,
            identifier,
            "cancel",
            proof,
            now,
            result={
                "stopped": len(eligible),
                "queuedRemaining": result.counts.queued,
                "activeRemaining": sum(getattr(result.counts, x) for x in ACTIVE),
                "outcome": "stopped" if eligible else "nothing_to_stop",
            },
        )
        return result


def cancel_operation(conn, cfg, identifier, operation_id):
    _batch(conn, cfg, identifier)
    row = conn.execute(
        "SELECT * FROM wash_operation WHERE id=? AND batch_id=? AND action='cancel'",
        (operation_id, identifier),
    ).fetchone()
    if row is None or not row["result_json"]:
        raise WashMissing("暂未找到本次停止记录")
    result = json.loads(row["result_json"])
    return WashCancelReceipt(
        batchId=identifier,
        operationId=operation_id,
        recordedAt=row["created_at"],
        batch=get(conn, cfg, identifier),
        **result,
    )


def settle_expired_unused(conn, cfg, *, now=None):
    """Dispatcher maintenance: release only expired, never-issued reservations.

    A running/waiting member must be reconciled against its immutable
    original journal; deadline expiry cannot turn uncertainty into rejection.
    """
    root, binding = _root(cfg)
    when = now or now_utc()
    with write_transaction(conn):
        rows = conn.execute(
            """SELECT m.id,m.batch_id FROM wash_member m JOIN wash_batch b ON b.id=m.batch_id
            JOIN wash_group g ON g.id=m.group_id
            WHERE (m.state='queued' OR (
                m.state='waiting'
                AND m.reason IN ('inventory_wait','provider_wait')
                AND (g.action='reuse' OR json_extract(m.execution_json,'$.source.file.id') IS NOT NULL)
                AND m.lease_token IS NULL
            ))
              AND m.legacy_item_id IS NULL AND m.receipt_id IS NULL
            AND b.root_id=? AND b.binding_version=? AND julianday(b.deadline_at)<=julianday(?)""",
            (root, binding, when.isoformat()),
        ).fetchall()
        for row in rows:
            conn.execute(
                "UPDATE wash_member SET state='cancelled',reason='authorization_expired',updated_at=? WHERE id=?",
                (when.isoformat(), row["id"]),
            )
            event(
                conn,
                row["batch_id"],
                "authorization_expired",
                member_id=row["id"],
                at=when.isoformat(),
            )
        for identifier in {row["batch_id"] for row in rows}:
            _release_groups(conn, identifier)
        return len(rows)


def prepare_existing_member(conn, cfg, folder, member_id, *, worker_ready: bool):
    """W3 adapter preflight. Call in the transaction that creates the write plan.

    Only exact in-store, independently verified candidate receipts can pass.
    No provider retrieval. The caller must additionally hold the same member
    reservation, bind operation journaling, revalidate immediately before any
    physical mutation and use LocalMediaWrites CAS plus immutable receipts.
    """
    if not conn.in_transaction:
        raise WashConflict("续接预检需要独占事务")
    live = conn.execute(
        """SELECT m.*,g.action,g.frozen_json AS group_json,b.frozen_json AS batch_json,b.deadline_at
        FROM wash_member m JOIN wash_group g ON g.id=m.group_id AND g.batch_id=m.batch_id
        JOIN wash_batch b ON b.id=m.batch_id WHERE m.id=? AND g.active=1
        AND m.state IN ('queued','running','waiting')""",
        (member_id,),
    ).fetchone()
    if (
        live is None
        or live["action"] != "reuse"
        or live["receipt_id"]
        or not execution_enabled(worker_ready)
    ):
        raise WashConflict("本集不可继续")
    _batch(conn, cfg, live["batch_id"])
    now = now_utc()
    if _timestamp(live["deadline_at"]) <= now:
        raise WashConflict("授权已到期")
    old = json.loads(live["frozen_json"])
    group = json.loads(live["group_json"])
    root, binding = _root(cfg)
    req = WashWorkspaceRequest.model_validate(json.loads(live["batch_json"])["request"])
    if req.goal is None or account_blocked(conn, group["drive_id"], now):
        raise WashConflict("当前账号不可操作")
    if planning.account_digest(conn, group["drive_id"]) != group["account"]:
        raise WashConflict("原账号已变化")
    current, fmt = current_input(conn, root, binding, folder, req, old)
    candidates: dict[str, planning.Choice] = {}
    planning._reuse(conn, req, root, {live["asset_id"]: (old["episode"], current, fmt)}, candidates)
    if not any(
        old["episode"] in choice.costs() and choice.proofs.get(old["episode"]) == old["source"]
        for choice in candidates.values()
    ):
        raise WashConflict("候选身份、规格或凭据已变化")
    if _current_legacy_busy(conn, old, old["source"]["file"]):
        raise WashConflict("当前版本已有其他操作")
    if _timestamp(live["deadline_at"]) <= now_utc():
        raise WashConflict("授权已到期")
    return dict(
        batch_id=live["batch_id"],
        member_id=member_id,
        root_id=root,
        binding_version=binding,
        deadline_at=live["deadline_at"],
        goal=req.goal,
        current=old["old"],
        candidate=old["source"]["file"],
        evidence=old,
        group=group,
    )


def current_input(conn, root, binding, folder, req, old):
    """Revalidate the signed local target; never consult a remote provider."""
    _, snapshot = FilesystemLibrary(conn, root, binding, folder).verified_media_snapshot(
        req.kind, req.tmdbId
    )
    rows = [a for a in snapshot if planning._ep(a["season"], a["episode"]) == old["episode"]]
    if (
        len(rows) != 1
        or rows[0]["id"] != old["asset_id"]
        or rows[0]["version_id"] != old["version_id"]
    ):
        raise WashConflict("原版或剧集身份已变化")
    row = rows[0]
    current = planning._current_file(conn, root, binding, row)
    if (
        current is None
        or current["ownership"] != "system"
        or upgrades._cloud_fact(conn, current["id"]) != old["old"]
        or planning.inspection_digest(conn, current["id"]) != old["old_inspection"]
        or planning.current_receipt_digest(conn, row) != old["old_receipt"]
        or planning.exact_strm(conn, root, binding, folder, row, current) != old["artifact"]
    ):
        raise WashConflict("原版或交付凭据已变化")
    fmt = planning._format(conn, current["id"])
    if not planning._eligible(fmt, req.goal):
        raise WashConflict("原版规格已变化")
    return current, fmt
