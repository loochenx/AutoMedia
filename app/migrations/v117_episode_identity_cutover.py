"""Convert live native demands in place and fence pre-upgrade transfer requests."""

from dataclasses import asdict, replace
import json
import re

from app.contracts.episode_identity import (
    EpisodeIdentityError,
    canonical_json,
    digest,
    migration_time,
    resolution_leaf,
    utc_stamp,
)
from app.application.pipeline_delivery_context import (
    DeliveryContextError,
    FrozenDeliveryContext,
    FrozenDeliveryContextV2,
    validate_episode_binding,
)
from app.domain import resource_share_hash
from app.services.episode_identity.cutover import hold_for_identity
from app.services.episode_identity.demand import bind_demand
from app.services.episode_identity.resolver import EpisodeResolver
from app.services.episode_identity.source_store import EpisodeSourceStore
from app.services.episode_identity.submission import _request

VERSION = "v117_episode_identity_cutover"

# Retain the original request even if the task link or the local callback was
# not the last write to commit before the old process exited.
_TRANSFERS = """WITH linked AS (
    SELECT transfer_job_id id FROM pipeline_task WHERE id=:id
    UNION SELECT transfer_job_id FROM transfer_job_task WHERE task_id=:id
    UNION SELECT g.transfer_job_id FROM delivery_transfer_submit_guard g JOIN delivery_reservation r
          ON r.id=g.leader_reservation_id WHERE r.id=:reservation OR r.owner_task_id=:id OR EXISTS(
          SELECT 1 FROM delivery_reservation_claim c WHERE c.reservation_id=r.id AND c.task_id=:id)
    UNION SELECT r.transfer_job_id FROM delivery_reservation r WHERE r.id=:reservation OR r.owner_task_id=:id
       OR EXISTS(SELECT 1 FROM delivery_reservation_claim c WHERE c.reservation_id=r.id AND c.task_id=:id)
) SELECT t.* FROM transfer_job t WHERE t.id IN linked AND (
    t.state!='pending' OR t.submitted_at IS NOT NULL OR t.provider_receive_id IS NOT NULL
    OR t.submit_result_json IS NOT NULL OR COALESCE(t.provider_file_refs_json,'[]')!='[]'
    OR COALESCE(t.discovered_files_json,'[]')!='[]' OR :state='transferring'
    OR NOT EXISTS(SELECT 1 FROM delivery_reservation r WHERE r.transfer_job_id=t.id)
    OR EXISTS(SELECT 1 FROM delivery_transfer_submit_guard g WHERE g.transfer_job_id=t.id)
    OR EXISTS(SELECT 1 FROM delivery_reservation r WHERE r.transfer_job_id=t.id AND
        (r.submit_attempt_count>0 OR r.phase IN('reconcile_required','submitted','completed'))))"""


def _project_selected_source(conn, task, frozen, url):
    """Rebuild evidence from the recorded origin, never from a candidate title."""
    from app.services.episode_identity.store import EpisodeIdentityStore

    origin = conn.execute(
        """SELECT c.origin_id,c.url,i.share_url,b.series_id FROM resource_candidate c
        JOIN resource_origin o ON o.id=c.origin_id AND o.resource_id=c.resource_id
        JOIN resource_item i ON i.id=o.resource_id JOIN episode_identity b ON b.id=?
        WHERE c.id=? AND c.task_id=?""",
        (frozen.episode_identity_id, task["selected_candidate_id"], task["id"]),
    ).fetchone()
    if not origin or any(
        resource_share_hash(link) != resource_share_hash(url or origin["url"])
        for link in (origin["url"], origin["share_url"])
    ):
        return None
    sources = EpisodeSourceStore(conn)
    proofs = []
    try:
        for statement in sources.prepare(origin["origin_id"], origin["series_id"]):
            for claim in sources.claims(statement):
                resolution = EpisodeResolver(conn).resolve(claim)
                if resolution.snapshot_id:
                    EpisodeIdentityStore(conn).record_resolution(
                        resolution, confirmed_by="resolver" if claim.mode == "auto" else "user"
                    )
                for number in claim.episodes:
                    leaf = resolution_leaf(resolution, number)
                    if (
                        leaf.targets == (frozen.episode_identity_id,)
                        and leaf.status.value == "resolved"
                    ):
                        proofs.append(leaf.claim)
    except EpisodeIdentityError:
        return None
    return proofs[0] if len(proofs) == 1 else None


