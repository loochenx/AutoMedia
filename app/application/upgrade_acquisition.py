"""Manual, one-file acquisition authorization. Never grants replacement rights."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import logging
import os
from pathlib import PurePosixPath
import sqlite3
from typing import Any
from uuid import uuid4

import httpx

from app.retry_after import not_before
from app.application import acquisition, upgrades
from app.domain import is_115_share, normalize_title, resource_share_hash, resource_url_hash
from app.repositories import require_drive_for_binding, write_transaction
from app.services.library_inventory import InventoryUnavailable
from app.services.pan115 import Pan115Client
from app.services.resource_parsing import parse_resource_structure


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False)


def _hash(value: Any) -> str:
    return sha256(_json(value).encode()).hexdigest()


def enabled() -> bool:
    return (
        os.getenv("AUTOMEDIA_ENABLE_VERIFIED_115_WRITES") == "1"
        and os.getenv("AUTOMEDIA_PAUSE_ACQUISITION") != "1"
    )


@dataclass(frozen=True)
class ShareFile:
    """Exact selection from a verified provider manifest, not from a title."""

    fid: str
    name: str
    size: int

    def validate(self) -> None:
        if (
            not self.fid
            or not self.name
            or self.name in {".", ".."}
            or "/" in self.name
            or "\\" in self.name
            or self.size <= 0
        ):
            raise ValueError("分享文件未核实")


def _current(
    conn: sqlite3.Connection,
    root_id: str,
    run_id: str,
    item_id: str,
    resource_id: str,
    *,
    automatic=False,
    manual_wash_goal: str | None = None,
    current_format=None,
) -> tuple[dict, str]:
    work, sources = upgrades.catalog_source_rows(
        conn,
        run_id,
        item_id,
        root_id,
        automatic=automatic,
        manual_wash_goal=manual_wash_goal,
        current_format=current_format,
    )
    if automatic:
        sources = [s for s in sources if s["reason"] == "upgrade" and s.get("high_confidence")
                   and not s.get("auto_excluded") and s.get("transfer_type") == "share"
                   and not s.get("access_code_review_required")]
        if (not work or work["state"] != "search"
                or len(sources) != 1):
            raise ValueError("没有唯一已核实的自动获取候选")
        resource_id = resource_id or sources[0]["resource_id"]
    matches = [s for s in sources if s["resource_id"] == resource_id]
    if len(matches) != 1 or not work.get("file_id") or work["state"] not in {"search", "review"}:
        raise ValueError("候选或在库版本已变化，请重新预览")
    source = matches[0]
    url = source.get("transfer_url") or ""
    share = resource_share_hash(url)
    if (
        not is_115_share(url)
        or source.get("transfer_type") != "share"
        or source.get("share_hash") != share
        or not source.get("origin_evidence_sha256")
        or source.get("access_code_review_required")
    ):
        raise ValueError("此来源尚不能用于单文件获取")
    traits: dict = {}
    if work["identity"]["kind"] == "tv":
        from app.application.upgrade_episode_proof import exact_source_proof

        episode = work.get("episode_id")
        if not episode:
            raise ValueError("在库分集身份缺失")
        proof = exact_source_proof(
            conn, episode, source["origin_id"], source["origin_evidence_sha256"]
        )
        traits = dict(
            episode_id=episode,
            source_statement=proof.claim.declaration_id,
            source_dependency=proof.dependency_sha256,
        )
    else:
        # Auto-classification (even high confidence) is not consent to get a file.
        bindings = conn.execute(
            """SELECT m.title,m.original_title,m.release_date,b.id FROM resource_media_binding b
               JOIN catalog_media m ON m.id=b.media_id
               WHERE b.resource_id=? AND m.tmdb_id=? AND m.media_kind='movie'
                 AND b.match_state='confirmed'""",
            (resource_id, work["identity"]["tmdb_id"]),
        ).fetchall()
        if len(bindings) != 1 or not str(bindings[0]["release_date"] or "")[:4].isdigit():
            raise ValueError("该资源需先核实电影身份及上映年份")
        binding = bindings[0]
        traits = dict(
            binding_id=binding["id"],
            year=int(binding["release_date"][:4]),
            movie_titles=sorted(
                {normalize_title(t) for t in (binding["title"], binding["original_title"]) if t}
            ),
        )
    scope = dict(
        root_id=root_id,
        run_id=run_id,
        item_id=item_id,
        resource_id=resource_id,
        run_version=work["run_version"],
        version_id=work["version_id"],
        identity=work["identity"],
        drive_id=work["drive_id"],
        asset_fingerprint=_hash([work["path"], upgrades._cloud_fact(conn, work["file_id"])]),
        origin_id=source["origin_id"],
        origin_sha256=source["origin_evidence_sha256"],
        share_hash=share,
        url_hash=resource_url_hash(url),
        **traits,
    )
    if automatic:
        scope["automatic_rule"] = [work["rule_id"], work["rule_version"]]
    return scope, url


def _validate_file_scope(scope: dict, file: ShareFile) -> None:
    file.validate()
    if "episode_id" in scope:
        # For TV only the full provider-manifest resolver establishes file
        # identity. The public ticket originates there, and the worker rechecks.
        return
    parsed = parse_resource_structure(PurePosixPath(file.name).stem)
    if (
        parsed.year != scope["year"]
        or parsed.episodes
        or parsed.season
        or len(parsed.works) != 1
        or normalize_title(parsed.title or "") not in scope["movie_titles"]
    ):
        raise ValueError("分享文件名的作品或年份与已核实的电影不一致")


def preview(
    conn: sqlite3.Connection,
    root_id: str,
    run_id: str,
    item_id: str,
    resource_id: str,
    file: ShareFile,
) -> str:
    file.validate()
    scope, _ = _current(conn, root_id, run_id, item_id, resource_id)
    _validate_file_scope(scope, file)
    return _hash({**scope, "file": asdict(file)})


def _other_transfer(conn: sqlite3.Connection, scope: dict, own_id: str = "") -> bool:
    # Intentionally conservative independent of destination, code and task.
    return bool(
        conn.execute(
            """SELECT 1 FROM transfer_job WHERE drive_id=? AND transfer_type='share' AND id<>?
           AND (share_hash=? OR url_hash IN (?,?))
           AND (submitted_at IS NOT NULL OR state NOT IN ('failed','cancelled'))
           LIMIT 1""",
            (
                scope["drive_id"],
                own_id,
                scope["share_hash"],
                scope["url_hash"],
                scope["share_hash"],
            ),
        ).fetchone()
    )


def _members(frozen: dict) -> list[dict]:
    raw = frozen.get("members")
    return raw if raw is not None else [frozen]


def _select_members(conn: sqlite3.Connection, members: list[dict]) -> tuple[list[dict], str]:
    if not (1 <= len(members) <= 40):
        raise ValueError("批次最多核对 40 个文件")
    anchor = members[0]
    urls = set()
    selection = []
    for saved in members:
        scope, url = _current(
            conn, saved["root_id"], saved["run_id"], saved["item_id"], saved["resource_id"],
            automatic=bool(saved.get("automatic_rule")),
        )
        if saved.get("automatic_rule"):
            scope["budget_id"] = saved["budget_id"]
            if "budget_anchor" in saved:
                scope["budget_anchor"] = saved["budget_anchor"]
        file = ShareFile(**saved["file"])
        _validate_file_scope(scope, file)
        if dict(scope, file=asdict(file)) != saved or any(
            saved.get(k) != anchor.get(k)
            for k in ("run_id", "root_id", "run_version", "drive_id", "share_hash", "url_hash",
                      "automatic_rule", "budget_id", "budget_anchor")
        ):
            raise ValueError("候选、文件范围或在库版本已变化，请重新预览")
        urls.add(url)
        selection.append(file)
    if (
        len(urls) != 1
        or len({m["item_id"] for m in members}) != len(members)
        or len({f.fid for f in selection}) != len(members)
        or len({f.name.casefold() for f in selection}) != len(members)
        or (
            len(members) > 1
            and (
                not all(m.get("episode_id") for m in members)
                or len({m["episode_id"] for m in members}) != len(members)
            )
        )
    ):
        raise ValueError("批次文件或分集身份相互冲突")
    return members, next(iter(urls))


def _insert_permission(conn: sqlite3.Connection, members: list[dict], url: str, target: str, *, wash_group_id=None) -> str:
    anchor = members[0]
    require_drive_for_binding(conn, anchor["drive_id"])
    # A batch reservation is symmetric: legacy gets cannot race a confirmed season/series intent.
    from app.application.manual_wash_acquisition import assert_permission_owner
    assert_permission_owner(conn, members, wash_group_id)
    if _other_transfer(conn, anchor):
        raise ValueError("同一来源已有获取记录，请先核对原结果，未重复提交")
    for member in members:
        if conn.execute(
            """SELECT 1 FROM upgrade_acquisition a LEFT JOIN upgrade_acquisition_member m ON m.acquisition_id=a.id
               JOIN upgrade_item reserved ON reserved.id=COALESCE(m.item_id,a.item_id)
               JOIN upgrade_item wanted ON wanted.id=?
               WHERE a.state IN ('authorized','observe_only') AND reserved.asset_id=wanted.asset_id
                 AND reserved.version_id=wanted.version_id LIMIT 1""",
            (member["item_id"],),
        ).fetchone():
            raise ValueError("已有获取等待核对")
    key = str(uuid4())
    work = PurePosixPath(target)
    if not work.is_absolute() or ".." in work.parts or not work.name:
        raise ValueError("获取工作目录无效")
    target = str(work.parent / "洗版候选" / work.name)
    acquisition.batch_path(target, key)
    now = acquisition.stamp()
    conn.execute(
        """INSERT INTO transfer_job(id,url,url_hash,share_hash,drive_id,target_dir,
           transfer_type,state,selected_file_ids_json,created_at,updated_at)
           VALUES(?,?,?,?,?,?,'share','pending',?,?,?)""",
        (
            key,
            url,
            anchor["url_hash"],
            anchor["share_hash"],
            anchor["drive_id"],
            target,
            _json([m["file"]["fid"] for m in members]),
            now,
            now,
        ),
    )
    conn.execute(
        """INSERT INTO upgrade_acquisition VALUES(?,?,?,?,?,?,'authorized',?,?,NULL)""",
        (
            key,
            anchor["item_id"],
            key,
            anchor["drive_id"],
            anchor["share_hash"],
            _json(anchor if len(members) == 1 else {"members": members}),
            now,
            now,
        ),
    )
    if len(members) > 1:
        conn.executemany(
            "INSERT INTO upgrade_acquisition_member VALUES(?,?,?,NULL,'waiting')",
            ((key, m["item_id"], m["file"]["fid"]) for m in members),
        )
    return key


def authorize(
    conn: sqlite3.Connection,
    root_id: str,
    run_id: str,
    item_id: str,
    resource_id: str,
    file: ShareFile,
    proof: str,
    target: str,
) -> str:
    """Record explicit approval. Caller resolves target from trusted drive config."""
    if not enabled():
        raise ValueError("获取未开启")
    with write_transaction(conn):
        scope, url = _current(conn, root_id, run_id, item_id, resource_id)
        _validate_file_scope(scope, file)
        scope["file"] = asdict(file)
        if _hash(scope) != proof:
            raise ValueError("候选、文件范围或在库版本已变化，请重新预览")
        return _insert_permission(conn, [scope], url, target)


def consume(
    conn: sqlite3.Connection, key: str, selected: ShareFile | list[ShareFile], *, wash_guard=None
) -> tuple[str, str, str]:
    """Once consumed, worker restarts may only observe this exact provider request."""
    if not enabled() or conn.in_transaction:
        raise ValueError("获取已暂停或许可无法独立持久化")
    with write_transaction(conn):
        from app.application.manual_wash_acquisition import authorize_owner
        authorize_owner(conn, key, wash_guard, "send")
        row = conn.execute(
            """SELECT a.scope_json,t.* FROM upgrade_acquisition a JOIN transfer_job t
               ON t.id=a.transfer_id WHERE a.id=? AND a.state='authorized' AND t.state='pending'""",
            (key,),
        ).fetchone()
        if not row:
            raise ValueError("授权已消耗或任务已变化，未再次提交")
        frozen = json.loads(row["scope_json"])
        members, url = _select_members(conn, _members(frozen))
        if wash_guard is None:
            from app.application.manual_wash_acquisition import assert_permission_owner
            assert_permission_owner(conn, members)
        scope = members[0]
        _check_automatic_authority(conn, members)
        chosen = selected if isinstance(selected, list) else [selected]
        expected = [m["file"] for m in members]
        binding = conn.execute(
            "SELECT * FROM transfer_target_binding WHERE transfer_id=?", (key,)
        ).fetchone()
        if (
            [asdict(file) for file in chosen] != expected
            or _other_transfer(conn, scope, key)
            or row["url"] != url
            or row["drive_id"] != scope["drive_id"]
            or json.loads(row["selected_file_ids_json"]) != [f.fid for f in chosen]
            or binding is None
            or binding["drive_id"] != scope["drive_id"]
            or binding["work_root"] != row["target_dir"]
            or binding["path"] != acquisition.batch_path(row["target_dir"], key)
            or not binding["cid"]
            or binding["cid"] == "0"
            or json.loads(binding["expected_json"]) != sorted([f.name, f.size] for f in chosen)
        ):
            raise ValueError("授权、文件或目录证明已变化，未提交获取")
        require_drive_for_binding(conn, scope["drive_id"])
        now = acquisition.stamp()
        # The only state allowed to precede offload. A timeout/crash after this
        # commit must never make the operation eligible to submit again.
        conn.execute(
            "UPDATE upgrade_acquisition SET state='observe_only',updated_at=? WHERE id=?",
            (now, key),
        )
        share_code, _ = Pan115Client._share_credentials(url)
        conn.execute(
            """UPDATE transfer_job SET state='submitting',submitted_at=?,updated_at=?,
               provider_target_cid=?,submit_result_json=? WHERE id=?""",
            (
                now,
                now,
                binding["cid"],
                _json({"result": {"type": "share", "share_code": share_code}}),
                key,
            ),
        )
    return url, binding["path"], binding["cid"]


def manifest_selection(manifest: dict, fid: str | None = None) -> ShareFile:
    """V1 only supports a standalone movie, not a pack or nested files."""
    from app.domain import VIDEO_EXTENSIONS
    from app.services.organizer import is_movie_extra

    rows = manifest.get("files", [])
    if manifest.get("truncated") or not isinstance(rows, list):
        raise ValueError("分享清单不完整")
    videos = []
    for entry in rows:
        if PurePosixPath(entry["name"]).suffix.lower() in VIDEO_EXTENSIONS:
            videos.append(entry)
    if (
        len(videos) != 1
        or (fid is not None and videos[0]["fileId"] != fid)
        or videos[0]["parents"]
        or is_movie_extra(videos[0]["name"])
    ):
        raise ValueError("不是可唯一确认的独立电影文件")
    value = ShareFile(videos[0]["fileId"], videos[0]["name"], videos[0]["size"])
    value.validate()
    return value


def _verified_manifest_file(
    conn: sqlite3.Connection, scope: dict, manifest: dict, fid: str | None = None
) -> ShareFile:
    if "episode_id" not in scope:
        return manifest_selection(manifest, fid)
    from app.application.upgrade_episode_proof import exact_episode_file

    file = exact_episode_file(
        conn, scope["episode_id"], scope["origin_id"], scope["origin_sha256"], manifest
    )
    if (
        file.declaration_id != scope["source_statement"]
        or file.dependency_sha256 != scope["source_dependency"]
        or (fid is not None and file.fid != fid)
    ):
        raise ValueError("分享分集文件或源编号已经变化")
    return ShareFile(file.fid, file.name, file.size)


async def prepare(
    conn: sqlite3.Connection,
    root_id: str,
    run_id: str,
    item_id: str,
    resource_id: str,
    drive_id: str,
    client: Any,
) -> dict:
    """Read exact provider scope and mint a short-lived, private approval ticket."""
    from app.security import redact_sensitive

    if not enabled() or conn.in_transaction:
        raise ValueError("获取未开启或核对无法独立执行")
    scope, url = _current(conn, root_id, run_id, item_id, resource_id)
    if scope["drive_id"] != drive_id or _other_transfer(conn, scope):
        raise ValueError("获取账号或原请求已变化，请先核对原结果")
    listing = await client.walk_share(
        url, names_work=lambda _: True, max_directories=8 if "episode_id" in scope else 1
    )
    file = _verified_manifest_file(conn, scope, listing)
    _validate_file_scope(scope, file)
    expires = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
    key = str(uuid4())
    with write_transaction(conn):
        latest, _ = _current(conn, root_id, run_id, item_id, resource_id)
        if latest != scope or not enabled() or _other_transfer(conn, scope):
            raise ValueError("获取依据已变化，请重新预览")
        require_drive_for_binding(conn, drive_id)
        conn.execute(
            "DELETE FROM upgrade_acquisition_preview WHERE expires_at<=?", (acquisition.stamp(),)
        )
        conn.execute(
            "INSERT INTO upgrade_acquisition_preview VALUES(?,?,?,?)",
            (key, item_id, _json(dict(scope, file=asdict(file))), expires),
        )
    return dict(previewId=key, expiresAt=expires, name=redact_sensitive(file.name), size=file.size)


def authorize_prepared(
    conn: sqlite3.Connection,
    root_id: str,
    run_id: str,
    item_id: str,
    key: str,
    version: int,
    target: str,
) -> str:
    """Only accept a ticket saved by the server after an exact provider listing."""
    with write_transaction(conn):
        row = conn.execute(
            """SELECT scope_json FROM upgrade_acquisition_preview
               WHERE id=? AND item_id=? AND expires_at>?""",
            (key, item_id, acquisition.stamp()),
        ).fetchone()
        if not row:
            raise ValueError("获取预览已失效，请重新核对")
        scope = json.loads(row["scope_json"])
        if (scope["root_id"], scope["run_id"], scope["item_id"], scope["run_version"]) != (
            root_id,
            run_id,
            item_id,
            version,
        ):
            raise ValueError("获取预览不属于此计划或版本")
        result = authorize(
            conn,
            root_id,
            run_id,
            item_id,
            scope["resource_id"],
            ShareFile(**scope["file"]),
            _hash(scope),
            target,
        )
        conn.execute("DELETE FROM upgrade_acquisition_preview WHERE id=?", (key,))
        return result


def group_suggestions(conn: sqlite3.Connection, root: str, run: str) -> list[dict]:
    """Recommend a bounded group from existing catalog rows, without provider IO."""
    from app.security import redact_sensitive
    from app.services.filesystem_catalog.query import CatalogQuery

    groups: dict[tuple[str, str], dict] = {}
    with CatalogQuery(conn).snapshot():
        items = conn.execute(
            """SELECT i.id FROM upgrade_item i JOIN upgrade_run r ON r.id=i.run_id
               JOIN media_asset a ON a.id=i.asset_id AND a.current_version_id=i.version_id
               WHERE r.id=? AND r.root_id=? AND r.rule_id IS NULL AND r.state='preview'
                 AND i.state IN ('search','review') AND a.state='present'
               ORDER BY a.path LIMIT 161""",
            (run, root),
        ).fetchall()
        if len(items) > 160:
            return []  # Ask for a narrower preview; don't silently truncate a group.
        for item in items:
            work, sources = upgrades.catalog_source_rows(conn, run, item["id"], root)
            if not work.get("episode_id") or not work.get("drive_id"):
                continue
            for source in sources:
                url = source.get("transfer_url") or ""
                if (
                    not is_115_share(url)
                    or source.get("transfer_type") != "share"
                    or source.get("access_code_review_required")
                    or source.get("share_hash") != resource_share_hash(url)
                ):
                    continue
                key = (work["drive_id"], resource_url_hash(url))
                group = groups.get(key)
                if group is None:
                    if _other_transfer(
                        conn,
                        dict(drive_id=key[0], share_hash=source["share_hash"], url_hash=key[1]),
                    ):
                        continue
                    group = groups[key] = dict(
                        id=_hash([run, *key]),
                        title=redact_sensitive(source["title"]),
                        selections=[],
                    )
                group["selections"].append((item["id"], source["resource_id"]))
    return sorted(
        (group for group in groups.values() if 2 <= len(group["selections"]) <= 40),
        key=lambda group: (-len(group["selections"]), group["id"]),
    )[:8]


async def prepare_group(
    conn: sqlite3.Connection,
    root_id: str,
    run_id: str,
    selections: list[tuple[str, str]],
    drive_id: str,
    client: Any,
) -> dict:
    """One provider read / one explicit preview for a bounded set of exact episodes."""
    from app.security import redact_sensitive

    if not enabled() or conn.in_transaction or not 2 <= len(selections) <= 40:
        raise ValueError("批次需要 2 至 40 个可核对的分集")
    scopes, urls = [], set()
    with write_transaction(conn):
        for item, resource in selections:
            scope, url = _current(conn, root_id, run_id, item, resource)
            if scope["drive_id"] != drive_id or not scope.get("episode_id"):
                raise ValueError("所选分集不属于同一账号或编号未核对")
            scopes.append(scope)
            urls.add(url)
        if len(urls) != 1 or _other_transfer(conn, scopes[0]):
            raise ValueError("请选同一分享，已有原请求不能重复获取")
    manifest = await client.walk_share(
        next(iter(urls)), names_work=lambda _: True, max_directories=8
    )
    with write_transaction(conn):
        frozen = [
            dict(scope, file=asdict(_verified_manifest_file(conn, scope, manifest)))
            for scope in scopes
        ]
        _select_members(conn, frozen)
        require_drive_for_binding(conn, drive_id)
        if not enabled() or _other_transfer(conn, frozen[0]):
            raise ValueError("获取依据已变化，请重新预览")
        expires = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
        key = str(uuid4())
        conn.execute(
            "DELETE FROM upgrade_acquisition_preview WHERE expires_at<=?", (acquisition.stamp(),)
        )
        conn.execute(
            "INSERT INTO upgrade_acquisition_preview VALUES(?,?,?,?)",
            (key, frozen[0]["item_id"], _json({"members": frozen}), expires),
        )
    return dict(
        previewId=key,
        expiresAt=expires,
        items=[
            dict(
                itemId=member["item_id"],
                name=redact_sensitive(member["file"]["name"]),
                size=member["file"]["size"],
            )
            for member in frozen
        ],
    )


def authorize_group(
    conn: sqlite3.Connection,
    root_id: str,
    run_id: str,
    key: str,
    version: int,
    target: str,
) -> str:
    if not enabled():
        raise ValueError("获取未开启")
    with write_transaction(conn):
        saved = conn.execute(
            "SELECT scope_json FROM upgrade_acquisition_preview WHERE id=? AND expires_at>?",
            (key, acquisition.stamp()),
        ).fetchone()
        if not saved:
            raise ValueError("获取预览已失效，请重新核对")
        members = json.loads(saved["scope_json"]).get("members") or []
        if len(members) < 2 or any(
            (scope["root_id"], scope["run_id"], scope["run_version"]) != (root_id, run_id, version)
            for scope in members
        ):
            raise ValueError("批次授权不属于此计划或版本")
        members, url = _select_members(conn, members)
        identifier = _insert_permission(conn, members, url, target)
        conn.execute("DELETE FROM upgrade_acquisition_preview WHERE id=?", (key,))
        return identifier


def _defer_observation(conn: sqlite3.Connection, key: str, row: Any, due: str) -> None:
    with write_transaction(conn):
        current = conn.execute("SELECT state,next_check_at FROM upgrade_acquisition WHERE id=?", (key,)).fetchone()
        if not current or current["state"] != "observe_only":
            return
        if acquisition.preserve_provider_deadline(conn, row, due):
            saved = conn.execute("SELECT provider_next_check_at FROM transfer_job WHERE id=?", (key,)).fetchone()
            latest = acquisition.future_provider_deadline(saved[0], current["next_check_at"])
            if latest:
                conn.execute("UPDATE upgrade_acquisition SET next_check_at=? WHERE id=? AND state='observe_only'", (latest, key))


async def advance(conn: sqlite3.Connection, key: str, client: Any, *, wash_guard=None) -> str:
    """Process one persisted permission with the existing account's 115 client."""
    from app.services.pan115 import Pan115DirectoryError, Pan115DirectoryPendingError

    row = conn.execute(
        """SELECT a.state AS acquisition_state,a.scope_json,t.* FROM upgrade_acquisition a
           JOIN transfer_job t ON t.id=a.transfer_id WHERE a.id=?""",
        (key,),
    ).fetchone()
    if not row:
        raise ValueError("获取记录不存在")
    state = row["acquisition_state"]
    if not enabled() or state not in {"authorized", "observe_only"}:
        return state
    from app.application.manual_wash_acquisition import authorize_owner
    authorize_owner(conn, key, wash_guard, "observe" if state == "observe_only" else "send")
    if state == "observe_only" and (due := acquisition.future_provider_deadline(row["provider_next_check_at"])):
        _defer_observation(conn, key, row, due)
        return state
    members = _members(json.loads(row["scope_json"]))
    selection = [ShareFile(**member["file"]) for member in members]
    if state == "authorized":
        try:
            _check_automatic_authority(conn, members)
            _, url = _select_members(conn, members)
            if _other_transfer(conn, members[0], key):
                raise ValueError("原授权或同来源的获取记录已变化")
            live = await client.walk_share(
                url,
                names_work=lambda _: True,
                max_directories=8 if "episode_id" in members[0] else 1,
                **({"max_seconds": 30} if wash_guard is not None else {}),
            )
            if any(
                _verified_manifest_file(conn, member, live, file.fid) != file
                for member, file in zip(members, selection, strict=True)
            ):
                raise ValueError("选中的分享文件已经变化")
            def before_directory_write():
                _check_automatic_authority(conn, members)
                authorize_owner(conn, key, wash_guard, "send")
            await acquisition.bind_empty(
                conn, client, dict(row), [(f.name, f.size) for f in selection],
                authorize=before_directory_write,
            )
            url, path, cid = consume(conn, key, selection, wash_guard=wash_guard)
        except Pan115DirectoryPendingError:
            return "authorized"  # Resume read-only directory checks; no transfer was submitted.
        except InventoryUnavailable:
            raise
        except (ValueError, Pan115DirectoryError):
            # Only cancel a not-yet-consumed permit; another runner could have
            # committed the claim already, including if its response is delayed.
            with write_transaction(conn):
                changed = conn.execute(
                    """UPDATE upgrade_acquisition SET state='blocked',updated_at=?
                       WHERE id=? AND state='authorized'""",
                    (acquisition.stamp(), key),
                ).rowcount
                if changed:
                    conn.execute(
                        "UPDATE transfer_job SET state='cancelled',updated_at=? WHERE id=? AND state='pending'",
                        (acquisition.stamp(), key),
                    )
            return "blocked" if changed else "observe_only"
        # Durable before the external action. Propagated exceptions are handled
        # by the runner; they never restore "authorized" or permit a resubmit.
        authorize_owner(conn, key, wash_guard, "consumed")
        result = await client.offload(
            url, path, target_cid=cid, file_ids=[selected.fid for selected in selection]
        )
        with write_transaction(conn):
            if result.get("type") != "share" or result.get("target_cid") != cid:
                # Preserve contradictory evidence across restart; never fall
                # back to the pre-submit manifest after a target mismatch.
                conn.execute("UPDATE transfer_job SET failure_code='provider_target_mismatch' WHERE id=?", (key,))
            else:
                conn.execute(
                    """UPDATE transfer_job SET submit_result_json=?,provider_receive_id=?,updated_at=?
                       WHERE id=? AND state='submitting'""",
                    (
                        _json(
                            {
                                "result": {
                                    "type": "share",
                                    "share_code": Pan115Client._share_credentials(url)[0],
                                    "duplicate": bool(result.get("duplicate")),
                                    "accepted": result.get("accepted"),
                                    "provider_target_cid": result.get("provider_target_cid"),
                                    "provider_file_refs": result.get("provider_file_refs") or [],
                                }
                            }
                        ),
                        result.get("provider_receive_id"),
                        acquisition.stamp(),
                        key,
                    ),
                )
            if due := acquisition.future_provider_deadline(result.get("provider_next_check_at")):
                saved = conn.execute("SELECT * FROM transfer_job WHERE id=?", (key,)).fetchone()
                if saved["state"] == "submitting":
                    _defer_observation(conn, key, saved, due)
        return "observe_only"

    binding = conn.execute(
        "SELECT * FROM transfer_target_binding WHERE transfer_id=?", (key,)
    ).fetchone()
    if not binding or not row["submit_result_json"] or row["failure_code"]:
        return "observe_only"
    submitted = json.loads(row["submit_result_json"])
    if submitted.get("result", {}).get("accepted") is False and not row["provider_receive_id"]:
        return "observe_only"  # An explicit rejection cannot use a file-list-only fallback.
    exact_receipt: dict = {}
    observation_options: dict[str, Any] = {"exact_selection": True, "exact_receipt": exact_receipt} if wash_guard is not None else {}
    remote_state, files, due = await acquisition.observe(
        client,
        {**dict(row), "submit_result": submitted},
        binding, **observation_options,
    )
    if due:
        _defer_observation(conn, key, row, due)
        return "observe_only"
    by_name = {(f["name"], f["size"]): f for f in files}
    valid = (
        remote_state == "verified"
        and len(files) == len(selection)
        and len(by_name) == len(files)
        and set(by_name) == {(f.name, f.size) for f in selection}
    )
    with write_transaction(conn):
        current = conn.execute(
            """SELECT a.state,t.last_checked_at,t.discovered_files_json,t.submit_result_json
               FROM upgrade_acquisition a JOIN transfer_job t ON t.id=a.transfer_id WHERE a.id=?""",
            (key,),
        ).fetchone()
        if not current or current["state"] != "observe_only":
            return str(current["state"]) if current else "blocked"
        if (current["submit_result_json"] != row["submit_result_json"]
                or current["last_checked_at"] != row["last_checked_at"]):
            return "observe_only"  # Another observer already consumed this sample.
        if wash_guard is not None:
            # Work may have waited in the account coordinator, or the lease may
            # have expired after the HTTP response. Never accept it on a new owner.
            authorize_owner(conn, key, wash_guard, "observe")
            if valid and not wash_guard.pin_receipt(exact_receipt.get("id")):
                return "observe_only"
        # Without a bound receipt ID, a single early listing must never become
        # a managed candidate. Persist the sample so a restart cannot bypass it.
        if not row["provider_receive_id"]:
            now = datetime.now(timezone.utc)
            prior = current["last_checked_at"]
            sample = _json(files) if valid else None
            if not prior or not valid or current["discovered_files_json"] != sample:
                conn.execute(
                    "UPDATE transfer_job SET last_checked_at=?,discovered_files_json=? WHERE id=?",
                    (now.isoformat(), sample, key),
                )
                return "observe_only"
            if now < datetime.fromisoformat(prior) + timedelta(seconds=30):
                return "observe_only"
        if not valid:
            return "observe_only"
        if wash_guard is not None:
            conn.execute("UPDATE transfer_job SET provider_receive_id=COALESCE(provider_receive_id,?) WHERE id=?",
                         (exact_receipt["id"], key))
        acquisition.register_files(conn, row, files)
        any_valid = False
        for member, chosen in zip(members, selection, strict=True):
            try:
                _select_members(conn, [member])
                identity = _json(member["identity"])
                any_valid = True
            except ValueError:
                # Record exact output even when a member's proof was revoked
                # during receive. Never offer it as a candidate for replacement.
                identity = None
            got = by_name[(chosen.name, chosen.size)]
            record = conn.execute(
                "SELECT id FROM cloud_file WHERE drive_id=? AND fid=? AND transfer_id=?",
                (row["drive_id"], got["id"], key),
            ).fetchone()
            if not record:
                raise ValueError("获取文件未持久化")
            conn.execute(
                "UPDATE cloud_file SET identity_json=? WHERE id=?", (identity, record["id"])
            )
            conn.execute(
                """UPDATE upgrade_acquisition_member SET cloud_file_id=?,outcome=?
                   WHERE acquisition_id=? AND item_id=?""",
                (record["id"], "candidate" if identity else "review", key, member["item_id"]),
            )
        result_state = "candidate" if any_valid else "blocked"
        conn.execute(
            "UPDATE upgrade_acquisition SET state=?,updated_at=? WHERE id=?",
            (result_state, acquisition.stamp(), key),
        )
        conn.execute(
            """UPDATE transfer_job SET state='completed',receive_phase='completed',discovered_files_json=?,
               updated_at=? WHERE id=? AND state='submitting'""",
            (_json(files), acquisition.stamp(), key),
        )
    return result_state


