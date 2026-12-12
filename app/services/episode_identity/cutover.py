"""Review unresolved demands and protect provider requests inherited at upgrade."""

from dataclasses import asdict, replace
import json
import sqlite3

from app.application.pipeline_delivery_context import (
    DeliveryContextError,
    FrozenDeliveryContext,
    FrozenDeliveryContextV2,
    validate_episode_binding,
)
from app.contracts.episode_identity import canonical_json, publication_id, utc_stamp
from app.domain import resource_share_hash
from .demand import bind_demand


def hold_for_identity(
    conn: sqlite3.Connection,
    task_id: str,
    base: FrozenDeliveryContext | None,
    reason: str,
    detail: str | None = None,
) -> None:
    terms = asdict(base) if base else None
    if terms:
        del terms["schema"]
    conn.execute(
        """INSERT INTO episode_identity_review(task_id,reason,delivery_terms,detail_code) VALUES(?,?,?,?)
        ON CONFLICT(task_id) DO UPDATE SET reason=excluded.reason,detail_code=COALESCE(excluded.detail_code,episode_identity_review.detail_code)""",
        (task_id, reason, canonical_json(terms) if terms else None, detail),
    )
    conn.execute(
        """UPDATE pipeline_task SET delivery_hold_reason=COALESCE(delivery_hold_reason,?),
        delivery_held_at=COALESCE(delivery_held_at,?),lease_until=NULL WHERE id=?""",
        (reason, utc_stamp(), task_id),
    )

    if detail:
        notes = {
            "native_coordinate_withdrawn": "原季集编号的对应关系已撤回",
            "native_namespace_not_confirmed": "需要确认订阅和主 TMDB 的对应关系",
            "primary_metadata_missing": "主 TMDB 条目缺少标题资料",
            "metadata_incomplete_or_stale": "剧集编号资料不完整或已过期",
        }
        note = notes.get(detail, "来源与主 TMDB 之间没有唯一有效的季集对应")
        conn.execute(
            """INSERT OR IGNORE INTO pipeline_event(id,task_id,subscription_id,stage,from_state,to_state,level,detail,created_at)
            SELECT ?,id,subscription_id,'reconcile',state,state,'warning',?,? FROM pipeline_task WHERE id=?""",
            (publication_id("episode_review", (task_id, detail)), note, utc_stamp(), task_id),
        )


