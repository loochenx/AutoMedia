"""One precise exception choice and scoped, latest-receipt-only restoration.

No remote probe in these read projections. The existing member dispatcher owns
all actual changes, and restoration uses only a proven protected original.
"""

from collections import defaultdict
from dataclasses import asdict
from datetime import timedelta
import json
from uuid import uuid4
from typing import Literal

from app.application import manual_wash as planning, manual_wash_batches as batches, upgrades
from app.application import manual_wash_acquisition as intake
from app.contracts.manual_wash import (
    WashDecision,
    WashDecisionReceipt,
    WashDecisionCommand,
    WashConsent,
    WashUndoMember,
    WashUndoPreview,
)
from app.repositories import write_transaction


def _evidence(conn, member):
    return conn.execute(
        "SELECT * FROM wash_acquisition_evidence WHERE member_id=? AND result='mismatch'",
        (member,),
    ).fetchone()


def _evidence_hash(row):
    return batches.digest(dict(row))


def allowed_alternate(conn, member_id, source, current, observed, goal):
    """Fresh actual evidence must remain exactly the evidence explicitly accepted."""
    review = conn.execute(
        "SELECT * FROM wash_review_operation WHERE member_id=? AND choice='accept'", (member_id,)
    ).fetchone()
    e = _evidence(conn, member_id)
    return bool(
        review
        and e
        and review["evidence_hash"] == _evidence_hash(e)
        and json.loads(e["source_json"]) == source
        and json.loads(e["specs_json"])
        == {
            "expected": goal,
            "measured": asdict(observed) if observed else None,
            "original": asdict(current) if current else None,
        }
        and intake.acceptable_mismatch(current, observed, goal)
    )


def _label(fact):
    if not isinstance(fact, dict) or not fact.get("resolution"):
        return "未核实"
    return f"{fact['resolution']}p · {fact['dynamic']} · {fact['codec']}"


def _decision(conn, cfg, folder, bid, member_id, worker_ready):
    parent = batches._batch(conn, cfg, bid)
    member = intake._live(conn, member_id)
    e = _evidence(conn, member_id)
    if not member or member["batch_id"] != bid or not e:
        raise batches.WashMissing("未找到本次换版待办")
    specs = json.loads(e["specs_json"])
    operation = conn.execute(
        "SELECT * FROM wash_review_operation WHERE member_id=?", (member_id,)
    ).fetchone()
    # The hash is non-forgeable in practice because it binds the current private
    # facts, but explicit confirmation still revalidates every fact under lock.
    token = batches.digest(
        [bid, member_id, _evidence_hash(e), member["frozen_json"], parent["deadline_at"]]
    )
    state: Literal["review", "accepted", "kept", "unavailable"] = (
        "accepted"
        if operation and operation["choice"] == "accept"
        else "kept"
        if operation
        else "unavailable"
    )
    actionable = False
    if not operation and member["state"] == "review" and batches.execution_enabled(worker_ready):
        try:
            old, _, req, source, fmt, got = intake._received_source(
                conn, cfg, folder, member, allow_mismatch=True
            )
            actionable = bool(
                batches._timestamp(parent["deadline_at"]) > batches.now_utc()
                and not batches.account_blocked(conn, member["drive_id"], batches.now_utc())
                and json.loads(e["source_json"]) == source
                and e["cloud_file_id"] == source["file"]["id"]
                and e["transfer_id"] == member["transfer_id"]
                and specs
                == {
                    "expected": req.goal,
                    "measured": asdict(got) if got else None,
                    "original": old["old_format"],
                }
                and intake.acceptable_mismatch(fmt, got, req.goal)
                and not batches._current_legacy_busy(conn, old, source["file"])
            )
        except (ValueError, KeyError, TypeError, OSError):
            actionable = False
        if actionable:
            state = "review"
    title = conn.execute(
        "SELECT title FROM catalog_media WHERE tmdb_id=? AND media_kind=? LIMIT 1",
        (parent["tmdb_id"], parent["kind"]),
    ).fetchone()
    return WashDecision(
        id="wash:" + member_id,
        batchId=bid,
        memberId=member_id,
        kind=parent["kind"],
        tmdbId=parent["tmdb_id"],
        title=(title[0] if title and title[0] else "洗版")
        + (" · " + member["episode_key"] if parent["kind"] == "tv" else ""),
        episodeKey=member["episode_key"],
        requestedGoal=parent["goal"],
        originalLabel=_label(specs.get("original")),
        actualLabel=_label(specs.get("measured")),
        canAccept=actionable,
        canKeep=actionable,
        expiresAt=parent["deadline_at"],
        decisionHash=operation["decision_hash"] if operation else token,
        state=state,
        receiptId=member["receipt_id"],
    ), e