def _prepare_selected(conn, task, frozen, transfers):
    if not task["selected_candidate_id"]:
        return
    original = transfers[0] if len(transfers) == 1 else None
    claim = _project_selected_source(conn, task, frozen, original["url"] if original else None)
    if claim:
        if original:
            conn.execute(
                "UPDATE episode_cutover_owner SET source_json=? WHERE transfer_id=? AND task_id=?",
                (canonical_json(asdict(claim)), original["id"], task["id"]),
            )
        elif not transfers:
            conn.execute(
                "UPDATE resource_candidate SET origin_evidence_sha256=? WHERE id=?",
                (claim.source_sha256, task["selected_candidate_id"]),
            )
        return
    if not transfers and task["state"] in (
        "pending_transfer",
        "awaiting_selection",
        "pending_search",
        "searching",
        "waiting_resource",
    ):
        # A bound but unspent reservation can accept the next proven candidate.
        # Keep its claims and the transfer row for every other episode in the pack.
        conn.execute(
            """UPDATE delivery_reservation SET phase='reserved', transfer_job_id=NULL, lease_owner=NULL,lease_until=NULL
            WHERE id=? AND owner_task_id=? AND phase='bound' AND submit_attempt_count=0
            AND NOT EXISTS(SELECT 1 FROM delivery_transfer_submit_guard g WHERE g.transfer_job_id=delivery_reservation.transfer_job_id)""",
            (task["delivery_reservation_id"], task["id"]),
        )
        conn.execute(
            """UPDATE pipeline_task SET state='pending_search',lease_until=NULL,transfer_job_id=NULL,
            selected_candidate_id=NULL,forced_candidate_id=NULL,next_run_at=? WHERE id=?""",
            (utc_stamp(), task["id"]),
        )
        conn.execute("UPDATE resource_candidate SET selected=0 WHERE task_id=?", (task["id"],))


def _import_source_coordinates(conn):
    from app.contracts.episode_identity import NativeCoordinate
    from app.services.episode_identity.resolver import source_fingerprint
    from app.services.episode_identity.store import EpisodeIdentityStore
    from app.services.season_alias import SeasonAliasStore

    store = EpisodeIdentityStore(conn)
    for (tmdb,) in conn.execute(
        "SELECT DISTINCT tmdb_id FROM season_alias WHERE media_kind='tv' AND state='active' ORDER BY tmdb_id"
    ):
        maps = SeasonAliasStore(conn).applied_map(tmdb)
        if not maps:
            continue
        series = store.register_series(tmdb)
        info = conn.execute("SELECT * FROM episode_series WHERE id=?", (series,)).fetchone()
        if info["active_snapshot_id"] or info["primary_tmdb_id"] != tmdb:
            continue
        snapshot = store.publish(
            series, info["revision"], (), manifest={"nativeOnly": True}, fetched_at=utc_stamp()
        )
        for season, segments in maps.items():
            for segment in segments:
                first, span = segment["publisher_episode_from"], segment["episode_span"]
                if not span:
                    continue
                origin = segment.get("origin_id") or ""
                fingerprint = source_fingerprint(conn, origin) if origin else ""
                if origin and not fingerprint:
                    continue
                # Expand only coordinates actually present in the historical catalog or demands.
                offset, native = segment["episode_offset"], segment["tmdb_season"]
                numbers = conn.execute(
                    """WITH observed AS (
                        SELECT season,episode FROM tmdb_episode_cache WHERE tmdb_id=:id
                        UNION SELECT season,episode FROM pipeline_task WHERE media_kind='tv' AND tmdb_id=:id)
                    SELECT episode-:offset FROM observed WHERE season=:native AND episode-:offset BETWEEN :a AND :b
                    UNION SELECT episode FROM observed WHERE season=:season AND episode BETWEEN :a AND :b ORDER BY 1""",
                    {
                        "id": tmdb,
                        "offset": offset,
                        "native": native,
                        "season": season,
                        "a": first,
                        "b": first + span - 1,
                    },
                )
                for (number,) in numbers:
                    ep = number + offset
                    if ep < 1:
                        continue
                    previous = conn.execute(
                        "SELECT episode_id,state FROM episode_external_alias WHERE tmdb_id=? AND season=? AND episode=?",
                        (tmdb, native, ep),
                    ).fetchone()
                    target = (
                        previous["episode_id"]
                        if previous
                        else store.register_native(NativeCoordinate(tmdb, native, ep))
                    )
                    active = previous is None or previous["state"] == "active"
                    conn.execute(
                        "INSERT OR IGNORE INTO episode_index_source_coordinate VALUES(?,?,?,?,?,?,?,?)",
                        (
                            snapshot,
                            season,
                            number,
                            origin,
                            fingerprint,
                            target,
                            digest(segment),
                            active,
                        ),
                    )