def resolve_review(conn: sqlite3.Connection, task_id: str, capture) -> None:
    row = conn.execute(
        "SELECT * FROM episode_identity_review WHERE task_id=?", (task_id,)
    ).fetchone()
    if not row:
        return
    task = conn.execute("SELECT * FROM pipeline_task WHERE id=?", (task_id,)).fetchone()
    if row["reason"] == "identity_coordinates_review" and row["delivery_terms"]:
        base = FrozenDeliveryContext(schema=1, **json.loads(row["delivery_terms"]))
        frozen = bind_demand(conn, task_id, base)
        transfers = conn.execute(
            """SELECT t.* FROM episode_cutover_owner old JOIN transfer_job t
            ON t.id=old.transfer_id WHERE old.task_id=?""",
            (task_id,),
        ).fetchall()
        if transfers:
            if (
                len(transfers) != 1
                or transfers[0]["drive_id"] != base.drive_id
                or transfers[0]["target_dir"] != base.transfer_target_dir
            ):
                raise DeliveryContextError("identity_original_transfer_review")
            frozen = replace(frozen, transfer_target_dir=base.transfer_target_dir)
            conn.execute(
                "UPDATE pipeline_task SET transfer_job_id=?,state='transferring' WHERE id=?",
                (transfers[0]["id"], task_id),
            )
        conn.execute(
            "UPDATE pipeline_task SET delivery_context_json=? WHERE id=?",
            (frozen.serialize(), task_id),
        )
    elif row["reason"] == "identity_delivery_terms_missing":
        # Only a demand with no external or local effects may take current settings.
        if (
            task["state"]
            not in (
                "pending_search",
                "searching",
                "waiting_resource",
                "waiting_selection",
                "pending_transfer",
            )
            or any(
                task[key]
                for key in (
                    "transfer_job_id",
                    "delivery_reservation_id",
                    "delivery_intent_id",
                    "delivery_receipt_id",
                    "organizer_intent_json",
                    "cloud_file_id",
                    "local_strm_path",
                )
            )
            or conn.execute(
                "SELECT 1 FROM transfer_job_task WHERE task_id=? UNION ALL SELECT 1 FROM episode_cutover_owner WHERE task_id=?",
                (task_id, task_id),
            ).fetchone()
        ):
            raise DeliveryContextError("identity_original_transfer_review")
        sub = conn.execute(
            "SELECT * FROM subscription WHERE id=? AND enabled=1 AND archived_at IS NULL",
            (task["subscription_id"],),
        ).fetchone()
        if not sub:
            raise DeliveryContextError("identity_delivery_terms_missing")
        frozen = bind_demand(conn, task_id, capture(dict(sub), task["season"], task["episode"]))
        conn.execute(
            """UPDATE pipeline_task SET delivery_context_json=?,frozen_cloud_root=?,state='pending_search',
            selected_candidate_id=NULL,forced_candidate_id=NULL WHERE id=?""",
            (frozen.serialize(), frozen.cloud_root, task_id),
        )
    elif row["reason"] == "identity_original_transfer_review":
        payload = json.loads(task["delivery_context_json"] or "null")
        if not isinstance(payload, dict) or payload.get("schema") != 2:
            raise DeliveryContextError("identity_original_transfer_review")
        context = FrozenDeliveryContextV2(**payload)
        originals = conn.execute(
            """SELECT t.* FROM episode_cutover_owner o JOIN transfer_job t ON t.id=o.transfer_id
            WHERE o.task_id=?""",
            (task_id,),
        ).fetchall()
        if (
            len(originals) != 1
            or originals[0]["drive_id"] != context.drive_id
            or originals[0]["target_dir"] != context.transfer_target_dir
            or task["state"] not in ("pending_transfer", "transferring", "failed")
            or any(
                task[k]
                for k in (
                    "organizer_intent_json",
                    "delivery_intent_id",
                    "delivery_receipt_id",
                    "transferred_cloud_file_id",
                )
            )
        ):
            raise DeliveryContextError("identity_original_transfer_review")
        validate_episode_binding(conn, dict(task), context)
        conn.execute(
            "UPDATE pipeline_task SET transfer_job_id=?,state='transferring' WHERE id=?",
            (originals[0]["id"], task_id),
        )
    elif row["reason"] == "identity_mapping_changed":
        context = FrozenDeliveryContextV2(**json.loads(task["delivery_context_json"]))
        validate_episode_binding(conn, dict(task), context)
    else:
        raise DeliveryContextError(row["reason"])
    conn.execute("DELETE FROM episode_identity_review WHERE task_id=?", (task_id,))


