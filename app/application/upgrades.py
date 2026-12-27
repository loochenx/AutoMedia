"""Asset-scoped upgrade decisions, independent of subscriptions and missing-episode counts."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
import re
import sqlite3
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator
from app.contracts.subscriptions import SubscriptionSourcePreference
from app.services.organizer import _quality_tokens, _quality_axes


class Policy(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["movie", "tv"]
    tmdbId: int = Field(gt=0)
    season: int | None = Field(default=None, ge=0)
    excludeSeasons: list[int] = Field(default_factory=list, max_length=100)
    excludeEpisodes: list[str] = Field(default_factory=list, max_length=1000)
    resolution: Literal[720, 1080, 2160] | None = None
    dynamic: list[Literal["SDR", "HDR", "DV"]] = Field(default_factory=list, max_length=3)
    depth: Literal[8, 10, 12] | None = None
    codec: Literal["H.264", "H.265"] | None = None
    audio: str = Field(default="", max_length=64)
    include: list[str] = Field(default_factory=list, max_length=20)
    exclude: list[str] = Field(default_factory=list, max_length=20)
    preferredSource: SubscriptionSourcePreference | None = None
    maxBytes: int | None = Field(default=None, gt=0)
    hours: Literal[6, 12, 24, 72] = 24
    autoAcquire: bool = False
    autoReplace: bool = False

    @model_validator(mode="after")
    def valid_scope(self):
        if self.kind == "movie" and (
            self.season is not None or self.excludeSeasons or self.excludeEpisodes
        ):
            raise ValueError("电影不能设置季集范围")
        if any(
            not re.fullmatch(r"S[0-9]{2,4}E[0-9]{2,5}", key)
            or int(key.split("E")[1]) <= 0
            or key != f"S{int(key[1:key.index('E')]):02d}E{int(key.split('E')[1]):02d}"
            for key in self.excludeEpisodes
        ):
            raise ValueError("排除分集须使用 S01E01 格式")
        if any(not term.strip() or len(term) > 100 for term in [*self.include, *self.exclude]):
            raise ValueError("关键词无效")
        return self

    def scope(self):
        return f"{self.kind}/{self.tmdbId}/{self.season if self.season is not None else '*'}"

    def matches(self, identity: dict) -> bool:
        season, episode = identity.get("season"), identity.get("episode")
        return (
            self.kind == identity.get("kind")
            and self.tmdbId == identity.get("tmdb_id")
            and (
                self.kind == "movie"
                or (
                    type(season) is int
                    and type(episode) is int
                    and episode > 0
                    and (self.season is None or season == self.season)
                    and season not in self.excludeSeasons
                    and f"S{season:02d}E{episode:02d}" not in self.excludeEpisodes
                )
            )
        )


def specs(name: str) -> dict:
    name = os.path.basename(name) + ".media"
    tokens = _quality_tokens(name)
    res, _, depth = _quality_axes(name)
    return {
        "resolution": {1: 720, 2: 1080, 3: 2160}.get(res or 0),
        "depth": depth,
        "dynamic": next((t for t in tokens if t in ("SDR", "HDR", "DV")), None),
        "codec": next((t for t in tokens if t in ("H.264", "H.265")), None),
        "audio": next(
            (
                t
                for t in tokens
                if t.startswith(("AAC", "DD", "FLAC", "TrueHD", "DTS", "AC3", "EAC3"))
            ),
            None,
        ),
    }


def reached(policy: Policy, values: dict) -> bool:
    return (
        bool(policy.resolution or policy.dynamic or policy.depth or policy.codec or policy.audio)
        and (not policy.resolution or (values.get("resolution") or 0) >= policy.resolution)
        and (not policy.depth or (values.get("depth") or 0) >= policy.depth)
        and (not policy.dynamic or values.get("dynamic") in policy.dynamic)
        and (not policy.codec or values.get("codec") == policy.codec)
        and (not policy.audio or policy.audio.casefold() in (values.get("audio") or "").casefold())
    )


def compare(policy: Policy, old: dict, new: dict, name: str, size: int) -> str:
    """Unknown never ranks below a known value. Size can only break a tie."""
    if reached(policy, old):
        return "satisfied"
    if (
        policy.maxBytes
        and (not size or size > policy.maxBytes)
        or any(t.casefold() in name.casefold() for t in policy.exclude)
        or any(t.casefold() not in name.casefold() for t in policy.include)
        or policy.codec
        and new.get("codec") != policy.codec
        or policy.audio
        and policy.audio.casefold() not in (new.get("audio") or "").casefold()
        or policy.dynamic
        and new.get("dynamic") not in policy.dynamic
    ):
        return "excluded"
    better = False
    for key in ("resolution", "depth", "dynamic"):
        a, b = old.get(key), new.get(key)
        goal = getattr(policy, key)
        if a is None or b is None:
            if a is not None or goal:
                return "unknown"
            continue
        if key == "dynamic":
            if a != b:
                if a != "SDR" or b not in ("HDR", "DV") or b not in policy.dynamic:
                    return "incompatible"
                better = True
        elif b < a:
            return "downgrade"
        elif goal and a < goal and b > a:
            better = True
    if policy.codec:
        old_codec = old.get("codec")
        if old_codec is None:
            return "unknown"
        if old_codec != policy.codec:
            better = True
    return "upgrade" if better else "unchanged"


def assets(conn, root_id):
    return conn.execute(
        """SELECT a.id,a.path,a.current_version_id,v.observation_json,
        f.id AS old_id,f.original_path,f.drive_id,f.ownership FROM media_asset a
        JOIN asset_version v ON v.id=a.current_version_id AND v.asset_id=a.id
        LEFT JOIN cloud_file_reference ref ON ref.owner=v.id AND ref.kind='asset' AND ref.active=1
        LEFT JOIN cloud_file f ON f.id=ref.file_id
        WHERE a.root_id=? AND a.state='present' AND json_extract(v.observation_json,'$.status')='verified'
        ORDER BY a.path""",
        (root_id,),
    )


def _spec_evidence(conn, file_id: str | None, name: str):
    from app.application.verified_media_specs import existing_inspection

    tracks = existing_inspection(conn, file_id) if file_id else None
    if tracks is None:
        return {"specs": specs(name), "evidence": "filename_only"}, None
    return {
        "specs": tracks.as_values(),
        "evidence": "conflicting_tracks" if tracks.conflicts else "inspected_tracks",
    }, tracks


def _same_spec_evidence(conn, frozen: dict, observed: dict) -> bool:
    live, _ = _spec_evidence(conn, observed["id"], observed["original_path"])
    return live["specs"] == frozen["specs"] and live["evidence"] == frozen.get("evidence", "filename_only")


def candidates(conn, asset, policy: Policy):
    identity = json.loads(asset["observation_json"]).get("identity")
    if not identity or not policy.matches(identity):
        return []
    from app.application.verified_media_specs import verified_compare

    old, old_tracks = _spec_evidence(conn, asset["old_id"], asset["original_path"] or asset["path"])
    rows = conn.execute(
        """SELECT * FROM cloud_file f WHERE f.identity_json=? AND state='candidate'
        AND NOT EXISTS(SELECT 1 FROM cloud_file_reference r WHERE r.file_id=f.id AND active=1)
        AND (? IS NULL OR drive_id=?) ORDER BY id""",
        (json.dumps(identity, sort_keys=True), asset["drive_id"], asset["drive_id"]),
    )
    options = []
    for row in rows:
        new, new_tracks = _spec_evidence(conn, row["id"], row["original_path"])
        reason = compare(policy, old["specs"], new["specs"], row["original_path"], row["size"])
        if "conflicting_tracks" in {old["evidence"], new["evidence"]}:
            reason = "unknown"
        elif old_tracks and new_tracks and reason != "excluded":
            reason = verified_compare(policy, old_tracks, new_tracks)
        if reason not in {"excluded", "downgrade", "incompatible"}:
            options.append(
                {
                    "fileId": row["id"],
                    "path": row["path"],
                    "size": row["size"],
                    **new,
                    "reason": reason,
                }
            )
    return sorted(
        options,
        key=lambda r: (
            r["reason"] == "upgrade",
            r["evidence"] == "inspected_tracks",
            reached(policy, r["specs"]),
            r["specs"]["resolution"] or 0,
            r["specs"]["depth"] or 0,
            r["size"],
        ),
        reverse=True,
    )


MAX_PREVIEW_OPTIONS = 8
_FILE_FACTS = ("id", "drive_id", "fid", "original_path", "path", "size", "ownership",
               "identity_json", "state", "transfer_id")


def _cloud_fact(conn, key):
    row = conn.execute("SELECT * FROM cloud_file WHERE id=?", (key,)).fetchone()
    if row is None:
        return None
    # Keep the provider code out of preview responses. A changed code still
    # invalidates authorization, even if the rest of the metadata looks alike.
    from hashlib import sha256
    return {
        **{name: row[name] for name in _FILE_FACTS},
        "provider_sha256": sha256(row["pickcode"].encode()).hexdigest(),
    }


def freeze_options(conn, item_id: str, asset, options: list[dict]) -> None:
    current = dict(
        versionId=asset["current_version_id"],
        path=asset["path"],
        file=_cloud_fact(conn, asset["old_id"]),
        **_spec_evidence(conn, asset["old_id"], asset["original_path"] or asset["path"])[0],
    )
    conn.executemany(
        """INSERT INTO upgrade_preview_option(item_id,file_id,rank,current_json,candidate_json)
           VALUES(?,?,?,?,?)""",
        (
            (item_id, option["fileId"], index, json.dumps(current, sort_keys=True),
             json.dumps({**option, "file": _cloud_fact(conn, option["fileId"])}, sort_keys=True))
            for index, option in enumerate(options[:MAX_PREVIEW_OPTIONS])
        ),
    )


def preview_options(conn, item_id: str) -> tuple[dict | None, list[dict]]:
    found = conn.execute(
        """SELECT current_json,candidate_json FROM upgrade_preview_option
           WHERE item_id=? ORDER BY rank""", (item_id,),
    ).fetchall()
    if not found:
        return None, []
    saved = json.loads(found[0]["current_json"])
    current_file = saved["file"]
    current = {
        "specs": saved["specs"], "path": saved["path"],
        "size": current_file["size"] if current_file else None,
        "ownership": current_file["ownership"] if current_file else "unknown",
        "evidence": saved.get("evidence", "filename_only"),
    }
    result = []
    for row in found:
        saved_candidate = json.loads(row["candidate_json"])
        frozen = saved_candidate.pop("file")
        if frozen is None:
            continue
        result.append({
            **saved_candidate,
            "evidence": saved_candidate.get("evidence", "filename_only"),
            "selectable": bool(current_file and current_file["ownership"] in {"system", "user"}
                               and frozen["ownership"] == "system"
                               and _cloud_fact(conn, frozen["id"]) == frozen
                               and "conflicting_tracks" not in {current["evidence"], saved_candidate.get("evidence")}
                               and _same_spec_evidence(conn, saved, current_file)
                               and _same_spec_evidence(conn, saved_candidate, frozen)),
        })
    return current, result


def select_frozen_option(conn, run_id: str, item_id: str, file_id: str, version_id: str) -> None:
    row = conn.execute(
        """SELECT o.current_json,o.candidate_json,a.path,a.current_version_id,ref.file_id AS old_id
           FROM upgrade_preview_option o JOIN upgrade_item i ON i.id=o.item_id
           JOIN media_asset a ON a.id=i.asset_id
           JOIN cloud_file_reference ref ON ref.owner=a.current_version_id
               AND ref.kind='asset' AND ref.active=1
           WHERE i.run_id=? AND i.id=? AND i.version_id=? AND i.state='review' AND o.file_id=?
             AND a.current_version_id=i.version_id AND a.state='present'""",
        (run_id, item_id, version_id, file_id),
    ).fetchall()
    if len(row) != 1:
        raise ValueError("候选或在库版本已变化，请重新预览")
    saved = json.loads(row[0]["current_json"])
    candidate = json.loads(row[0]["candidate_json"])
    if (
        not saved["file"] or not candidate["file"]
        or (saved["versionId"], saved["path"], saved["file"])
        != (row[0]["current_version_id"], row[0]["path"], _cloud_fact(conn, row[0]["old_id"]))
        or candidate["file"] != _cloud_fact(conn, file_id)
        or "conflicting_tracks" in {saved.get("evidence"), candidate.get("evidence")}
        or not _same_spec_evidence(conn, saved, saved["file"])
        or not _same_spec_evidence(conn, candidate, candidate["file"])
    ):
        raise ValueError("候选或在库版本已变化，请重新预览")
    conn.execute("UPDATE upgrade_item SET file_id=?,reason=? WHERE id=?", (file_id, candidate["reason"], item_id))


def catalog_source_rows(
    conn,
    run_id: str,
    item_id: str,
    root_id: str,
    *,
    automatic: bool = False,
    manual_wash_goal: str | None = None,
    current_format=None,
) -> tuple[dict, list[dict]]:
    """Private exact catalog look-up; results contain provider credentials."""
    from app.resource_catalog import ResourceCatalog
    from app.domain import has_auto_exclusion

    row = conn.execute(
        """SELECT r.policy_json,r.version AS run_version,r.rule_id,r.rule_version,i.version_id,i.state,a.path,
                  v.observation_json,f.original_path,f.id AS file_id,f.drive_id,
                  e.episode_id,e.output_tmdb_id,e.output_season,e.output_episode
           FROM upgrade_item i JOIN upgrade_run r ON r.id=i.run_id
           JOIN media_asset a ON a.id=i.asset_id AND a.current_version_id=i.version_id
           JOIN asset_version v ON v.id=i.version_id
           LEFT JOIN cloud_file_reference ref ON ref.owner=v.id AND ref.kind='asset' AND ref.active=1
           LEFT JOIN cloud_file f ON f.id=ref.file_id
           LEFT JOIN episode_asset_identity e ON e.asset_version_id=v.id
           WHERE r.id=? AND i.id=? AND r.root_id=? AND r.state='preview'
             AND (r.rule_id IS NOT NULL)=? AND a.root_id=r.root_id AND a.state='present'
             AND (r.rule_id IS NULL OR EXISTS(
               SELECT 1 FROM upgrade_rule u WHERE u.id=r.rule_id AND u.version=r.rule_version
               AND u.root_id=r.root_id AND u.enabled=1 AND u.deleted_at IS NULL))
             AND json_extract(v.observation_json,'$.status')='verified'""",
        (run_id, item_id, root_id, automatic),
    ).fetchall()
    if len(row) != 1:
        raise ValueError("资产或计划已变化，请重新预览")
    work = row[0]
    identity = json.loads(work["observation_json"]).get("identity")
    policy = Policy.model_validate_json(work["policy_json"])
    if not identity or not policy.matches(identity):
        raise ValueError("作品身份或目标范围已变化，请重新预览")
    tmdb_id, kind = identity["tmdb_id"], identity["kind"]
    season, episode = identity.get("season") or 0, identity.get("episode") or 0
    key = work["episode_id"]
    if kind == "tv" and (
        not key or (tmdb_id, season, episode)
        != (work["output_tmdb_id"], work["output_season"], work["output_episode"])
    ):
        return {}, []  # Never fall back to title-only or loose episode matching.
    old = specs(work["original_path"] or work["path"])
    sources = ResourceCatalog(conn).structured_search(
        tmdb_id, kind, season, episode, limit=30, episode_identity_id=key,
        preferred_source=policy.preferredSource,
    )
    result = []
    for source in sources:
        explicit_numbering = (
            kind == "tv" and source.get("reviewed_numbering_manual")
            and not has_auto_exclusion(" ".join((source.get("title") or "",source.get("work_title") or "")))
        )
        if not explicit_numbering and (source.get("auto_excluded") or not source.get("high_confidence")):
            continue
        if (automatic or kind == "tv") and not conn.execute(
            """SELECT 1 FROM resource_origin o JOIN resource_item i ON i.id=o.resource_id
               WHERE o.id=? AND i.id=? AND o.enabled=1 AND i.permanent_state IS NULL
                 AND (o.stale_at IS NULL OR julianday(o.stale_at)>julianday('now'))""",
            (source["origin_id"],source["resource_id"]),
        ).fetchone():
            continue
        value = specs(source["title"])
        if manual_wash_goal is not None and current_format is not None:
            from app.application import manual_wash

            if not manual_wash._declared(source["title"], manual_wash_goal, current_format, partial=True):
                continue
            reason = "upgrade"
        else:
            reason = compare(policy, old, value, source["title"], 0)
            if reason not in {"upgrade", "unknown"}:
                continue
        result.append({**source, "specs": value, "reason": reason})
    # An automatic caller must see every candidate from the bounded search, and
    # refuse a saturated page instead of assuming it contains the only source.
    if manual_wash_goal is not None:
        return {**dict(work), "identity": identity}, result
    return {**dict(work), "identity": identity}, (
        result if automatic and len(sources) < 30 else ([] if automatic else result[:MAX_PREVIEW_OPTIONS])
    )


def catalog_candidates(conn, run_id: str, item_id: str, root_id: str) -> list[dict]:
    """Read-only public projection; never include provider URLs or access codes."""
    from app.domain import is_115_share, resource_share_hash
    from app.security import redact_sensitive

    work, candidates = catalog_source_rows(conn, run_id, item_id, root_id)
    identity = work.get("identity", {})
    confirmed = set()
    if identity.get("kind") == "movie" and work.get("drive_id") and work.get("state") in {"search", "review"}:
        confirmed = {row[0] for row in conn.execute(
            """SELECT b.resource_id FROM resource_media_binding b JOIN catalog_media m ON m.id=b.media_id
               WHERE m.tmdb_id=? AND m.media_kind='movie' AND b.match_state='confirmed'
                 AND m.release_date GLOB '[0-9][0-9][0-9][0-9]-*'""", (identity["tmdb_id"],),
        )}
    return [
        {
            "title": redact_sensitive(source["title"]),
            "source": redact_sensitive(source.get("source") or ""),
            "specs": source["specs"],
            "reason": source["reason"],
            "evidence": "catalog_title_only",
            "resourceId": source["resource_id"],
            "canCheckFile": bool(
                (source["resource_id"] in confirmed or (identity.get("kind") == "tv" and work.get("episode_id")))
                and source.get("transfer_type") == "share"
                and is_115_share(source.get("transfer_url") or "")
                and resource_share_hash(source.get("transfer_url") or "") == source.get("share_hash")
                and not source.get("access_code_review_required")
            ),
        }
        for source in candidates
    ]


def plan(conn, root_id, policy: Policy, selected: list[str], rule=None) -> str:
    from app.application.verified_media_specs import verified_compare

    identifier = str(uuid4())
    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        "INSERT INTO upgrade_run VALUES(?,?,?,?,?,?,1,?)",
        (
            identifier,
            root_id,
            rule["id"] if rule else None,
            rule["version"] if rule else None,
            policy.model_dump_json(),
            "preview",
            now,
        ),
    )
    count = 0
    for asset in assets(conn, root_id):
        identity = json.loads(asset["observation_json"]).get("identity")
        if (
            not identity
            or not policy.matches(identity)
            or (selected and asset["id"] not in selected)
        ):
            continue
        count += 1
        old, inspected = _spec_evidence(conn, asset["old_id"], asset["original_path"] or asset["path"])
        options = candidates(conn, asset, policy)
        candidate = options[0] if options else None
        status = "review" if candidate else "search"
        reason = candidate["reason"] if candidate else "no_candidate"
        satisfied = (
            inspected is not None and verified_compare(policy, inspected, inspected) == "satisfied"
        ) if rule else old["evidence"] != "conflicting_tracks" and reached(policy, old["specs"])
        if satisfied:
            status = reason = "satisfied"
        elif rule and asset["ownership"] != "system":
            status, reason = "review", "ownership"
        elif rule and candidate and reason == "upgrade":
            # File names are preselection evidence only. A trusted probe must
            # independently confirm the actual tracks before automatic writes.
            status, reason = "review", (
                "verified_candidate" if inspected and candidate["evidence"] == "inspected_tracks" else "probe_required"
            )
        item_id = str(uuid4())
        conn.execute(
            """INSERT INTO upgrade_item(id,run_id,asset_id,version_id,file_id,state,reason)
            VALUES(?,?,?,?,?,?,?)""",
            (
                item_id,
                identifier,
                asset["id"],
                asset["current_version_id"],
                candidate["fileId"] if candidate else None,
                status,
                reason,
            ),
        )
        if not rule and status == "review":
            freeze_options(conn, item_id, asset, options)
    if selected and count != len(set(selected)):
        raise ValueError("所选资产已变化")
    if not count and not rule:
        raise ValueError("没有可核验的已入库版本")
    return identifier


def _dedupe_rule_preview(conn: sqlite3.Connection, run: str, rule: sqlite3.Row) -> str:
    """Keep one actionable snapshot of the same rule version and evidence."""
    previous = conn.execute(
        """SELECT id,state FROM upgrade_run WHERE rule_id=? AND rule_version=?
           AND id!=? AND state IN ('preview','satisfied') ORDER BY created_at DESC,id LIMIT 1""",
        (rule["id"], rule["version"], run),
    ).fetchone()
    if not previous:
        return run

    def facts(identifier: str) -> list[tuple]:
        return [
            tuple(row)
            for row in conn.execute(
                """SELECT asset_id,version_id,file_id,state,reason FROM upgrade_item
                   WHERE run_id=? ORDER BY asset_id""",
                (identifier,),
            )
        ]

    fresh = conn.execute("SELECT state FROM upgrade_run WHERE id=?", (run,)).fetchone()
    if fresh["state"] == "authorized":
        if previous["state"] == "preview":
            conn.execute(
                "UPDATE upgrade_run SET state='superseded',version=version+1 WHERE id=?",
                (previous["id"],),
            )
        return run
    if facts(run) == facts(previous["id"]):
        # The new preview is still internal to this transaction; no command
        # or operation can have observed it or refer to its provisional IDs.
        conn.execute("DELETE FROM upgrade_item WHERE run_id=?", (run,))
        conn.execute("DELETE FROM upgrade_run WHERE id=?", (run,))
        return str(previous["id"])
    elif previous["state"] == "preview":
        conn.execute(
            "UPDATE upgrade_run SET state='superseded',version=version+1 WHERE id=?",
            (previous["id"],),
        )
    return run


def check_due(conn: sqlite3.Connection, root_id: str, now: datetime) -> None:
    if not root_id or os.getenv("AUTOMEDIA_PAUSE_UPGRADES") == "1":
        return
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        for rule in conn.execute(
            """SELECT * FROM upgrade_rule WHERE root_id=? AND enabled=1
             AND deleted_at IS NULL AND next_at<=? ORDER BY next_at LIMIT 3""",
            (root_id, now.isoformat()),
        ).fetchall():
            policy = Policy.model_validate_json(rule["policy_json"])
            run = plan(conn, root_id, policy, [], rule)
            actionable = conn.execute(
                "SELECT 1 FROM upgrade_item WHERE run_id=? AND state!='satisfied'", (run,)
            ).fetchone()
            misses = min(5, rule["misses"] + 1) if actionable else 0
            if not actionable:
                conn.execute("UPDATE upgrade_run SET state='satisfied' WHERE id=?", (run,))
            queued = _queue_single_verified_replacement(conn, run) if actionable and policy.autoReplace else None
            observed = _dedupe_rule_preview(conn, run, rule)
            conn.execute(
                """UPDATE upgrade_rule_check SET run_id=?,execution_run_id=?,checked_at=?
                   WHERE rule_id=? AND rule_version=? AND checked_at IS NULL""",
                (observed, queued, now.isoformat(), rule["id"], rule["version"]),
            )
            interval = timedelta(hours=min(168, policy.hours * 2 ** max(0, misses - 1)))
            if queued:
                # Recheck the work after the queued replacement can settle,
                # without running remaining episodes against a stale scan.
                interval = timedelta(minutes=30)
            conn.execute(
                "UPDATE upgrade_rule SET next_at=?,misses=? WHERE id=?",
                ((now + interval).isoformat(), 0 if queued else misses, rule["id"]),
            )


def _queue_single_verified_replacement(conn, run: str) -> str | None:
    from app.application.replacement import authorize_automatic

    items = conn.execute(
        """SELECT * FROM upgrade_item WHERE run_id=? AND state='review'
           AND reason='verified_candidate' ORDER BY asset_id,id LIMIT 8""", (run,),
    ).fetchall()
    mixed = conn.execute(
        "SELECT COUNT(*)>1 FROM upgrade_item WHERE run_id=? AND state!='satisfied'", (run,),
    ).fetchone()[0]
    for item in items:
        conn.execute("SAVEPOINT scheduled_verified_replacement")
        try:
            selected = item["id"]
            child = run
            if mixed:
                # The preview was just created by this transaction. Keep all
                # unresolved members visible; only the chosen member leaves
                # for an independent immutable execution snapshot.
                child = str(uuid4())
                conn.execute(
                    """INSERT INTO upgrade_run SELECT ?,root_id,rule_id,rule_version,policy_json,
                       'preview',1,created_at FROM upgrade_run WHERE id=? AND state='preview'""",
                    (child, run),
                )
                if not conn.execute(
                    "UPDATE upgrade_item SET run_id=? WHERE id=? AND run_id=?", (child, selected, run),
                ).rowcount:
                    raise ValueError("待执行项目已变化")
            authorize_automatic(conn, selected)
        except (ValueError, sqlite3.IntegrityError):
            conn.execute("ROLLBACK TO scheduled_verified_replacement")
        else:
            return child
        finally:
            conn.execute("RELEASE scheduled_verified_replacement")
    return None