def isolated_temp_root(temp_dir: str | None, library_dir: str | None) -> str:
    if not temp_dir or not library_dir:
        raise ValueError("未配置独立获取目录")
    paths = [PurePosixPath(temp_dir), PurePosixPath(library_dir)]
    for raw, value in zip((temp_dir, library_dir), paths, strict=True):
        if not value.is_absolute() or not value.name or ".." in value.parts or str(value) != raw:
            raise ValueError("获取或媒体库目录无效")
    temp, library = paths
    candidate = temp.parent / "洗版候选"
    if (
        temp == candidate
        or library == candidate
        or library in candidate.parents
        or candidate in library.parents
    ):
        raise ValueError("独立获取与媒体库不能使用重叠目录")
    return str(temp)


async def step(engine: Any) -> bool:
    """Low-priority acquisition polling, using the normal account client and pacing."""
    conn = engine.conn
    if not enabled():
        return False
    now = datetime.now(timezone.utc)
    with write_transaction(conn):
        row = conn.execute(
            """SELECT a.id,a.drive_id,a.state,t.target_dir FROM upgrade_acquisition a
               JOIN transfer_job t ON t.id=a.transfer_id
               WHERE a.state IN ('authorized','observe_only')
                 AND NOT EXISTS (SELECT 1 FROM wash_group g WHERE g.transfer_id=a.transfer_id AND g.action='acquire')
                 AND (a.next_check_at IS NULL OR a.next_check_at<=?)
                 AND (t.provider_next_check_at IS NULL OR t.provider_next_check_at<=?)
               ORDER BY COALESCE(a.next_check_at,a.created_at),a.id LIMIT 1""",
            (now.isoformat(), now.isoformat()),
        ).fetchone()
        if not row:
            return False
        # Reserve one read slot for this job. A second worker or restart won't
        # run hot when an account or provider is temporarily unavailable.
        conn.execute(
            "UPDATE upgrade_acquisition SET next_check_at=? WHERE id=?",
            ((now + timedelta(minutes=2)).isoformat(), row["id"]),
        )
    try:
        if row["state"] == "authorized":
            temp = PurePosixPath(
                isolated_temp_root(
                    getattr(engine.config, "tempDir", None),
                    getattr(engine.config, "targetDir", None),
                )
            )
            if row["target_dir"] != str(temp.parent / "洗版候选" / temp.name):
                raise ValueError("已授权的获取目录与当前配置不一致")
        _, client = engine.drive(row["drive_id"])
        await advance(conn, row["id"], client)
    except (ValueError, RuntimeError, OSError, httpx.HTTPError) as exc:
        # Provider exceptions may contain share URLs or configuration details.
        logging.getLogger(__name__).warning("获取候选暂未核实：%s", type(exc).__name__)
        delay = getattr(exc, "retry_after", None)
        if isinstance(delay, (int, float)) and delay > 120:
            with write_transaction(conn):
                conn.execute(
                    "UPDATE upgrade_acquisition SET next_check_at=MAX(COALESCE(next_check_at,''),?) WHERE id=?",
                    (not_before(datetime.now(timezone.utc), delay).isoformat(), row["id"]),
                )
    return True