def confirm_original_source(conn, task, transfer, file_id):
    """Called only after the recovery command re-read the exact provider file and account."""
    from .files import capture_original_files, resolve_file_coordinates
    from .manual_preview import work_titles
    from .source_store import EpisodeSourceStore
    from .resolver import EpisodeResolver
    from app.contracts.episode_identity import EpisodeIdentityError, digest, resolution_leaf
    from app.resource_catalog import ResourceCatalog
    from .submission import _request

    saved = conn.execute(
        """SELECT r.* FROM episode_cutover_request r JOIN episode_cutover_owner o
        ON o.transfer_id=r.transfer_id WHERE o.task_id=? AND r.transfer_id=? AND o.source_json IS NULL""",
        (task["id"], transfer["id"]),
    ).fetchone()
    if saved is None:
        return
    original = conn.execute("SELECT * FROM transfer_job WHERE id=?", (transfer["id"],)).fetchone()
    if (
        saved["request_sha256"] != digest(asdict(_request(original)))
        or original["state"] != "completed"
        or not conn.in_transaction
    ):
        raise EpisodeIdentityError("identity_original_transfer_review")
    files = capture_original_files(transfer["discovered_files"], transfer["target_dir"])
    observed = next(file for file in files if file.file_id == file_id)
    binding = conn.execute(
        """SELECT e.series_id,b.episode_id FROM episode_task_binding b JOIN episode_identity e
        ON e.id=b.episode_id WHERE b.task_id=?""",
        (task["id"],),
    ).fetchone()
    work = binding["series_id"]
    (match,) = resolve_file_coordinates(conn, work, [observed], work_titles(conn, work))
    if match.state != "resolved" or match.episode_ids != (binding["episode_id"],):
        raise EpisodeIdentityError("original_file_target_unconfirmed")
    catalog = ResourceCatalog(conn)
    # The filename and relative path originate from the fresh provider inspection.
    resource, origin = catalog.ingest(
        "manual_identity",
        observed.original_relative_path,
        original["url"],
        source_name="已核对的原转存文件",
        source_key=digest([original["id"], file_id]),
        trust_score=100,
    )
    sub = conn.execute(
        "SELECT * FROM subscription WHERE id=?", (task["subscription_id"],)
    ).fetchone()
    catalog.bind_work_identity(resource, dict(sub))
    conn.execute(
        "INSERT OR IGNORE INTO episode_manual_source_scope VALUES(?,?,NULL,NULL,?)",
        (origin, task["id"], utc_stamp()),
    )
    sources = EpisodeSourceStore(conn)
    matches = []
    for statement in sources.prepare(origin, work):
        for claim in sources.claims(statement):
            result = EpisodeResolver(conn).resolve(claim)
            for number in claim.episodes:
                leaf = resolution_leaf(result, number)
                if leaf.status.value == "resolved" and leaf.targets == (binding["episode_id"],):
                    matches.append(leaf.claim)
    if len(matches) != 1:
        raise EpisodeIdentityError("original_file_target_unconfirmed")
    conn.execute(
        "UPDATE episode_cutover_owner SET source_json=? WHERE transfer_id=? AND task_id=?",
        (canonical_json(asdict(matches[0])), original["id"], task["id"]),
    )


def prior_request(conn: sqlite3.Connection, transfer: sqlite3.Row, task_id: str) -> bool:
    """Compare selection overlap on the original account and share, across task IDs."""
    if not conn.execute("SELECT 1 FROM episode_cutover_request LIMIT 1").fetchone():
        return False
    if conn.execute(
        """SELECT 1 FROM episode_cutover_owner o
        JOIN pipeline_task original ON original.id=o.task_id JOIN pipeline_task demand ON demand.id=?
        WHERE original.id=demand.id OR (original.id=demand.replaces_task_id AND NOT EXISTS (
            SELECT 1 FROM episode_identity_event ev
            JOIN episode_task_binding b ON b.task_id=original.id
            JOIN episode_task_binding n ON n.task_id=demand.id AND n.episode_id=b.episode_id
            JOIN transfer_job t ON t.id=o.transfer_id AND t.id=original.transfer_job_id
            WHERE original.state='cancelled' AND t.state='completed' AND t.receive_phase='completed'
              AND original.subscription_id=demand.subscription_id AND ev.kind='inherited_source_replaced'
              AND json_extract(ev.detail_json,'$.originalTask')=original.id
              AND json_extract(ev.detail_json,'$.transfer')=t.id
              AND json_extract(ev.detail_json,'$.transferVersion')=t.updated_at
              AND json_extract(ev.detail_json,'$.replacement')=demand.id
              AND json_extract(ev.detail_json,'$.episode')=b.episode_id
        )) OR (
            original.state NOT IN ('completed','adopted','cancelled') AND (
                (original.subscription_id,original.season,original.episode)=(demand.subscription_id,demand.season,demand.episode)
                OR EXISTS (SELECT 1 FROM episode_task_binding a JOIN episode_task_binding b ON a.episode_id=b.episode_id
                           WHERE a.task_id=original.id AND b.task_id=demand.id))) LIMIT 1""",
        (task_id,),
    ).fetchone():
        return True
    return (
        conn.execute(
            """SELECT 1 FROM episode_cutover_request old
        WHERE old.drive_id=? AND old.source_hash=? AND (old.transfer_id=?
          OR old.files_json='[]' OR COALESCE(?, '[]')='[]' OR EXISTS (
          SELECT 1 FROM json_each(old.files_json) saved JOIN json_each(?) proposed ON proposed.value=saved.value))
        LIMIT 1""",
            (
                transfer["drive_id"],
                resource_share_hash(transfer["url"]),
                transfer["id"],
                transfer["selected_file_ids_json"],
                transfer["selected_file_ids_json"],
            ),
        ).fetchone()
        is not None
    )