def decision(conn, cfg, folder, bid, member, worker_ready):
    return _decision(conn, cfg, folder, bid, member, worker_ready)[0]


def actionable_ids(conn, cfg, folder, worker_ready):
    root, binding = batches._root(cfg)
    return [
        row["id"]
        for row in conn.execute(
            """SELECT m.id,m.batch_id FROM wash_member m JOIN wash_batch b ON b.id=m.batch_id
               WHERE b.root_id=? AND b.binding_version=? AND m.state='review' AND m.reason='acquired_specs_mismatch'""",
            (root, binding),
        )
        if decision(conn, cfg, folder, row["batch_id"], row["id"], worker_ready).canAccept
    ]


def review_receipt(conn, cfg, bid, member, operation_id):
    batches._batch(conn, cfg, bid)
    row = conn.execute(
        "SELECT * FROM wash_review_operation WHERE id=? AND batch_id=? AND member_id=?",
        (operation_id, bid, member),
    ).fetchone()
    if not row:
        raise batches.WashMissing("未找到本次决定")
    return WashDecisionReceipt(
        operationId=row["id"],
        batchId=bid,
        memberId=member,
        choice=row["choice"],
        recordedAt=row["created_at"],
        batch=batches.get(conn, cfg, bid),
    )


def confirm_decision(conn, cfg, folder, bid, member, cmd: WashDecisionCommand, worker_ready):
    with write_transaction(conn):
        proof = batches.digest([bid, member, cmd.model_dump()])
        prior = conn.execute(
            "SELECT * FROM wash_review_operation WHERE id=?", (cmd.operationId,)
        ).fetchone()
        if prior:
            if prior["payload_hash"] != proof:
                raise batches.WashConflict("原操作已使用")
            return review_receipt(conn, cfg, bid, member, cmd.operationId)
        if conn.execute("SELECT 1 FROM wash_operation WHERE id=?", (cmd.operationId,)).fetchone():
            raise batches.WashConflict("原操作已使用")
        view, e = _decision(conn, cfg, folder, bid, member, worker_ready)
        if view.decisionHash != cmd.decisionHash or not (
            view.canAccept if cmd.choice == "accept" else view.canKeep
        ):
            raise batches.WashConflict("候选已变化，未切换")
        at = batches.now_utc().isoformat()
        conn.execute(
            "INSERT INTO wash_review_operation VALUES(?,?,?,?,?,?,?,?)",
            (
                cmd.operationId,
                bid,
                member,
                cmd.choice,
                proof,
                cmd.decisionHash,
                _evidence_hash(e),
                at,
            ),
        )
        state, reason = (
            ("queued", "accepted_actual_specs")
            if cmd.choice == "accept"
            else ("cancelled", "kept_original")
        )
        if (
            conn.execute(
                "UPDATE wash_member SET state=?,reason=?,updated_at=? WHERE id=? AND state='review'",
                (state, reason, at, member),
            ).rowcount
            != 1
        ):
            raise batches.WashConflict("待办已变化")
        batches.event(
            conn,
            bid,
            "decision_" + cmd.choice,
            {"operationId": cmd.operationId},
            member_id=member,
            at=at,
        )
        batches._release_groups(conn, bid)
        return review_receipt(conn, cfg, bid, member, cmd.operationId)


