from __future__ import annotations
from dataclasses import dataclass
from typing import Callable
import json
import sqlite3
from app.transactions import repository_write
import uuid
from datetime import timedelta
from typing import Any, Dict, Iterable, Optional, Tuple

from app.domain import (
    normalize_share_url,
    normalize_title,
    origin_works_json,
    parse_download_link_structure,
    parse_resource_structure,
    preferred_share_url,
    resource_access_code,
    resource_share_hash,
    resource_url_hash,
    resource_url_with_access,
    transfer_type_for_url,
)
from app.pipeline_store import iso, utcnow
from app.services.replacement_sources import download_source_key
from app.services.resource_coverage import ResourceCoverage
from app.services.resource_parsing import PARSER_VERSION
from app.services.resource_labels import (
    source_key as _source_key,
)


@dataclass(frozen=True)
class ResourceCatalogOriginsDependencies:
    _refresh_structured_profile_locked: Callable[..., None]


class ResourceCatalogOrigins:
    def __init__(
        self,
        conn: sqlite3.Connection,
        dependencies: ResourceCatalogOriginsDependencies,
        coverage: ResourceCoverage | None = None,
    ):
        self.conn = conn
        self.dependencies = dependencies
        self.coverage = coverage if coverage is not None else ResourceCoverage(conn)
        self._downloads: dict[str, str] = {}
        self._tail: tuple[int, str] | None = None

    def _index_downloads(self) -> None:
        """Index offline aliases lazily, without rewriting historical transfer hashes.

        New items are appended. Check the cursor's UUID too, as SQLite can
        reuse a rowid after a rollback or a Telegram cleanup.
        """
        tail = self.conn.execute("SELECT rowid,id FROM resource_item ORDER BY rowid DESC LIMIT 1").fetchone()
        current = (tail[0], tail[1]) if tail else None
        if current == self._tail:
            return
        if self._tail and not self.conn.execute(
            "SELECT 1 FROM resource_item WHERE rowid=? AND id=?", self._tail,
        ).fetchone():
            self._downloads.clear()
            self._tail = None
        start = self._tail[0] if self._tail else 0
        for row in self.conn.execute(
            """SELECT rowid,id,share_url FROM resource_item NOT INDEXED
               WHERE rowid>? AND transfer_type IN ('magnet','ed2k') ORDER BY rowid""", (start,),
        ):
            if key := download_source_key(row["share_url"]):
                self._downloads.setdefault(key, row["id"])
        self._tail = current

    def _find_item(self, url: str, share_hash: str) -> sqlite3.Row | None:
        row = self.conn.execute(
            "SELECT id,share_url,transfer_type FROM resource_item WHERE share_hash=?",
            (share_hash,),
        ).fetchone()
        if row or not (key := download_source_key(url)):
            return row
        self._index_downloads()
        resource_id = self._downloads.get(key)
        if not resource_id:
            return None
        row = self.conn.execute(
            "SELECT id,share_url,transfer_type FROM resource_item WHERE id=?", (resource_id,),
        ).fetchone()
        if row is None:
            # A non-tail row was removed. Another historical alias may remain.
            self._downloads.clear()
            self._tail = None
            return self._find_item(url, share_hash)
        return row

    def ingest(
        self,
        provider: str,
        title: str,
        share_url: str,
        *,
        source_key: Optional[str] = None,
        source_name: Optional[str] = None,
        source_url: Optional[str] = None,
        work_title: Optional[str] = None,
        access_code: Optional[str] = None,
        published_at: Optional[str] = None,
        trust_score: int = 50,
        metadata: Optional[Dict[str, Any]] = None,
        transfer_type: Optional[str] = None,
    ) -> Tuple[str, str]:
        now = iso()
        # Telegram and other providers may carry the access code only in the
        # share URL (for example a hidden button URL).  Extract it before
        # canonicalization removes the query string.  An explicit value still
        # wins, while an empty value never overwrites an existing origin code.
        access_code = str(access_code or "").strip() or resource_access_code(share_url) or None
        transfer_type = (
            transfer_type
            if transfer_type in {"share", "ed2k", "magnet"}
            else transfer_type_for_url(share_url)
        )
        if transfer_type != "share":
            access_code = None
        caption = "\n".join(value for value in (title, work_title) if value)
        # An offline-download link delivers exactly the one file it names; it
        # must not inherit the surrounding caption's season-wide span.
        structure = (
            parse_resource_structure(caption)
            if transfer_type == "share"
            else parse_download_link_structure(caption, share_url)
        )
        share_hash = resource_share_hash(share_url)
        origin_key = source_key or _source_key(
            provider, source_name, source_url, share_hash, title, published_at, access_code
        )
        with repository_write(self.conn):
            row = self._find_item(share_url, share_hash)
            resource_id = row["id"] if row else str(uuid.uuid4())
            stored_url = preferred_share_url(row["share_url"], share_url) if row else normalize_share_url(share_url)
            if row:
                self.conn.execute(
                    """UPDATE resource_item SET last_seen_at = ?, updated_at = ?,
                       share_url = ?, transfer_type = ?,
                       title = CASE WHEN length(?) > length(title) THEN ? ELSE title END,
                       work_title = COALESCE(work_title, ?)
                       WHERE id = ?""",
                    (
                        now,
                        now,
                        stored_url,
                        transfer_type,
                        title,
                        title,
                        work_title,
                        resource_id,
                    ),
                )
                self.conn.execute(
                    "DELETE FROM resource_search_fts WHERE resource_id = ?",
                    (resource_id,),
                )
                current = self.conn.execute(
                    "SELECT title, work_title FROM resource_item WHERE id = ?",
                    (resource_id,),
                ).fetchone()
                self.conn.execute(
                    "UPDATE resource_item SET normalized_title = ? WHERE id = ?",
                    (
                        normalize_title(
                            " ".join(
                                item for item in (current["title"], current["work_title"]) if item
                            )
                        ),
                        resource_id,
                    ),
                )
                self.conn.execute(
                    """INSERT INTO resource_search_fts(resource_id, title, work_title)
                       VALUES (?, ?, ?)""",
                    (resource_id, current["title"], current["work_title"] or ""),
                )
            else:
                self.conn.execute(
                    """INSERT INTO resource_item
                       (id, share_hash, share_url, cloud_type, transfer_type, title, work_title,
                        normalized_title, first_seen_at, last_seen_at, updated_at)
                       VALUES (?, ?, ?, '115', ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        resource_id,
                        share_hash,
                        stored_url,
                        transfer_type,
                        title,
                        work_title,
                        normalize_title(" ".join(item for item in (title, work_title) if item)),
                        now,
                        now,
                        now,
                    ),
                )
                self.conn.execute(
                    "INSERT INTO resource_search_fts(resource_id, title, work_title) VALUES (?, ?, ?)",
                    (resource_id, title, work_title or ""),
                )
            existing_origin = self.conn.execute(
                "SELECT id FROM resource_origin WHERE provider = ? AND source_key = ?",
                (provider, origin_key),
            ).fetchone()
            # PanSou can return the same 115 share repeatedly from one channel
            # and one post while titles or extraction-code formatting differ.
            # Those are observations of one origin, not independent sources.
            # Keep legacy source keys stable, but reuse their row when the
            # semantic PanSou identity already exists.
            if existing_origin is None and provider == "pansou" and (source_name or published_at):
                existing_origin = self.conn.execute(
                    """SELECT id, source_key FROM resource_origin
                       WHERE resource_id = ? AND provider = 'pansou'
                         AND LOWER(TRIM(COALESCE(source_name, '')))
                             = LOWER(TRIM(COALESCE(?, '')))
                         AND COALESCE(published_at, '') = COALESCE(?, '')
                       ORDER BY enabled DESC, (source_url IS NOT NULL) DESC,
                                trust_score DESC, last_seen_at DESC LIMIT 1""",
                    (resource_id, source_name, published_at),
                ).fetchone()
                if existing_origin is not None:
                    origin_key = existing_origin["source_key"]
            origin_id = existing_origin["id"] if existing_origin else str(uuid.uuid4())
            self.conn.execute(
                """INSERT INTO resource_origin
                   (id, resource_id, provider, source_key, source_name, source_url,
                    title, work_title, access_code, access_code_state, transfer_type, published_at, trust_score,
                    enabled, metadata_json, first_seen_at, last_seen_at, stale_at,
                    health_url_hash, structured_kind, structured_title,
                    structured_year, structured_season, structured_episodes_json,
                    structured_works_json, coverage_kind, structure_confidence,
                    season_guessed, classified_at, parser_version)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(provider, source_key) DO UPDATE SET
                     resource_id=excluded.resource_id,
                     source_name=COALESCE(NULLIF(excluded.source_name, ''), resource_origin.source_name),
                     source_url=COALESCE(NULLIF(excluded.source_url, ''), resource_origin.source_url),
                     title=CASE WHEN length(excluded.title) > length(resource_origin.title)
                                THEN excluded.title ELSE resource_origin.title END,
                     work_title=COALESCE(NULLIF(excluded.work_title, ''), resource_origin.work_title),
                     access_code=COALESCE(NULLIF(excluded.access_code, ''), resource_origin.access_code),
                     transfer_type=excluded.transfer_type,
                     access_code_state=CASE WHEN NULLIF(excluded.access_code, '') IS NOT NULL
                                           THEN 'configured' ELSE resource_origin.access_code_state END,
                     published_at=COALESCE(excluded.published_at, resource_origin.published_at),
                     trust_score=MAX(resource_origin.trust_score, excluded.trust_score),
                     enabled=1, metadata_json=excluded.metadata_json,
                     last_seen_at=excluded.last_seen_at, stale_at=excluded.stale_at,
                     health_url_hash=CASE WHEN excluded.access_code IS NOT NULL
                                                AND excluded.access_code != ''
                                           THEN excluded.health_url_hash
                                           ELSE resource_origin.health_url_hash END,
                     structured_kind=excluded.structured_kind,
                     structured_title=excluded.structured_title,
                     structured_year=excluded.structured_year,
                     structured_season=excluded.structured_season,
                     structured_episodes_json=excluded.structured_episodes_json,
                     structured_works_json=excluded.structured_works_json,
                     coverage_kind=excluded.coverage_kind,
                     structure_confidence=excluded.structure_confidence,
                     season_guessed=excluded.season_guessed,
                     classified_at=excluded.classified_at,
                     parser_version=excluded.parser_version,
                     failure_code=NULL, failure_detail=NULL""",
                (
                    origin_id,
                    resource_id,
                    provider,
                    origin_key,
                    source_name,
                    source_url,
                    title,
                    work_title,
                    (access_code or "").strip() or None,
                    "configured" if (access_code or "").strip() else "missing",
                    transfer_type,
                    published_at,
                    max(0, min(int(trust_score), 100)),
                    json.dumps(metadata or {}, ensure_ascii=False),
                    now,
                    now,
                    iso(utcnow() + timedelta(days=90)) if provider == "pansou" else None,
                    resource_url_hash(
                        resource_url_with_access(
                            stored_url,
                            (access_code or "").strip() or None,
                        )
                    ),
                    structure.kind,
                    structure.title,
                    structure.year,
                    structure.season,
                    json.dumps(structure.episodes),
                    origin_works_json(structure),
                    structure.coverage_kind,
                    structure.confidence,
                    int(structure.season_guessed),
                    now,
                    PARSER_VERSION,
                ),
            )
            self.coverage.replace_origin(origin_id, structure)
            # 解析刚刚又跑了一遍。这份分享要是已经被转存回来的文件打过脸，观测
            # 结论必须重新压上去，否则同一个包每被 PanSou 发现一次就复活一次。
            self.coverage.apply_observed(resource_id, preserve_confirmed=True)
            self.dependencies._refresh_structured_profile_locked(resource_id)
        return resource_id, origin_id

    def ingest_pansou(self, query_id: str, hits: Iterable[Any]) -> int:
        count = 0
        with repository_write(self.conn):
            self.conn.execute("DELETE FROM resource_query_result WHERE query_id = ?", (query_id,))
            for rank, hit in enumerate(hits):
                resource_id, origin_id = self.ingest(
                    "pansou",
                    hit.title,
                    hit.link,
                    source_key=_source_key(
                        "pansou",
                        str(hit.source or "").strip().casefold(),
                        resource_share_hash(hit.link),
                        hit.published_at,
                    ),
                    source_name=hit.source or "PanSou",
                    work_title=hit.work_title,
                    access_code=hit.password,
                    published_at=hit.published_at,
                    metadata={"queryId": query_id},
                )
                self.conn.execute(
                    """INSERT OR REPLACE INTO resource_query_result
                       (query_id, resource_id, origin_id, rank) VALUES (?, ?, ?, ?)""",
                    (query_id, resource_id, origin_id, rank),
                )
                count += 1
        return count

    def update_origin_access_code(
        self,
        origin_id: str,
        access_code: str,
        share_url: Optional[str] = None,
    ) -> bool:
        """Fill a missing origin code without changing catalog identity/profile."""
        code = str(access_code or "").strip()
        if not code:
            return False
        row = self.conn.execute(
            "SELECT resource_id, share_url FROM resource_origin JOIN resource_item "
            "ON resource_item.id = resource_origin.resource_id WHERE resource_origin.id = ?",
            (origin_id,),
        ).fetchone()
        if not row:
            return False
        candidate_url = share_url or row["share_url"]
        with self.conn:
            changed = self.conn.execute(
                """UPDATE resource_origin SET
                       access_code = CASE WHEN NULLIF(TRIM(access_code), '') IS NULL
                                          THEN ? ELSE access_code END,
                       access_code_state = CASE WHEN NULLIF(TRIM(access_code), '') IS NULL
                                                THEN 'configured' ELSE COALESCE(access_code_state, 'configured') END,
                       health_url_hash = CASE WHEN NULLIF(TRIM(access_code), '') IS NULL
                                             THEN ? ELSE health_url_hash END,
                       failure_code = CASE WHEN failure_code = 'access_code_invalid'
                                           THEN NULL ELSE failure_code END,
                       failure_detail = CASE WHEN failure_code = 'access_code_invalid'
                                             THEN NULL ELSE failure_detail END,
                       last_seen_at = ?
                   WHERE id = ? AND NULLIF(TRIM(access_code), '') IS NULL""",
                (
                    code,
                    resource_url_hash(
                        resource_url_with_access(
                            normalize_share_url(candidate_url),
                            code,
                        )
                    ),
                    iso(),
                    origin_id,
                ),
            ).rowcount
        return bool(changed)

    def set_origin_access_code_state(
        self,
        origin_id: str,
        access_code: Optional[str],
        state: str,
        share_url: Optional[str] = None,
    ) -> bool:
        """Replace a Telegram origin code during an explicit reconciliation.

        This is intentionally separate from the legacy fill-only helper: a
        readable message with no unambiguous code must be allowed to clear an
        incorrectly inherited value, while an unavailable message is handled
        by the caller without touching the row.
        """
        if state not in {"configured", "missing", "needs_review", "source_unavailable"}:
            raise ValueError("访问码状态无效")
        row = self.conn.execute(
            """SELECT origin.resource_id, item.share_url
                 FROM resource_origin origin
                 JOIN resource_item item ON item.id = origin.resource_id
                WHERE origin.id = ?""",
            (origin_id,),
        ).fetchone()
        if not row:
            return False
        code = str(access_code or "").strip() or None
        base_url = normalize_share_url(share_url or row["share_url"])
        health_hash = resource_url_hash(resource_url_with_access(base_url, code))
        with self.conn:
            changed = self.conn.execute(
                """UPDATE resource_origin SET access_code = ?, access_code_state = ?,
                           health_url_hash = ?,
                           failure_code = CASE WHEN failure_code = 'access_code_invalid'
                                               THEN NULL ELSE failure_code END,
                           failure_detail = CASE WHEN failure_code = 'access_code_invalid'
                                                 THEN NULL ELSE failure_detail END,
                           last_seen_at = ?
                     WHERE id = ?""",
                (code, state, health_hash, iso(), origin_id),
            ).rowcount
        return bool(changed)

    def mark_origin_access_code_review(self, origin_id: str, state: str) -> bool:
        """Change review state while preserving the last known code."""
        if state not in {"needs_review", "source_unavailable"}:
            raise ValueError("访问码复核状态无效")
        with self.conn:
            changed = self.conn.execute(
                "UPDATE resource_origin SET access_code_state = ?, last_seen_at = ? WHERE id = ?",
                (state, iso(), origin_id),
            ).rowcount
        return bool(changed)