def _check_automatic_authority(conn, members: list[dict]) -> None:
    from app.application.automatic_upgrade_budget import validate_reservation

    if any(member.get("automatic_rule") for member in members):
        if not all(member.get("automatic_rule") for member in members):
            raise ValueError("自动获取不能混合人工授权")
        now = datetime.now(timezone.utc)
        for scope in members:
            validate_reservation(conn, scope["budget_id"], scope, now=now)


async def authorize_single_automatic(conn, root_id, run_id, item_id, drive_id, client, target):
    """Use a durable budget slot to read one exact film and enqueue a single-use permit."""
    from app.application.automatic_upgrade_budget import reserve

    if conn.in_transaction:
        raise ValueError("自动获取需要独立的数据库事务")
    scope, url = _current(conn, root_id, run_id, item_id, "", automatic=True)
    if scope["drive_id"] != drive_id or scope["identity"]["kind"] != "movie":
        raise ValueError("自动获取电影或账号已变化")
    key = reserve(conn, item_id, scope["share_hash"], datetime.now(timezone.utc))
    scope["budget_id"] = key
    listing = await client.walk_share(url, names_work=lambda _: True, max_directories=1)
    file = _verified_manifest_file(conn, scope, listing)
    _validate_file_scope(scope, file)
    with write_transaction(conn):
        selected, latest_url = _select_members(conn, [dict(scope, file=asdict(file))])
        _check_automatic_authority(conn, selected)
        return _insert_permission(conn, selected, latest_url, target)