def settle_reviews(conn, cfg, folder, worker_ready):
    """Expired exceptions retain original; no periodic probe or filesystem sweep."""
    root, binding = batches._root(cfg)
    now = batches.now_utc().isoformat()
    with write_transaction(conn):
        rows = conn.execute(
            """SELECT m.id,m.batch_id FROM wash_member m JOIN wash_batch b ON b.id=m.batch_id
            WHERE m.state='review' AND b.root_id=? AND b.binding_version=? AND b.deadline_at<=?""",
            (root, binding, now),
        ).fetchall()
        for row in rows:
            conn.execute(
                "UPDATE wash_member SET state='failed',reason='authorization_expired',updated_at=? WHERE id=? AND state='review'",
                (now, row["id"]),
            )
            batches.event(
                conn,
                row["batch_id"],
                "failed",
                {"reason": "authorization_expired"},
                member_id=row["id"],
                at=now,
            )
        for bid in {row["batch_id"] for row in rows}:
            batches._release_groups(conn, bid)
        return bool(rows)


def _batch_type(row):
    return json.loads(row["frozen_json"]).get("batchType", "upgrade")


def _column_file(conn, identifier):
    return conn.execute("SELECT * FROM cloud_file WHERE id=?", (identifier,)).fetchone()


def _receipt_file_matches(row, prior, *, current=False, dest=None):
    if not row or not isinstance(prior, dict):
        return False
    return all(
        row[k] == prior.get(k) for k in ("id", "fid", "drive_id", "pickcode", "size", "ownership")
    ) and row["path"] == (dest if current else prior.get("path"))


