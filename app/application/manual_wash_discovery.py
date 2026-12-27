"""Cold sources: local candidates first; explicitly check one selected share, never sweep others."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict
from datetime import timedelta
from pathlib import PurePosixPath
import json
import re
from uuid import uuid4

from app.application import manual_wash as planning, manual_wash_batches as batches
from app.application import manual_wash_acquisition as intake, upgrade_acquisition as acq, upgrades
from app.contracts.manual_wash import (
    WashManifestResult,
    WashCatalogSources,
    WashCatalogSource,
    WashSourceCheckUnavailable,
)
from app.application.wash_reservations import active_conflict
from app.domain import VIDEO_EXTENSIONS, is_115_share, resource_share_hash, resource_url_hash
from app.application.upgrade_episode_proof import exact_source_proof
from app.services.episode_identity.files import resolve_original_files
from app.services.episode_identity.manual_sources import capture_share_files
from app.repositories import write_transaction
from app.resource_catalog import ResourceCatalog
from app.security import redact_sensitive
from app.services import wash_request_fence
from app.services.library_inventory import FilesystemLibrary
from app.services.pan115 import Pan115Client
from app.retry_after import not_before


class SourceCheckNotStarted(ValueError):
    """No original check record was committed; no provider request was started."""


def check_unavailable(conn, cfg, drive, worker_ready, now) -> WashSourceCheckUnavailable | None:
    if not batches.execution_enabled(worker_ready):
        return "execution_disabled"
    if not acq.enabled():
        return "acquisition_disabled"
    if not cfg.get("manualWashTarget"):
        return "target_unavailable"
    if (
        not conn.execute(
            "SELECT 1 FROM cloud_drive_instance WHERE id=? AND kind='pan115'", (drive,)
        ).fetchone()
        or not planning.account_digest(conn, drive)
        or not getattr(Pan115Client, "wash_fence_supported", False)
    ):
        return "account_unavailable"
    if batches.account_blocked(conn, drive, now):
        return "account_blocked"
    if source_check_running(conn, now) or write_lease_running(conn, now):
        return "check_in_progress"
    if conn.execute(
        "SELECT 1 FROM wash_source_check WHERE drive_id=? AND julianday(next_allowed)>julianday(?)",
        (drive, now.isoformat()),
    ).fetchone():
        return "cooldown"
    return None


def catalog(conn, cfg, folder, req, worker_ready=False):
    root, binding = batches._root(cfg)
    _, files = FilesystemLibrary(conn, root, binding, folder).verified_media_snapshot(
        req.kind, req.tmdbId
    )
    rows = [r for r in files if req.scope != "season" or r["season"] == req.season]
    if req.goal is None or len(rows) > 160:
        return WashCatalogSources(items=[], limited=len(rows) > 160), {}
    identities = defaultdict(list)
    for row in rows:
        identities[planning._ep(row["season"], row["episode"])].append(row)
    groups: dict = {}
    for ep, entries in identities.items():
        if len(entries) != 1:
            continue
        row = entries[0]
        old = planning._current_file(conn, root, binding, row)
        fmt = planning._format(conn, old["id"]) if old else None
        if not old or old["ownership"] != "system" or not planning._eligible(fmt, req.goal):
            continue
        if not planning.exact_strm(conn, root, binding, folder, row, old) or active_conflict(
            conn, row["id"]
        ):
            continue
        stable = conn.execute(
            "SELECT episode_id FROM episode_asset_identity WHERE asset_version_id=?",
            (row["version_id"],),
        ).fetchone()
        if req.kind == "tv" and not stable:
            continue
        sources = ResourceCatalog(conn).structured_search(
            req.tmdbId,
            req.kind,
            row["season"] or 0,
            row["episode"] or 0,
            limit=30,
            episode_identity_id=stable[0] if stable else None,
        )
        for s in sources:
            url = s.get("transfer_url") or ""
            if (
                not s.get("high_confidence")
                or s.get("auto_excluded")
                or s.get("access_code_review_required")
                or s.get("transfer_type") != "share"
                or not is_115_share(url)
                or not s.get("origin_evidence_sha256")
                or s.get("share_hash") != resource_share_hash(url)
                or not planning._declared(s.get("title") or "", req.goal, fmt, partial=True)
                or not conn.execute(
                    """SELECT 1 FROM resource_origin o JOIN resource_item i ON i.id=o.resource_id
                       WHERE o.id=? AND i.id=? AND o.enabled=1 AND i.permanent_state IS NULL
                       AND (o.stale_at IS NULL OR julianday(o.stale_at)>julianday('now'))""",
                    (s["origin_id"], s["resource_id"]),
                ).fetchone()
                or (
                    req.kind == "movie"
                    and len(
                        conn.execute(
                            """SELECT b.id FROM resource_media_binding b
                               JOIN catalog_media m ON m.id=b.media_id
                               WHERE b.resource_id=? AND m.tmdb_id=? AND m.media_kind='movie'
                                 AND b.match_state='confirmed'
                                 AND m.release_date GLOB '[0-9][0-9][0-9][0-9]-*'""",
                            (s["resource_id"], req.tmdbId),
                        ).fetchall()
                    )
                    != 1
                )
            ):
                continue
            key = (
                old["drive_id"],
                s["resource_id"],
                s["origin_id"],
                s["origin_evidence_sha256"],
                resource_url_hash(url),
            )
            g = groups.setdefault(
                key,
                dict(
                    drive=old["drive_id"],
                    resource=s["resource_id"],
                    url=url,
                    scope=[],
                    name=redact_sensitive(
                        re.sub(r"(?:https?|magnet):\S+", "", s.get("title") or "")
                    )[:140]
                    or "已有来源",
                ),
            )
            g["scope"].append((ep, row["id"], row["version_id"]))
    choices = {}
    for key, g in groups.items():
        if len(g["scope"]) > 40:
            continue
        if acq._other_transfer(
            conn,
            dict(drive_id=g["drive"], share_hash=resource_share_hash(g["url"]), url_hash=key[-1]),
        ):
            continue
        scope = sorted(g["scope"])
        if len(scope) != len({m[0] for m in scope}):
            continue
        handle = batches.digest(
            [
                root,
                binding,
                req.kind,
                req.tmdbId,
                req.scope,
                req.season,
                req.goal,
                key,
                scope,
                planning.account_digest(conn, g["drive"]),
            ]
        )
        choices[handle] = g
    ranks = sorted(choices, key=lambda s: (-len(choices[s]["scope"]), s))
    # Local catalog entries may be shown while the worker is unavailable;
    # only the live, exact server capability may expose a check action.
    now = batches.now_utc()
    summaries = []
    for identifier in ranks[:12]:
        choice = choices[identifier]
        reason = check_unavailable(conn, cfg, choice["drive"], worker_ready, now)
        summaries.append(
            WashCatalogSource(
                id=identifier,
                name=choice["name"],
                possibleEpisodes=len(choice["scope"]),
                canCheck=reason is None,
                disabledReason=reason,
            )
        )
    return WashCatalogSources(items=summaries, limited=len(ranks) > 12), {
        k: choices[k] for k in ranks[:12]
    }


def _make_run(conn, root, req, g):
    # Local read-only-origin run anchors exact existing catalog primitives. No rule,
    # implicit acquisition/permission, replacement item or task is created here.
    target = upgrades.Policy.model_validate(
        {
            "kind": req.kind,
            "tmdbId": req.tmdbId,
            "season": req.season,
            "resolution": 2160 if req.goal == "4k_hdr10_hevc" else 1080,
            "codec": planning.GOALS[req.goal][1],
            "dynamic": ["HDR" if planning.GOALS[req.goal][2] == "HDR10" else planning.GOALS[req.goal][2]],
        }
    )
    run = str(uuid4())
    conn.execute(
        "INSERT INTO upgrade_run VALUES(?,?,NULL,NULL,?,'preview',1,?)",
        (run, root, target.model_dump_json(), batches.now_utc().isoformat()),
    )
    scopes = []
    for _, asset, version in sorted(g["scope"]):
        item = str(uuid4())
        conn.execute(
            "INSERT INTO upgrade_item(id,run_id,asset_id,version_id,state,reason) VALUES(?,?,?,?,'search','manual_source_check')",
            (item, run, asset, version),
        )
        old = conn.execute(
            """SELECT f.id FROM cloud_file_reference ref
               JOIN cloud_file f ON f.id=ref.file_id
               WHERE ref.owner=? AND ref.kind='asset' AND ref.active=1""",
            (version,),
        ).fetchone()
        fmt = planning._format(conn, old["id"]) if old else None
        saved, url = acq._current(
            conn,
            root,
            run,
            item,
            g["resource"],
            manual_wash_goal=req.goal,
            current_format=fmt,
        )
        if saved["drive_id"] != g["drive"] or url != g["url"]:
            raise ValueError("候选账号或来源变化")
        scopes.append(saved)
    return scopes


def _verified_subset(conn, scopes, manifest):
    """Offer only independently proven members of one *complete* source listing.

    A second episode can be absent or have multiple identified videos. Neither
    invalidates a unique, resolved first episode. Unknown video identity is a
    different condition: it might refer to that first episode, so keep the
    existing whole-manifest proof requirement. Do not mint an easier execution
    proof or filter the raw provider manifest before validating it.
    """
    rows = manifest.get("files")
    if manifest.get("truncated") or not isinstance(rows, list) or not rows:
        raise ValueError("分享清单不完整")
    if any(not isinstance(row, dict) for row in rows):
        raise ValueError("分享清单格式异常")
    files = capture_share_files(rows)
    verified = []
    for scope in scopes:
        if "episode_id" in scope:
            proof = exact_source_proof(
                conn, scope["episode_id"], scope["origin_id"], scope["origin_sha256"]
            )
            if (
                proof.claim.declaration_id != scope["source_statement"]
                or proof.dependency_sha256 != scope["source_dependency"]
            ):
                raise ValueError("分享分集编号已经变化")
            videos = [
                v
                for v in resolve_original_files(conn, proof.claim, files)
                if PurePosixPath(v.file.original_relative_path).suffix.lower() in VIDEO_EXTENSIONS
            ]
            if any(v.state != "resolved" or len(v.episode_ids) != 1 for v in videos):
                raise ValueError("分享包含无法唯一核实编号的视频")
            if sum(v.episode_ids == (scope["episode_id"],) for v in videos) != 1:
                # Only absence or multiple otherwise resolved choices for *this*
                # episode are local exclusions. Do not swallow unrelated errors.
                continue
        file = asdict(acq._verified_manifest_file(conn, scope, manifest))
        if not intake._strict_file(file):
            raise ValueError("不能使用文件夹或未核实的文件")
        verified.append(dict(scope, file=file))
    if not verified:
        raise ValueError("分享未找到唯一对应的文件")
    acq._select_members(conn, verified)
    return verified


def _expire_conflicting_previews(conn, scopes, verified, now):
    # Account cooldown starts at request time; ticket lifetime starts when the
    # response is verified. A short overlap is possible on the next explicit
    # check. Do not let an old unconsumed ticket add a member which the newer,
    # complete listing has disproved. Restrict to the same exact source proof
    # and frozen original versions; unrelated previews keep their expiry.
    def key(member):
        return batches.digest(
            [
                member[k]
                for k in (
                    "root_id",
                    "version_id",
                    "identity",
                    "drive_id",
                    "asset_fingerprint",
                    "resource_id",
                    "origin_id",
                    "origin_sha256",
                    "share_hash",
                    "url_hash",
                )
            ]
        )

    checked = {key(m) for m in scopes}
    actual = {key(m): m["file"] for m in verified}
    previous = conn.execute(
        """SELECT p.id,p.scope_json FROM upgrade_acquisition_preview p
           JOIN upgrade_item i ON i.id=p.item_id JOIN upgrade_run r ON r.id=i.run_id
           WHERE r.root_id=? AND r.state='preview' AND r.rule_id IS NULL
           AND julianday(p.expires_at)>julianday(?)""",
        (scopes[0]["root_id"], now.isoformat()),
    ).fetchall()
    for row in previous:
        try:
            members = acq._members(json.loads(row["scope_json"]))
            conflicts = any(key(m) in checked and actual.get(key(m)) != m["file"] for m in members)
        except (TypeError, KeyError, ValueError):
            continue  # Legacy broken previews are not accepted by the planner.
        if conflicts:
            # This invalidates an old pre-consent token, NOT an already
            # accepted wash_group/upgrade_acquisition or its frozen members.
            conn.execute(
                "UPDATE upgrade_acquisition_preview SET expires_at=? WHERE id=?",
                (now.isoformat(), row["id"]),
            )


def source_check_running(conn, now):
    return bool(
        conn.execute(
            """SELECT 1 FROM wash_source_check WHERE result_json IS NULL
        AND julianday(started_at,'+1 minute')>julianday(?) LIMIT 1""",
            (now.isoformat(),),
        ).fetchone()
    )


def write_lease_running(conn, now):
    return bool(
        conn.execute(
            """SELECT 1 FROM wash_group WHERE julianday(lease_until)>julianday(?)
        UNION ALL SELECT 1 FROM wash_member WHERE julianday(lease_until)>julianday(?) LIMIT 1""",
            (now.isoformat(), now.isoformat()),
        ).fetchone()
    )


async def inspect_one(engine, cmd):
    conn = engine.conn
    cfg, folder = intake.context(engine)
    root, _ = batches._root(cfg)
    request = cmd.workspace
    command = batches.digest(cmd.model_dump())
    now = batches.now_utc()
    with write_transaction(conn):
        replay = conn.execute(
            "SELECT * FROM wash_source_check WHERE operation_id=?", (cmd.operationId,)
        ).fetchone()
        if replay:
            if (
                replay["command_hash"] != command
                or replay["root_id"] != root
                or not replay["result_json"]
            ):
                raise ValueError("上次检查未得到可用结果")
            result = WashManifestResult.model_validate_json(replay["result_json"])
            if batches._timestamp(result.expiresAt) <= now:
                raise ValueError("原清单已过期")
            return result
        ready = getattr(engine, "manual_wash_worker_ready", False) is True
        try:
            listing, choices = catalog(conn, cfg, folder, request, ready)
            g = choices.get(cmd.sourceId)
            item = next((i for i in listing.items if i.id == cmd.sourceId), None)
            if not g or not item or not item.canCheck:
                raise ValueError("来源已变化或需要等待")
            account = planning.account_digest(conn, g["drive"])
            if not account:
                raise ValueError("原账号已变更")
            # Do not construct a new account coordinator inside this write
            # transaction: its compatibility initialization can commit.
            # Exact local identification before any provider GET; dry run in
            # a rolled-back savepoint.
            conn.execute("SAVEPOINT check_source")
            try:
                _make_run(conn, root, request, g)
            finally:
                conn.execute("ROLLBACK TO check_source")
                conn.execute("RELEASE check_source")
        except (ValueError, RuntimeError, OSError):
            raise SourceCheckNotStarted("本次核实未发起，请重新查看资源") from None
        now = batches.now_utc()
        conn.execute(
            "INSERT INTO wash_source_check VALUES(?,?,?,?,?,?,?,NULL)",
            (
                cmd.operationId,
                command,
                root,
                g["drive"],
                cmd.sourceId,
                now.isoformat(),
                (now + timedelta(minutes=10)).isoformat(),
            ),
        )
    count = 0

    def guard(drive, method, path, kwargs):
        nonlocal count
        code, access = Pan115Client._share_credentials(g["url"])
        now = batches.now_utc()
        live_cfg, live_folder = intake.context(engine)
        if (
            drive != g["drive"]
            or batches._root(live_cfg) != batches._root(cfg)
            or live_cfg.get("manualWashTarget") != cfg.get("manualWashTarget")
            or live_folder != folder
            or not acq.enabled()
            or method != "GET"
            or path not in {"/share/snap", "/webapi/share/snap"}
            or kwargs.get("params", {}).get("share_code") != code
            or kwargs.get("params", {}).get("receive_code") != access
            or batches.account_blocked(conn, drive, now)
            or planning.account_digest(conn, drive) != account
            or acq._other_transfer(
                conn,
                dict(
                    drive_id=drive,
                    share_hash=resource_share_hash(g["url"]),
                    url_hash=resource_url_hash(g["url"]),
                ),
            )
            or write_lease_running(conn, now)
            or not conn.execute(
                """SELECT 1 FROM wash_source_check WHERE operation_id=? AND root_id=?
                AND drive_id=? AND source_id=? AND result_json IS NULL
                AND julianday(started_at,'+1 minute')>julianday(?)""",
                (cmd.operationId, root, drive, cmd.sourceId, now.isoformat()),
            ).fetchone()
            or any(active_conflict(conn, asset) for _, asset, _ in g["scope"])
            or not batches.execution_enabled(
                getattr(engine, "manual_wash_worker_ready", False) is True
            )
            or count >= 8
        ):
            raise ValueError("超过所选来源的核查范围")
        count += 1

    try:
        client = intake.provider_for(engine, g["drive"])
        with wash_request_fence.scope(guard):
            manifest = await client.walk_share(
                g["url"],
                names_work=lambda _: True,
                max_directories=8 if request.kind == "tv" else 1,
                max_seconds=30,
            )
    except Exception as exc:
        delay = getattr(exc, "retry_after", None)
        if isinstance(delay, (int, float)) and delay > 0:
            with write_transaction(conn):
                conn.execute(
                    "UPDATE wash_source_check SET next_allowed=MAX(next_allowed,?) WHERE operation_id=?",
                    (not_before(batches.now_utc(), delay).isoformat(), cmd.operationId),
                )
        raise
    with write_transaction(conn):
        latest_cfg, latest_folder = intake.context(engine)
        _, fresh = catalog(conn, latest_cfg, latest_folder, request)
        if (
            fresh.get(cmd.sourceId) != g
            or batches.account_blocked(conn, g["drive"], batches.now_utc())
            or not acq.enabled()
            or not batches.execution_enabled(
                getattr(engine, "manual_wash_worker_ready", False) is True
            )
        ):
            raise ValueError("检查期间来源或账号变化")
        scopes = _make_run(conn, root, request, g)
        verified = _verified_subset(conn, scopes, manifest)
        # Only selected preview items belong to this new run. The unselected
        # rows were created by _make_run above in this same transaction; no
        # previous preview, task, or received file is being deleted.
        kept = {m["item_id"] for m in verified}
        for scope in scopes:
            if scope["item_id"] not in kept:
                conn.execute(
                    "DELETE FROM upgrade_item WHERE id=? AND run_id=? AND state='search'",
                    (scope["item_id"], scope["run_id"]),
                )
        checked_at = batches.now_utc()
        _expire_conflicting_previews(conn, scopes, verified, checked_at)
        expires = (checked_at + timedelta(minutes=10)).isoformat()
        conn.execute(
            "INSERT INTO upgrade_acquisition_preview VALUES(?,?,?,?)",
            (str(uuid4()), verified[0]["item_id"], acq._json({"members": verified}), expires),
        )
        result = WashManifestResult(
            state="ready", expiresAt=expires, verifiedEpisodes=len(verified)
        )
        conn.execute(
            "UPDATE wash_source_check SET result_json=? WHERE operation_id=?",
            (result.model_dump_json(), cmd.operationId),
        )
        return result