def automatic_episode_group(conn, root, run) -> tuple[list[dict], str]:
    """Return one unambiguous share covering all currently eligible episode items."""
    items = conn.execute(
        """SELECT i.id FROM upgrade_item i WHERE i.run_id=? AND i.state='search'
           ORDER BY i.asset_id LIMIT 41""", (run,),
    ).fetchall()
    if not 2 <= len(items) <= 40:
        raise ValueError("自动剧集批次需要 2 至 40 集")
    pairings = [_current(conn, root, run, item["id"], "", automatic=True) for item in items]
    scopes = [scope for scope, _ in pairings]
    urls = {url for _, url in pairings}
    if (
        len(urls) != 1 or len({item["drive_id"] for item in scopes}) != 1
        or len({item["share_hash"] for item in scopes}) != 1
        or any(not item.get("episode_id") for item in scopes)
        or len({item["episode_id"] for item in scopes}) != len(scopes)
    ):
        raise ValueError("剧集候选不属于唯一账号和同一份分享")
    return scopes, next(iter(urls))


async def authorize_group_automatic(conn, root_id, run_id, drive_id, client, target):
    """Reserve one work/day budget before reading the shared provider manifest."""
    from app.application.automatic_upgrade_budget import reserve

    if conn.in_transaction:
        raise ValueError("自动获取需要独立的数据库事务")
    scopes, url = automatic_episode_group(conn, root_id, run_id)
    anchor = scopes[0]
    if anchor["drive_id"] != drive_id:
        raise ValueError("自动获取账号已变化")
    key = reserve(conn, anchor["item_id"], anchor["share_hash"], datetime.now(timezone.utc))
    for scope in scopes:
        scope.update(budget_id=key, budget_anchor=anchor["item_id"])
    _check_automatic_authority(conn, scopes)
    manifest = await client.walk_share(url, names_work=lambda _: True, max_directories=8)
    with write_transaction(conn):
        latest, _ = automatic_episode_group(conn, root_id, run_id)
        if [{k: v for k, v in scope.items() if k not in {"budget_id", "budget_anchor"}}
            for scope in scopes] != latest:
            raise ValueError("同分享分集已变化，请重新核对")
        frozen, latest_url = _select_members(conn, [
            dict(scope, file=asdict(_verified_manifest_file(conn, scope, manifest)))
            for scope in scopes
        ])
        _check_automatic_authority(conn, frozen)
        return _insert_permission(conn, frozen, latest_url, target)