def restore_fact(conn, parent, member, folder, *, owner=None, ready=True):
    """Exact current receipt and untouched protected original, checked without provider access."""
    if _batch_type(parent) != "upgrade":
        return None, "undo_batch"
    if member["state"] != "completed" or not member["receipt_id"]:
        return None, "not_completed"
    if not batches.execution_enabled(ready):
        return None, "execution_disabled"
    rt = conn.execute(
        """SELECT u.*,i.asset_id,i.state AS item_state,r.root_id
        FROM upgrade_receipt u JOIN upgrade_item i ON i.id=u.item_id JOIN upgrade_run r ON r.id=i.run_id
        WHERE u.id=?""",
        (member["receipt_id"],),
    ).fetchone()
    if (
        not rt
        or rt["root_id"] != parent["root_id"]
        or rt["asset_id"] != member["asset_id"]
        or rt["item_state"] != "completed"
    ):
        return None, "evidence_changed"
    # Receipts are append-only local commits; insertion order distinguishes
    # A->B->C->B even when a restored version reuses the old version ID or
    # wall time did not strictly advance.
    latest = conn.execute(
        """SELECT u.id FROM upgrade_receipt u JOIN upgrade_item i ON i.id=u.item_id
        WHERE i.asset_id=? ORDER BY u.rowid DESC LIMIT 1""",
        (member["asset_id"],),
    ).fetchone()
    if not latest or latest[0] != rt["id"]:
        return None, "already_replaced"
    data = json.loads(rt["evidence_json"])
    if data.get("restore") or data.get("binding_version") != parent["binding_version"]:
        return None, "evidence_changed"
    asset = conn.execute(
        """SELECT a.*,v.observation_json FROM media_asset a JOIN asset_version v
        ON v.id=a.current_version_id AND v.asset_id=a.id WHERE a.id=? AND a.root_id=? AND a.state='present'""",
        (member["asset_id"], parent["root_id"]),
    ).fetchone()
    if not asset or asset["current_version_id"] != rt["new_version"]:
        return None, "current_version_changed"
    entries = conn.execute("SELECT * FROM recycle_entry WHERE receipt_id=?", (rt["id"],)).fetchall()
    if len(entries) != 1:
        return None, "protected_file_unavailable"
    entry = entries[0]
    if batches._timestamp(entry["due_at"]) <= batches.now_utc():
        return None, "protection_expired"
    staged = bool(owner and owner.get("legacy_item_id"))
    # Keeping a file means not recycling it; it does not invalidate the
    # original receipt's still-current, within-window restoration evidence.
    retention = (
        json.loads(owner["frozen_json"]).get("entry_state", "protected")
        if staged
        else entry["state"]
    )
    if retention not in {"protected", "kept"} or (
        entry["state"] != "restoring" if staged else entry["state"] != retention
    ):
        return None, "protected_file_unavailable"
    obs = json.loads(asset["observation_json"])
    identity = obs.get("identity") or {}
    old_file = _column_file(conn, entry["file_id"])
    current_file = _column_file(conn, data.get("new", {}).get("id"))
    if (
        not _receipt_file_matches(old_file, data.get("old"))
        or old_file["ownership"] != "system"
        or old_file["state"] != "protected"
        or not _receipt_file_matches(
            current_file, data.get("new"), current=True, dest=data.get("dest")
        )
        or current_file["ownership"] != "system"
        or current_file["state"] != "delivered"
        or old_file["drive_id"] != current_file["drive_id"]
        or old_file["id"] == current_file["id"]
        or json.loads(old_file["identity_json"] or "null") != identity
        or json.loads(current_file["identity_json"] or "null") != identity
    ):
        return None, "protected_file_unavailable"
    row = dict(
        id=asset["id"],
        version_id=asset["current_version_id"],
        sha256=obs.get("sha256"),
        path=asset["path"],
        kind=identity.get("kind"),
        tmdb_id=identity.get("tmdb_id"),
        season=identity.get("season"),
        episode=identity.get("episode"),
    )
    if (
        planning._ep(row["season"], row["episode"]) != member["episode_key"]
        or row["kind"] != parent["kind"]
        or row["tmdb_id"] != parent["tmdb_id"]
    ):
        return None, "evidence_changed"
    prior_version = conn.execute(
        "SELECT observation_json FROM asset_version WHERE id=? AND asset_id=?",
        (rt["old_version"], asset["id"]),
    ).fetchone()
    original_frozen = json.loads(member["frozen_json"])
    if not prior_version or rt["old_version"] != member["version_id"]:
        return None, "evidence_changed"
    prior_obs = json.loads(prior_version[0])
    prior_row = {**row, "version_id": rt["old_version"], "sha256": prior_obs.get("sha256")}
    if (
        prior_obs.get("identity") != identity
        or prior_obs.get("path") != asset["path"]
        or prior_obs.get("sha256") != original_frozen.get("artifact", {}).get("sha256")
        or planning.current_receipt_digest(conn, prior_row) != original_frozen.get("old_receipt")
        or (
            row["kind"] == "tv"
            and not planning._episode_receipt_current(conn, parent["root_id"], prior_row, old_file)
        )
    ):
        return None, "evidence_changed"
    verified = planning._current_file(conn, parent["root_id"], parent["binding_version"], row)
    if not verified or verified["id"] != current_file["id"]:
        return None, "current_version_changed"
    artifact = planning.exact_strm(
        conn, parent["root_id"], parent["binding_version"], folder, row, current_file
    )
    if not artifact:
        return None, "current_version_changed"
    account = planning.account_digest(conn, old_file["drive_id"])
    original_group = conn.execute(
        "SELECT frozen_json FROM wash_group WHERE id=? AND batch_id=?",
        (member["group_id"], parent["id"]),
    ).fetchone()
    if not account or not original_group or json.loads(original_group[0]).get("account") != account:
        return None, "protected_file_unavailable"
    if batches.account_blocked(conn, old_file["drive_id"], batches.now_utc()):
        return None, "account_blocked"
    from app.application.wash_reservations import reserved_members

    legacy_id = owner.get("legacy_item_id") if owner else None
    owner_id = owner.get("id") if owner else None
    if (
        conn.execute(
            """SELECT 1 FROM cloud_file_reference WHERE file_id=? AND active=1
                       AND NOT(kind='upgrade' AND owner IS ?)""",
            (old_file["id"], legacy_id),
        ).fetchone()
        or reserved_members(conn, asset["id"], old_file["id"], exclude_member_id=owner_id)
        or conn.execute(
            """SELECT 1 FROM organize_plan WHERE target=? AND id IS NOT ?
               AND state IN ('authorized','executing','uncertain')""",
            (asset["id"], legacy_id),
        ).fetchone()
        or conn.execute(
            """SELECT 1 FROM upgrade_item WHERE asset_id=? AND id IS NOT ? AND state IN ('authorized','executing','uncertain')
           UNION ALL SELECT 1 FROM upgrade_acquisition a LEFT JOIN upgrade_acquisition_member m ON m.acquisition_id=a.id
           JOIN upgrade_item i ON i.id=COALESCE(m.item_id,a.item_id)
           WHERE i.asset_id=? AND a.state IN ('authorized','observe_only')
           UNION ALL SELECT 1 FROM pipeline_task t WHERE t.cloud_drive_id=? AND t.cloud_file_id=?
           AND t.state NOT IN ('completed','cancelled') LIMIT 1""",
            (asset["id"], legacy_id, asset["id"], old_file["drive_id"], old_file["fid"]),
        ).fetchone()
    ):
        return None, "active_batch"
    return dict(
        undo=True,
        original_batch=parent["id"],
        original_member=member["id"],
        original_receipt=rt["id"],
        receipt_digest=batches.digest(dict(rt)),
        episode=member["episode_key"],
        asset_id=asset["id"],
        version_id=asset["current_version_id"],
        artifact=artifact,
        old=upgrades._cloud_fact(conn, current_file["id"]),
        source={"file": upgrades._cloud_fact(conn, old_file["id"])},
        account=account,
        entry=entry["id"],
        entry_version=entry["version"] - (1 if legacy_id else 0),
        entry_state=retention,
        due_at=entry["due_at"],
    ), None


