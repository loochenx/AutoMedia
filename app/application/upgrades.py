"""Asset-scoped upgrade decisions, independent of subscriptions and missing-episode counts."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
import sqlite3
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator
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
    preferredSource: Literal["telegram", "rss", "pansou", "torznab"] | None = None
    maxBytes: int | None = Field(default=None, gt=0)
    hours: Literal[6, 12, 24, 72] = 24
    autoAcquire: bool = True

    @model_validator(mode="after")
    def valid_scope(self):
        if self.kind == "movie" and (
            self.season is not None or self.excludeSeasons or self.excludeEpisodes
        ):
            raise ValueError("电影不能设置季集范围")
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


def candidates(conn, asset, policy: Policy):
    identity = json.loads(asset["observation_json"]).get("identity")
    if not identity or not policy.matches(identity):
        return []
    old = specs(asset["original_path"] or asset["path"])
    rows = conn.execute(
        """SELECT * FROM cloud_file f WHERE f.identity_json=? AND state='candidate'
        AND NOT EXISTS(SELECT 1 FROM cloud_file_reference r WHERE r.file_id=f.id AND active=1)
        AND (? IS NULL OR drive_id=?) ORDER BY id""",
        (json.dumps(identity, sort_keys=True), asset["drive_id"], asset["drive_id"]),
    )
    options = []
    for row in rows:
        new = specs(row["original_path"])
        reason = compare(policy, old, new, row["original_path"], row["size"])
        if reason not in {"excluded", "downgrade", "incompatible"}:
            options.append(
                {
                    "fileId": row["id"],
                    "path": row["path"],
                    "size": row["size"],
                    "specs": new,
                    "reason": reason,
                }
            )
    return sorted(
        options,
        key=lambda r: (
            r["reason"] == "upgrade",
            reached(policy, r["specs"]),
            r["specs"]["resolution"] or 0,
            r["specs"]["depth"] or 0,
            r["size"],
        ),
        reverse=True,
    )


def plan(conn, root_id, policy: Policy, selected: list[str], rule=None) -> str:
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
    from app.application.upgrade_acquisition import catalogue, propose

    sources = None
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
        old = specs(asset["original_path"] or asset["path"])
        options = candidates(conn, asset, policy)
        candidate = options[0] if options else None
        status = "review" if candidate else "search"
        reason = candidate["reason"] if candidate else "no_candidate"
        if reached(policy, old):
            status = reason = "satisfied"
        elif rule and asset["ownership"] != "system":
            status, reason = "review", "ownership"
        elif rule and candidate and reason == "upgrade":
            # File names are preselection evidence only. A trusted probe must
            # independently confirm the actual tracks before automatic writes.
            status, reason = "review", "probe_required"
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
        if status == "search":
            if sources is None:
                sources = catalogue(conn, policy)
            propose(conn, sources, asset, identity, policy, item_id, bool(rule))
    if selected and count != len(set(selected)):
        raise ValueError("所选资产已变化")
    if not count and not rule:
        raise ValueError("没有可核验的已入库版本")
    return identifier


def check_due(
    conn: sqlite3.Connection, root_id: str, now: datetime, config=None, jobs=None
) -> None:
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
            if config:
                from app.application.upgrade_acquisition import auto_queue

                auto_queue(conn, run, config)
                if (
                    jobs
                    and os.getenv("AUTOMEDIA_ENABLE_UPGRADE_SEARCH") == "1"
                    and config.pansouAPIAddress
                ):
                    search_missing(conn, run, policy, jobs)
            actionable = conn.execute(
                "SELECT 1 FROM upgrade_item WHERE run_id=? AND state!='satisfied'", (run,)
            ).fetchone()
            misses = min(5, rule["misses"] + 1) if actionable else 0
            if not actionable:
                conn.execute("UPDATE upgrade_run SET state='satisfied' WHERE id=?", (run,))
            interval = min(168, policy.hours * 2 ** max(0, misses - 1))
            conn.execute(
                "UPDATE upgrade_rule SET next_at=?,misses=? WHERE id=?",
                ((now + timedelta(hours=interval)).isoformat(), misses, rule["id"]),
            )


def search_missing(conn, run, policy, jobs):
    """Only enqueue a work-level search. Search results still need confirmed identity."""
    media = conn.execute(
        """SELECT title FROM catalog_media WHERE tmdb_id=? AND media_kind=?""",
        (policy.tmdbId, policy.kind),
    ).fetchone()
    if (
        not media
        or not conn.execute(
            """SELECT 1 FROM upgrade_item i LEFT JOIN upgrade_source s ON i.id=s.item_id
        WHERE i.run_id=? AND i.state='search' AND s.item_id IS NULL""",
            (run,),
        ).fetchone()
    ):
        return
    jobs.enqueue(
        module="resources",
        kind="pansou_search",
        title=f"洗版检索 · {media[0]}",
        source="scheduled",
        target_type="upgrade_run",
        target_id=run,
        mode=f"{policy.kind}:{policy.tmdbId}",
        priority=90,
        metadata=dict(
            query=media[0], mediaKind=policy.kind, season=policy.season or 0, upgradeRun=run
        ),
        progress_total=1,
        progress_unit="查询",
    )