async def step_automatic(engine) -> bool:
    """Consider at most one eligible automatic acquisition every two minutes."""
    from app.application.automatic_upgrade_budget import require_enabled

    try:
        require_enabled()
    except ValueError:
        return False
    now = datetime.now(timezone.utc)
    if getattr(engine, "_automatic_upgrade_after", now) > now:
        return False
    engine._automatic_upgrade_after = now + timedelta(minutes=2)
    root = (getattr(engine.config, "inventory", None) or {}).get("rootId")
    if not root:
        return False
    try:
        target = isolated_temp_root(
            getattr(engine.config, "tempDir", None), getattr(engine.config, "targetDir", None),
        )
    except ValueError:
        return False
    conn = engine.conn
    recent = (now - timedelta(days=1)).isoformat()
    rows = conn.execute(
        """SELECT MIN(i.id) AS id,r.id AS run_id,json_extract(u.policy_json,'$.kind') AS kind
           FROM upgrade_item i JOIN upgrade_run r ON r.id=i.run_id
           JOIN upgrade_rule u ON u.id=r.rule_id AND u.version=r.rule_version AND u.root_id=r.root_id
           WHERE r.root_id=? AND r.state='preview' AND i.state='search'
           AND u.enabled=1 AND u.deleted_at IS NULL
           AND json_extract(u.policy_json,'$.autoAcquire')=1
           AND NOT EXISTS (SELECT 1 FROM automatic_upgrade_budget b
             WHERE b.work_key=json_extract(u.policy_json,'$.kind')||':'||
               json_extract(u.policy_json,'$.tmdbId') AND b.reserved_at>?)
           GROUP BY r.id ORDER BY r.created_at,r.id LIMIT 8""", (root, recent),
    ).fetchall()
    for item in rows:
        try:
            if item["kind"] == "tv":
                group, _ = automatic_episode_group(conn, root, item["run_id"])
                scope = group[0]
            else:
                scope, _ = _current(conn, root, item["run_id"], item["id"], "", automatic=True)
        except ValueError:
            continue
        try:
            _, client = engine.drive(scope["drive_id"])
            if item["kind"] == "tv":
                await authorize_group_automatic(conn, root, item["run_id"], scope["drive_id"], client, target)
            else:
                await authorize_single_automatic(
                    conn, root, item["run_id"], item["id"], scope["drive_id"], client, target,
                )
            return True
        except ValueError:
            return False
        except (RuntimeError, OSError, httpx.HTTPError) as exc:
            logging.getLogger(__name__).warning("自动获取暂不可用：%s", type(exc).__name__)
            return False
    return False