def restore_reason(conn, parent, member, folder, ready=True):
    try:
        return restore_fact(conn, parent, member, folder, ready=ready)[1]
    except (ValueError, TypeError, KeyError, OSError):
        return "evidence_changed"


def _undo_projection(conn, cfg, folder, bid, ready):
    parent = batches._batch(conn, cfg, bid)
    members = []
    frozen = []
    for m in conn.execute(
        "SELECT * FROM wash_member WHERE batch_id=? AND state='completed' AND receipt_id IS NOT NULL",
        (bid,),
    ):
        try:
            fact, reason = restore_fact(conn, parent, m, folder, ready=ready)
        except (ValueError, TypeError, KeyError, OSError):
            fact, reason = None, "evidence_changed"
        members.append(
            WashUndoMember(
                episodeKey=m["episode_key"],
                receiptId=m["receipt_id"],
                eligible=fact is not None,
                reason=reason,
            )
        )
        if fact:
            frozen.append(fact)
    members.sort(key=lambda m: planning._order(m.episodeKey))
    frozen.sort(key=lambda m: planning._order(m["episode"]))
    return parent, members, frozen


def undo_preview(conn, cfg, folder, bid, ready):
    parent, items, frozen = _undo_projection(conn, cfg, folder, bid, ready)
    now = batches.now_utc()
    deadline = (
        min(now + timedelta(hours=6), *(batches._timestamp(f["due_at"]) for f in frozen))
        if frozen
        else now + timedelta(hours=6)
    )
    payload = dict(
        v=1,
        nonce=uuid4().hex + uuid4().hex,
        root=parent["root_id"],
        binding=parent["binding_version"],
        command={
            "undoBatch": bid,
            "projection": batches.digest([frozen, [i.model_dump() for i in items]]),
        },
        expires=min(now + timedelta(minutes=10), deadline).isoformat(),
        deadline=deadline.isoformat(),
        admissible=bool(frozen),
    )
    return WashUndoPreview(
        previewId=batches._signed(payload),
        intentHash=batches.digest(payload),
        expiresAt=payload["expires"],
        deadlineAt=payload["deadline"],
        canConfirm=bool(frozen),
        eligible=len(frozen),
        total=len(items),
        members=items,
    )