def _convert(conn, task):
    transfers = conn.execute(
        _TRANSFERS,
        {"id": task["id"], "reservation": task["delivery_reservation_id"], "state": task["state"]},
    ).fetchall()
    for tx in transfers:
        try:
            selection = json.loads(tx["selected_file_ids_json"] or "[]")
            if not isinstance(selection, list) or not all(
                isinstance(item, str) and item for item in selection
            ):
                selection = []
        except ValueError:
            selection = []
        try:
            fingerprint = digest(asdict(_request(tx)))
        except EpisodeIdentityError:
            fingerprint = None
        conn.execute(
            "INSERT OR IGNORE INTO episode_cutover_request(transfer_id, drive_id, source_hash, files_json, request_sha256) VALUES(?,?,?,?,?)",
            (
                tx["id"],
                tx["drive_id"],
                resource_share_hash(tx["url"]),
                json.dumps(sorted(set(selection)), separators=(",", ":")),
                fingerprint,
            ),
        )
        conn.execute(
            "INSERT OR IGNORE INTO episode_cutover_owner(task_id,transfer_id) VALUES(?,?)",
            (task["id"], tx["id"]),
        )
    if (
        task["state"] in ("completed", "adopted", "cancelled")
        or task["completion_policy"] != "asset_delivery_v1"
    ):
        return
    base = None
    try:
        value = json.loads(task["delivery_context_json"] or "null")
        if not isinstance(value, dict):
            raise ValueError
        if any(
            type(value.get(key)) is not int
            for key in ("schema", "binding_version", "tmdb_id", "season", "episode")
        ):
            raise ValueError
        if (
            value["tmdb_id"],
            value["season"],
            value["episode"],
            value["media_kind"],
            value["cloud_root"],
        ) != (task["tmdb_id"], task["season"], task["episode"], "tv", task["frozen_cloud_root"]):
            raise ValueError
        if (
            value["season"] < 0
            or value["episode"] < 1
            or value["tmdb_id"] < 1
            or value["binding_version"] < 1
            or not isinstance(json.loads(value["naming_json"]), dict)
            or any(
                not re.fullmatch("[a-f0-9]{64}", value[key])
                for key in (
                    "credentials_sha256",
                    "settings_sha256",
                    "root_binding_sha256",
                    "signing_key_sha256",
                )
            )
        ):
            raise ValueError
        if value["schema"] == 2:
            frozen = FrozenDeliveryContextV2(**value)
            validate_episode_binding(conn, dict(task), frozen)
        elif value["schema"] == 1:
            base = FrozenDeliveryContext(**value)
        else:
            raise ValueError
    except DeliveryContextError:
        hold_for_identity(conn, task["id"], None, "identity_mapping_changed")
        return
    except (ValueError, KeyError, TypeError):
        hold_for_identity(conn, task["id"], None, "identity_delivery_terms_missing")
        return

    if base:
        conn.execute("SAVEPOINT convert_episode")
        try:
            frozen = bind_demand(conn, task["id"], base)
        except (EpisodeIdentityError, DeliveryContextError) as error:
            conn.execute("ROLLBACK TO convert_episode")
            hold_for_identity(
                conn,
                task["id"],
                base,
                "identity_coordinates_review",
                getattr(error, "reason", str(error)),
            )
            return
        finally:
            conn.execute("RELEASE convert_episode")
        staging = transfers[0] if len(transfers) == 1 else None
        if not transfers and task["delivery_reservation_id"]:
            staging = conn.execute(
                """SELECT t.* FROM delivery_reservation r JOIN transfer_job t ON t.id=r.transfer_job_id
                WHERE r.id=? AND r.phase='bound' AND r.submit_attempt_count=0 AND t.state='pending'
                AND EXISTS(SELECT 1 FROM delivery_reservation_claim c WHERE c.reservation_id=r.id AND c.task_id=? AND c.state='active')""",
                (task["delivery_reservation_id"], task["id"]),
            ).fetchone()
        if (
            staging
            and staging["target_dir"] == base.transfer_target_dir
            and staging["drive_id"] == base.drive_id
        ):
            frozen = replace(frozen, transfer_target_dir=base.transfer_target_dir)
        _prepare_selected(conn, task, frozen, transfers)
        conn.execute(
            "UPDATE pipeline_task SET delivery_context_json=? WHERE id=?",
            (frozen.serialize(), task["id"]),
        )
    elif not transfers or task["state"] not in ("pending_transfer", "transferring", "failed"):
        return
    if (
        len(transfers) == 1
        and task["state"] in ("transferring", "pending_transfer", "failed")
        and not task["delivery_hold_reason"]
    ):
        tx = transfers[0]
        if (
            tx["drive_id"] == frozen.drive_id
            and tx["target_dir"] == frozen.transfer_target_dir
            and tx["state"] not in ("failed", "cancelled")
        ):
            conn.execute(
                """UPDATE pipeline_task SET state='transferring', transfer_job_id=?, lease_until=NULL,next_run_at=?
                WHERE id=?""",
                (tx["id"], utc_stamp(), task["id"]),
            )
            return
    if (
        transfers
        or task["state"]
        in (
            "transferring",
            "pending_organize",
            "organizing",
            "pending_strm",
            "generating_strm",
            "pending_delivery",
            "awaiting_delivery",
        )
        or task["organizer_intent_json"]
        or task["delivery_intent_id"]
    ):
        hold_for_identity(conn, task["id"], None, "identity_original_transfer_review")