def authorize_undo(conn, cfg, folder, bid, cmd: WashConsent, ready):
    root, binding = batches._root(cfg)
    proof = batches.digest(["undo", bid, cmd.model_dump()])
    with write_transaction(conn):
        prior = batches._operation(conn, cfg, cmd.operationId, "confirm", proof)
        if prior:
            return batches.get(conn, cfg, prior)
        payload = batches._parsed(cmd.previewId)
        if (
            batches.digest(payload) != cmd.intentHash
            or (payload["root"], payload["binding"]) != (root, binding)
            or payload["command"].get("undoBatch") != bid
        ):
            raise batches.WashConflict("还原范围已变化")
        existing = conn.execute(
            "SELECT * FROM wash_batch WHERE nonce=?", (payload["nonce"],)
        ).fetchone()
        now = batches.now_utc()
        if existing:
            if existing["intent_hash"] != cmd.intentHash or _batch_type(existing) != "undo":
                raise batches.WashConflict("还原范围已变化")
            batches._record_operation(conn, cmd.operationId, existing["id"], "confirm", proof, now)
            return batches.get(conn, cfg, existing["id"])
        if (
            not payload["admissible"]
            or batches._timestamp(payload["expires"]) <= now
            or batches._timestamp(payload["deadline"]) <= now
        ):
            raise batches.WashConflict("还原授权已过期")
        parent, items, frozen = _undo_projection(conn, cfg, folder, bid, ready)
        if (
            not frozen
            or batches.digest([frozen, [i.model_dump() for i in items]])
            != payload["command"]["projection"]
        ):
            raise batches.WashConflict("可还原范围已变化，请重新预览")
        if batches._timestamp(payload["expires"]) <= batches.now_utc():
            raise batches.WashConflict("还原授权已过期")
        new_id = str(uuid4())
        conn.execute(
            "INSERT INTO wash_batch VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                new_id,
                root,
                binding,
                parent["kind"],
                parent["tmdb_id"],
                parent["scope"],
                parent["season"],
                parent["goal"],
                parent["mode"],
                payload["nonce"],
                cmd.intentHash,
                batches.canonical(
                    {
                        "batchType": "undo",
                        "originBatchId": bid,
                        "members": frozen,
                        "request": json.loads(parent["frozen_json"])["request"],
                    }
                ),
                0,
                0,
                now.isoformat(),
                payload["deadline"],
            ),
        )
        groups = defaultdict(list)
        for item in frozen:
            groups[item["source"]["file"]["drive_id"]].append(item)
        for drive, items_for_drive in groups.items():
            group_id = str(uuid4())
            source_id = batches.digest(["undo", bid, drive])
            group = {
                "members": items_for_drive,
                "account": items_for_drive[0]["account"],
                "drive_id": drive,
                "action": "reuse",
            }
            conn.execute(
                """INSERT INTO wash_group(id,batch_id,source_id,drive_id,share_hash,action,frozen_json,transfer_id,active)
                VALUES(?,?,?,?,?,'reuse',?,NULL,1)""",
                (group_id, new_id, source_id, drive, source_id, batches.canonical(group)),
            )
            for item in items_for_drive:
                conn.execute(
                    """INSERT INTO wash_member(id,batch_id,group_id,episode_key,asset_id,version_id,candidate_file_id,frozen_json,state,updated_at)
                    VALUES(?,?,?,?,?,?,?,?,'queued',?)""",
                    (
                        str(uuid4()),
                        new_id,
                        group_id,
                        item["episode"],
                        item["asset_id"],
                        item["version_id"],
                        item["source"]["file"]["id"],
                        batches.canonical(item),
                        now.isoformat(),
                    ),
                )
        batches._record_operation(conn, cmd.operationId, new_id, "confirm", proof, now)
        batches.event(conn, new_id, "undo_authorized", {"originalBatchId": bid}, at=now.isoformat())
        return batches.get(conn, cfg, new_id)


def prepare_undo(conn, cfg, folder, live):
    frozen = json.loads(live["frozen_json"])
    parent = batches._batch(conn, cfg, frozen["original_batch"])
    original = conn.execute(
        "SELECT * FROM wash_member WHERE id=? AND batch_id=?",
        (frozen["original_member"], parent["id"]),
    ).fetchone()
    if not original:
        raise batches.WashConflict("原回执已变化")
    facts, reason = restore_fact(conn, parent, original, folder, owner=dict(live), ready=True)
    if facts != frozen or reason:
        raise batches.WashConflict("原版或当前凭据已变化")
    return facts