def create_review_tables(raw):
    raw.execute("""CREATE TABLE episode_index_source_coordinate(snapshot_id TEXT NOT NULL REFERENCES episode_index_snapshot(id),
        season INTEGER NOT NULL,episode INTEGER NOT NULL,origin_id TEXT NOT NULL,source_sha256 TEXT NOT NULL,
        episode_id TEXT NOT NULL REFERENCES episode_identity(id),evidence_id TEXT NOT NULL,active INTEGER NOT NULL CHECK(active IN(0,1)),
        PRIMARY KEY(snapshot_id,season,episode,origin_id,episode_id,evidence_id))""")
    raw.execute("""CREATE TABLE episode_identity_review(task_id TEXT PRIMARY KEY REFERENCES pipeline_task(id) ON DELETE CASCADE,
        reason TEXT NOT NULL, detail_code TEXT, delivery_terms TEXT CHECK(delivery_terms IS NULL OR json_valid(delivery_terms)))""")
    raw.execute("""CREATE TABLE episode_cutover_request(transfer_id TEXT PRIMARY KEY,drive_id TEXT NOT NULL,
        source_hash TEXT NOT NULL,files_json TEXT NOT NULL CHECK(json_valid(files_json)),
        request_sha256 TEXT)""")
    raw.execute(
        "CREATE INDEX episode_cutover_source ON episode_cutover_request(drive_id,source_hash)"
    )
    raw.execute("""CREATE TABLE episode_cutover_owner(task_id TEXT NOT NULL, transfer_id TEXT NOT NULL
        REFERENCES episode_cutover_request(transfer_id), source_json TEXT CHECK(source_json IS NULL OR json_valid(source_json)), PRIMARY KEY(task_id,transfer_id))""")


def apply(conn):
    replay(getattr(conn, "conn", conn), utc_stamp())


def replay(raw, timestamp):
    with migration_time(timestamp):
        _apply(raw)


def _apply(raw):
    if raw.execute("SELECT 1 FROM schema_migration WHERE version=?", (VERSION,)).fetchone():
        return
    if not raw.in_transaction:
        raise RuntimeError("episode_cutover_requires_transaction")
    create_review_tables(raw)
    _import_source_coordinates(raw)
    cursor = raw.execute("SELECT * FROM pipeline_task WHERE media_kind='tv' ORDER BY id")
    while rows := cursor.fetchmany(128):
        for task in rows:
            _convert(raw, task)
    raw.execute("DROP TABLE episode_execution_scope")
    raw.execute("DROP TABLE episode_identity_runtime")
    raw.execute("INSERT INTO schema_migration VALUES(?,?)", (VERSION, utc_stamp()))
