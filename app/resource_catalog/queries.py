from __future__ import annotations
from dataclasses import dataclass
from typing import Callable
import base64
import json
import sqlite3
from typing import Any, Dict, List, Optional, Sequence, Tuple

from app.domain import (
    CandidateMatcher,
    CandidateQuality,
    canonical_share_url,
    has_auto_exclusion,
    normalize_title,
    resource_url_with_access,
    subscription_titles,
    transfer_label,
    transfer_type_for_url,
)
from app.pipeline_store import iso, utcnow
from app.services.resource_coverage import ResourceCoverage
from app.services.resource_labels import (
    coverage_label as _coverage_label,
    display_name as _display_name,
)

from app.security import redact_sensitive
from app.services.resource_health import health_is_current, resource_link_state
from app.services.resource_parsing import PARSER_VERSION
from app.services.episode_evidence import origin_fingerprint
from app.services.resource_numbering import source_covers, belongs_to_title
from app.services.season_alias import SeasonAliasStore, SiblingStore


@dataclass(frozen=True)
class ResourceCatalogQueriesDependencies:
    _binding_public: Callable[..., Dict[str, Any]]
    _media_public: Callable[..., Dict[str, Any]]
    _title_forms: Callable[..., List[str]]


class ResourceCatalogQueries:
    def __init__(
        self,
        conn: sqlite3.Connection,
        dependencies: ResourceCatalogQueriesDependencies,
        coverage: ResourceCoverage | None = None,
    ):
        self.conn = conn
        self.dependencies = dependencies
        self.coverage = coverage if coverage is not None else ResourceCoverage(conn)

    def structured_search(
        self,
        tmdb_id: int,
        media_kind: str,
        season: int,
        episode: int,
        preferred_resolution: Optional[str] = None,
        preferred_quality: Optional[str] = None,
        limit: int = 100,
        *, episode_identity_id: str | None = None, preferred_source: str | None = None,
    ) -> List[Dict[str, Any]]:
        """Return candidates only from canonical, already-structured resources."""

        if episode_identity_id is not None:
            from app.services.episode_identity.candidates import identity_resource_rows
            return self._rank_structured_rows(identity_resource_rows(self.conn,episode_identity_id),media_kind,season,episode,
                preferred_resolution,preferred_quality,limit,preferred_source)

        params: List[Any] = [int(tmdb_id), media_kind, iso()]
        coverage_clause = ""
        if media_kind == "tv":
            # ``episode = 0`` 是「整季通配」的哨兵。它只该由 ``season_pack`` 用：
            # 那是标题写了「全 N 集」的包，说自己这一季都在。``season`` 是另一回事
            # ——只读出了季号，有哪几集根本不知道，拿它通配就是替没读到的集打包票。
            # 2026-09-12 的代价：一份 2025 真人剧的 S01 包（30 集）挂着 ``season``
            # 哨兵，被动画版第 191 集的任务选中，转存 52 GB 回来一集也对不上。
            coverage_clause = """AND EXISTS (
                SELECT 1 FROM resource_episode_coverage coverage
                 WHERE coverage.binding_id = binding.id
                   AND coverage.season = ?
                   AND (coverage.episode = ?
                        OR (coverage.episode = 0
                            AND coverage.coverage_kind = 'season_pack'))
            )"""
            params.extend((int(season), int(episode)))
        # 疑似失效的资源排在最后，但仍然留在结果里：115 从来没说过它失效，
        # 只是这一次没转存成功。沉底是为了让没试过的来源先被试到——排除掉的话，
        # 只有单一来源的剧集会直接无源可用。
        rows = self.conn.execute(
            f"""SELECT item.*, binding.id AS binding_id, binding.match_state,
                       binding.confidence AS binding_confidence,
                       media.title AS media_title, media.tmdb_id,
                       origin.id AS origin_id, origin.provider, origin.source_name,
                       origin.source_url, origin.title AS origin_title,
                       origin.work_title AS origin_work_title, origin.access_code,
                       origin.access_code_state,
                       origin.transfer_type AS origin_transfer_type,
                       origin.published_at, origin.trust_score,
                       origin.coverage_kind AS origin_coverage_kind,
                       origin.structured_season, origin.structured_episodes_json,
                       origin.season_guessed,origin.observed_coverage_json,origin.structured_works_json,
                       origin.structured_title AS origin_structured_title
                FROM resource_media_binding binding
                JOIN catalog_media media ON media.id = binding.media_id
                JOIN resource_item item ON item.id = binding.resource_id
                JOIN resource_origin origin ON origin.resource_id = item.id
                WHERE media.tmdb_id = ? AND media.media_kind = ?
                  AND binding.match_state IN ('auto', 'confirmed')
                  AND binding.confidence >= 90
                  AND item.permanent_state IS NULL AND origin.enabled = 1
                  AND origin.provider!='manual_identity'
                  AND (binding.match_state='confirmed' OR origin.parser_version={PARSER_VERSION})
                  AND (origin.stale_at IS NULL OR origin.stale_at > ?)
                  {coverage_clause}
                ORDER BY CASE WHEN item.suspected_state IS NULL THEN 0
                              ELSE 1 END ASC,
                         binding.confidence DESC, origin.trust_score DESC,
                         item.last_seen_at DESC LIMIT 1000""",
            params,
        ).fetchall()
        if media_kind == "tv":
            media = self.conn.execute("SELECT title,original_title FROM catalog_media WHERE tmdb_id=? AND media_kind='tv'", (tmdb_id,)).fetchone()
            titles = [value for value in media if value] if media else []
            for sub in self.conn.execute("SELECT * FROM subscription WHERE tmdb_id=? AND kind='tv'", (tmdb_id,)):
                titles.extend(subscription_titles(dict(sub)))
            aliases = SeasonAliasStore(self.conn).applied_map(tmdb_id)
            blocking = SiblingStore(self.conn).blocking_titles(tmdb_id)
            rows = [row for row in rows if row["match_state"] == "confirmed"
                    or source_covers(dict(row), titles, aliases, season, episode, row["origin_id"], blocking=blocking)]
            rows = [*rows, *self._unseasoned_rows(tmdb_id, episode, blocking)]
        return self._rank_structured_rows(rows,media_kind,season,episode,preferred_resolution,preferred_quality,limit,preferred_source)

    def _rank_structured_rows(self,rows: Sequence[Any],media_kind: str,season: int,episode: int,
                             preferred_resolution: str | None,preferred_quality: str | None,limit: int,
                             preferred_source: str | None = None) -> list[dict]:
        grouped: Dict[str, Dict[str, Any]] = {}
        for raw in rows:
            row = dict(raw)
            verified = row["binding_id"] is not None
            origin_proof = row.get('identity_source_sha256') or origin_fingerprint({**row, "title": row["origin_title"], "work_title": row["origin_work_title"]})
            item = grouped.setdefault(
                row["id"],
                {
                    "resource_id": row["id"],
                    "share_hash": row["share_hash"],
                    "title": row["origin_title"] or row["title"],
                    "url": row["share_url"],
                    "work_title": row.get("origin_work_title") or row.get("work_title"),
                    "transfer_type": row.get("origin_transfer_type")
                    or row.get("transfer_type")
                    or "share",
                    "published_at": row.get("published_at"),
                    "origin_id": row["origin_id"],
                    "origin_evidence_sha256": origin_proof,
                    "source": row.get("source_name") or row["provider"],
                    "sources": [],
                    "source_count": 0,
                    "access_code_configured": False,
                    "access_code": str(row.get("access_code") or "") or None,
                    "access_code_state": row.get("access_code_state")
                    or ("configured" if row.get("access_code") else "missing"),
                    "health_url": resource_url_with_access(
                        row["share_url"], row.get("access_code")
                    ),
                    "trust_score": 0,
                    "title_matched": True,
                    "season_matched": verified,
                    "episode_matched": True,
                    "high_confidence": verified,
                    "auto_excluded": False,
                    # 一条资源可以有好几个来源，标题各写各的。只要**有一个**来源的季号
                    # 是解析猜出来的，这条就算存疑——转存前那道闸宁可多问一句。
                    "season_guessed": False,
                    "match_reasons": ["已核对稳定剧集身份", "主 TMDB 输出坐标有效"] if row.get('identity_matched') else ["已绑定 TMDB 媒体", "已结构化覆盖季集"] if verified else ["标题声明集号，转存前核对分享文件；尚未确认季号"],
                    "coverage_kind": 'episode' if row.get('identity_matched') else self.coverage.for_task(
                        row["binding_id"], media_kind, season, episode
                    ) if verified else "unverified_episode",
                    "coverage_episode_count": 1 if row.get('identity_matched') else self.coverage.count(row["binding_id"]) if verified else 0,
                    **CandidateQuality.score(
                        " ".join(
                            value
                            for value in (row.get("origin_title"), row.get("origin_work_title"))
                            if value
                        ),
                        preferred_resolution,
                        preferred_quality,
                    ),
                },
            )
            if preferred_source:
                item.setdefault("source_preferred", row["provider"] == preferred_source)
            item["sources"].append(
                {
                    "provider": row["provider"],
                    "name": row.get("source_name") or row["provider"],
                    "sourceUrl": row.get("source_url"),
                    "publishedAt": row.get("published_at"),
                    "trustScore": int(row.get("trust_score") or 0),
                    "accessCode": str(row.get("access_code") or "") or None,
                    "accessCodeConfigured": bool(row.get("access_code")),
                    "accessCodeState": row.get("access_code_state")
                    or ("configured" if row.get("access_code") else "missing"),
                    "accessCodeReviewRequired": row.get("access_code_state")
                    in {"needs_review", "source_unavailable"},
                    "transferType": row.get("origin_transfer_type")
                    or row.get("transfer_type")
                    or "share",
                    "transferLabel": transfer_label(
                        row.get("origin_transfer_type") or row.get("transfer_type") or "share"
                    ),
                }
            )
            item["source_count"] += 1
            item["auto_excluded"] = item["auto_excluded"] or bool(row.get("reviewed_numbering_manual")) or has_auto_exclusion(
                " ".join(str(value) for value in (row.get("origin_title"), row.get("origin_work_title")) if value)
            )
            if row.get("reviewed_numbering_manual") and "已核对来源编号，转存需另行确认" not in item["match_reasons"]:
                item["match_reasons"].append("已核对来源编号，转存需另行确认")
            if row.get("reviewed_numbering_manual"):
                item["reviewed_numbering_manual"] = True
            if item["auto_excluded"]:
                item["high_confidence"] = False
            item["season_guessed"] = item["season_guessed"] or (bool(row.get("season_guessed")) and not row.get('identity_matched'))
            item["access_code_configured"] = item["access_code_configured"] or bool(
                row.get("access_code")
            )
            if row.get("access_code_state") in {"needs_review", "source_unavailable"}:
                item["access_code_review_required"] = True
            if int(row.get("trust_score") or 0) > item["trust_score"]:
                item["trust_score"] = int(row.get("trust_score") or 0)
                item["origin_id"] = row["origin_id"]
                if preferred_source:
                    item["source_preferred"] = row["provider"] == preferred_source
                item["origin_evidence_sha256"] = origin_proof
                item["access_code"] = str(row.get("access_code") or "") or None
                item["health_url"] = resource_url_with_access(
                    row["share_url"], row.get("access_code")
                )
                item["access_code_state"] = row.get("access_code_state") or (
                    "configured" if row.get("access_code") else "missing"
                )
        for item in grouped.values():
            item["transfer_type"] = item.get("transfer_type") or transfer_type_for_url(
                item.get("url") or ""
            )
            item["transfer_url"] = (
                resource_url_with_access(item["url"], item.get("access_code"))
                if item["transfer_type"] == "share"
                else item["url"]
            )
            item["transferUrl"] = item["transfer_url"]
            item["link_check_applicable"] = item["transfer_type"] == "share"
            item["linkCheckApplicable"] = item["link_check_applicable"]
            if not item["link_check_applicable"]:
                item["access_code"] = None
                item["access_code_configured"] = False
            item["accessCodeState"] = (
                (
                    item.get("access_code_state")
                    or ("configured" if item.get("access_code") else "missing")
                )
                if item["link_check_applicable"]
                else "missing"
            )
            item["accessCodeReviewRequired"] = (
                bool(
                    item.get("access_code_review_required")
                    or item["accessCodeState"] in {"needs_review", "source_unavailable"}
                )
                if item["link_check_applicable"]
                else False
            )
        return sorted(
            grouped.values(),
            key=lambda item: (
                item["high_confidence"],
                item["quality_score"],
                item.get("source_preferred", False),
                item["source_count"],
                item["trust_score"],
                item.get("published_at") or "",
            ),
            reverse=True,
        )[: max(1, min(int(limit), 100))]

    def _unseasoned_rows(self, tmdb_id: int, episode: int, blocking: list[dict]) -> list[sqlite3.Row]:
        """Tentative share claims, never canonical coverage or an offline write."""
        media = self.conn.execute("SELECT * FROM catalog_media WHERE tmdb_id=? AND media_kind='tv'", (tmdb_id,)).fetchone()
        if not media:
            return []
        if self.conn.execute("SELECT COUNT(*) FROM catalog_media WHERE media_kind='tv' AND normalized_title=?",
                             (media["normalized_title"],)).fetchone()[0] != 1:
            return []
        titles = {media["title"], media["original_title"]} - {None}
        for sub in self.conn.execute("SELECT * FROM subscription WHERE tmdb_id=? AND kind='tv'", (tmdb_id,)):
            titles.update(subscription_titles(dict(sub)))
        rows = self.conn.execute(
            """SELECT item.*, NULL AS binding_id, 'tentative' AS match_state, 0 AS binding_confidence,
                media.title AS media_title,media.tmdb_id,origin.id AS origin_id,origin.provider,
                origin.source_name,origin.source_url,origin.title AS origin_title,origin.work_title AS origin_work_title,
                origin.access_code,origin.access_code_state,origin.transfer_type AS origin_transfer_type,
                origin.published_at,origin.trust_score,origin.coverage_kind AS origin_coverage_kind,
                origin.structured_season,origin.structured_episodes_json,origin.season_guessed,
                origin.observed_coverage_json,origin.structured_works_json,origin.structured_title AS origin_structured_title
            FROM resource_origin origin JOIN resource_item item ON item.id=origin.resource_id
            JOIN catalog_media media ON media.id=?
            WHERE (origin.structured_kind='tv' OR origin.structured_kind IS NULL) AND origin.structured_season IS NULL
              AND origin.parser_version=? AND origin.enabled=1 AND origin.transfer_type='share'
              AND origin.season_guessed=1 AND item.permanent_state IS NULL
              AND (origin.stale_at IS NULL OR origin.stale_at>?)
              AND (""" + " OR ".join("origin.structured_title LIKE ?" for _ in titles) + """ )
              AND json_valid(origin.structured_episodes_json)
              AND EXISTS (SELECT 1 FROM json_each(origin.structured_episodes_json) WHERE value=?)
              AND NOT EXISTS (SELECT 1 FROM resource_media_binding b WHERE b.resource_id=item.id
                              AND b.match_state='confirmed' AND b.media_id!=media.id)
            ORDER BY origin.trust_score DESC,origin.last_seen_at DESC LIMIT 100""",
            (media["id"], PARSER_VERSION, iso(), *["%" + t + "%" for t in sorted(titles)], episode),
        ).fetchall()
        return [row for row in rows if belongs_to_title(row["origin_structured_title"], list(titles), blocking)]

    def search(
        self,
        titles: Sequence[str],
        season: int,
        episode: int,
        media_kind: str,
        preferred_resolution: Optional[str] = None,
        preferred_quality: Optional[str] = None,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        title_forms = {form for title in titles for form in self.dependencies._title_forms(title)}
        if not title_forms:
            return []
        rows = self.conn.execute(
            """SELECT item.*, origin.id AS origin_id, origin.provider,
                      origin.source_name, origin.source_url, origin.title AS origin_title,
                      origin.work_title AS origin_work_title, origin.access_code,
                      origin.access_code_state, origin.published_at, origin.trust_score,
                      origin.transfer_type AS origin_transfer_type,
                      origin.failure_code
                      ,origin.metadata_json
               FROM resource_item item
               JOIN resource_origin origin ON origin.resource_id = item.id
               WHERE origin.enabled = 1
                 AND (origin.stale_at IS NULL OR origin.stale_at > ?)
                 AND item.permanent_state IS NULL
               ORDER BY item.last_seen_at DESC LIMIT 3000""",
            (iso(),),
        ).fetchall()
        grouped: Dict[str, Dict[str, Any]] = {}
        for raw in rows:
            row = dict(raw)
            try:
                origin_metadata = json.loads(row.get("metadata_json") or "{}")
            except json.JSONDecodeError:
                origin_metadata = {}
            searchable = " ".join(
                value
                for value in (
                    row.get("origin_title"),
                    row.get("origin_work_title"),
                    row.get("title"),
                    row.get("work_title"),
                )
                if value
            )
            normalized = normalize_title(searchable)
            if not any(form in normalized for form in title_forms):
                continue
            match = CandidateMatcher.evaluate(
                searchable, titles, int(season), int(episode), media_kind
            )
            if not match["title_matched"]:
                continue
            item = grouped.setdefault(
                row["id"],
                {
                    "resource_id": row["id"],
                    "share_hash": row["share_hash"],
                    "title": row["origin_title"] or row["title"],
                    "url": row["share_url"],
                    "work_title": row.get("origin_work_title") or row.get("work_title"),
                    "transfer_type": row.get("origin_transfer_type")
                    or row.get("transfer_type")
                    or "share",
                    "published_at": row.get("published_at"),
                    "origin_id": row["origin_id"],
                    "source": row.get("source_name") or row["provider"],
                    "sources": [],
                    "source_count": 0,
                    "access_code_configured": False,
                    "access_code": str(row.get("access_code") or "") or None,
                    "access_code_state": row.get("access_code_state")
                    or ("configured" if row.get("access_code") else "missing"),
                    "health_url": resource_url_with_access(
                        row["share_url"], row.get("access_code")
                    ),
                    "trust_score": 0,
                    "ambiguous_origin": False,
                    **match,
                    **CandidateQuality.score(searchable, preferred_resolution, preferred_quality),
                },
            )
            item["sources"].append(
                {
                    "provider": row["provider"],
                    "name": row.get("source_name") or row["provider"],
                    "sourceUrl": row.get("source_url"),
                    "publishedAt": row.get("published_at"),
                    "trustScore": int(row.get("trust_score") or 0),
                    "accessCode": str(row.get("access_code") or "") or None,
                    "accessCodeConfigured": bool(row.get("access_code")),
                    "accessCodeState": row.get("access_code_state")
                    or ("configured" if row.get("access_code") else "missing"),
                    "accessCodeReviewRequired": row.get("access_code_state")
                    in {"needs_review", "source_unavailable"},
                    "transferType": row.get("origin_transfer_type")
                    or row.get("transfer_type")
                    or "share",
                    "transferLabel": transfer_label(
                        row.get("origin_transfer_type") or row.get("transfer_type") or "share"
                    ),
                }
            )
            item["source_count"] += 1
            item["access_code_configured"] = item["access_code_configured"] or bool(
                row.get("access_code")
            )
            item["ambiguous_origin"] = item["ambiguous_origin"] or bool(
                origin_metadata.get("multiLinkAmbiguous")
            )
            if int(row.get("trust_score") or 0) > item["trust_score"]:
                item["trust_score"] = int(row.get("trust_score") or 0)
                item["origin_id"] = row["origin_id"]
                item["access_code"] = str(row.get("access_code") or "") or None
                item["health_url"] = resource_url_with_access(
                    row["share_url"], row.get("access_code")
                )
            if row.get("published_at") and (
                not item.get("published_at") or row["published_at"] > item["published_at"]
            ):
                item["published_at"] = row["published_at"]

        results = []
        for item in grouped.values():
            item["transfer_type"] = item.get("transfer_type") or transfer_type_for_url(
                item.get("url") or ""
            )
            item["transfer_url"] = (
                resource_url_with_access(item["url"], item.get("access_code"))
                if item["transfer_type"] == "share"
                else item["url"]
            )
            item["transferUrl"] = item["transfer_url"]
            item["link_check_applicable"] = item["transfer_type"] == "share"
            item["linkCheckApplicable"] = item["link_check_applicable"]
            if not item["link_check_applicable"]:
                item["access_code"] = None
                item["access_code_configured"] = False
            item["accessCodeState"] = (
                (
                    item.get("access_code_state")
                    or ("configured" if item.get("access_code") else "missing")
                )
                if item["link_check_applicable"]
                else "missing"
            )
            item["accessCodeReviewRequired"] = (
                bool(
                    item.get("access_code_review_required")
                    or item["accessCodeState"] in {"needs_review", "source_unavailable"}
                )
                if item["link_check_applicable"]
                else False
            )
            source_names = list(
                dict.fromkeys(source["name"] for source in item["sources"] if source.get("name"))
            )
            item["source"] = " · ".join(source_names[:3])
            word_excluded = has_auto_exclusion(item["title"])
            excluded = word_excluded or item["ambiguous_origin"]
            item["auto_excluded"] = excluded
            reasons = []
            if item["title_matched"]:
                reasons.append("标题匹配")
            if item["season_matched"]:
                reasons.append("季度匹配")
            if item["episode_matched"]:
                reasons.append("集数覆盖")
            if item["source_count"] > 1:
                reasons.append(f"{item['source_count']} 个来源交叉验证")
            if word_excluded:
                reasons.append("包含自动排除词")
            if item["ambiguous_origin"]:
                reasons.append("多链接消息需人工确认")
            item["match_reasons"] = reasons
            item["high_confidence"] = bool(item["high_confidence"] and not excluded)
            results.append(item)
        return sorted(
            results,
            key=lambda item: (
                item["high_confidence"],
                item["episode_matched"],
                item["season_matched"],
                item["quality_score"],
                item["source_count"],
                item["trust_score"],
                item.get("published_at") or "",
            ),
            reverse=True,
        )[: max(1, min(int(limit), 100))]

    def list_resources(
        self,
        *,
        query: Optional[str] = None,
        cloud_type: Optional[str] = None,
        transfer_type: Optional[str] = None,
        provider: Optional[str] = None,
        link_state: Optional[str] = None,
        access_code: Optional[str] = None,
        source_state: Optional[str] = None,
        sort: str = "last_seen",
        cursor: Optional[str] = None,
        limit: int = 50,
    ) -> Dict[str, Any]:
        clauses: List[str] = []
        params: List[Any] = []
        now = iso()
        if cloud_type:
            clauses.append("item.cloud_type = ?")
            params.append(cloud_type)
        if transfer_type:
            clauses.append("item.transfer_type = ?")
            params.append(transfer_type)
        if provider:
            clauses.append(
                """EXISTS (SELECT 1 FROM resource_origin origin
                           WHERE origin.resource_id = item.id
                             AND origin.provider = ?)"""
            )
            params.append(provider)
        if access_code in {"configured", "missing"}:
            exists = """EXISTS (SELECT 1 FROM resource_origin origin
                                WHERE origin.resource_id = item.id
                                  AND origin.access_code IS NOT NULL
                                  AND origin.access_code <> '')"""
            clauses.append(exists if access_code == "configured" else f"NOT {exists}")
        if source_state == "active":
            clauses.append(
                """EXISTS (SELECT 1 FROM resource_origin origin
                           WHERE origin.resource_id = item.id AND origin.enabled = 1
                             AND (origin.stale_at IS NULL OR origin.stale_at > ?))"""
            )
            params.append(now)
        elif source_state == "disabled":
            clauses.append(
                """EXISTS (SELECT 1 FROM resource_origin origin
                           WHERE origin.resource_id = item.id AND origin.enabled = 0)"""
            )
        elif source_state == "stale":
            clauses.append(
                """EXISTS (SELECT 1 FROM resource_origin origin
                           WHERE origin.resource_id = item.id
                             AND origin.stale_at IS NOT NULL
                             AND origin.stale_at <= ?)"""
            )
            params.append(now)
        term = (query or "").strip()
        if term:
            if "://" in term or "115." in term.lower():
                clauses.append("item.share_url LIKE ?")
                params.append(f"%{term}%")
            else:
                escaped = term.replace('"', '""')
                try:
                    # Probe FTS availability only. Never truncate its candidate set
                    # before the user's filters, ordering and pagination apply.
                    hit = self.conn.execute("SELECT resource_id FROM resource_search_fts WHERE resource_search_fts MATCH ? LIMIT 1",
                                      (f'"{escaped}"',)).fetchone()
                except sqlite3.OperationalError:
                    hit = None
                if hit is not None:
                    clauses.append("(item.id IN (SELECT resource_id FROM resource_search_fts WHERE resource_search_fts MATCH ?) OR item.share_url LIKE ?)")
                    params.extend((f'"{escaped}"', f"%{term}%"))
                else:
                    clauses.append("(item.normalized_title LIKE ? OR item.share_url LIKE ?)")
                    params.extend((f"%{normalize_title(term)}%", f"%{term}%"))
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        state_expression = """
            CASE WHEN item.transfer_type IN ('ed2k', 'magnet') THEN 'not_applicable'
              ELSE CASE
              WHEN item.permanent_state IS NOT NULL THEN 'permanent_invalid'
              WHEN item.suspected_state IS NOT NULL THEN 'suspected_invalid'
              WHEN COALESCE(origin_summary.active_count, 0) = 0
                THEN 'no_active_source'
              WHEN COALESCE(origin_summary.ok_count, 0) > 0 THEN 'ok'
              WHEN COALESCE(origin_summary.checked_count, 0) = 0 THEN 'unchecked'
              WHEN origin_summary.bad_count = origin_summary.checked_count THEN 'bad'
              WHEN COALESCE(origin_summary.locked_count, 0) > 0 THEN 'locked'
              WHEN COALESCE(origin_summary.uncertain_count, 0) > 0 THEN 'uncertain'
              ELSE 'unsupported'
            END END
        """
        cte = f"""
            WITH origin_summary AS (
              SELECT origin.resource_id,
                     SUM(CASE WHEN origin.enabled = 1
                               AND (origin.stale_at IS NULL OR origin.stale_at > ?)
                              THEN 1 ELSE 0 END) AS active_count,
                     SUM(CASE WHEN origin.enabled = 1
                               AND (origin.stale_at IS NULL OR origin.stale_at > ?)
                               AND (health.expires_at IS NULL OR health.expires_at > ?)
                               AND health.state IS NOT NULL
                              THEN 1 ELSE 0 END) AS checked_count,
                     SUM(CASE WHEN origin.enabled = 1
                               AND (origin.stale_at IS NULL OR origin.stale_at > ?)
                               AND (health.expires_at IS NULL OR health.expires_at > ?)
                               AND health.state = 'ok' THEN 1 ELSE 0 END) AS ok_count,
                     SUM(CASE WHEN origin.enabled = 1
                               AND (origin.stale_at IS NULL OR origin.stale_at > ?)
                               AND (health.expires_at IS NULL OR health.expires_at > ?)
                               AND health.state = 'bad' THEN 1 ELSE 0 END) AS bad_count,
                     SUM(CASE WHEN origin.enabled = 1
                               AND (origin.stale_at IS NULL OR origin.stale_at > ?)
                               AND (health.expires_at IS NULL OR health.expires_at > ?)
                               AND health.state = 'locked' THEN 1 ELSE 0 END) AS locked_count,
                     SUM(CASE WHEN origin.enabled = 1
                               AND (origin.stale_at IS NULL OR origin.stale_at > ?)
                               AND (health.expires_at IS NULL OR health.expires_at > ?)
                               AND health.state = 'uncertain' THEN 1 ELSE 0 END)
                       AS uncertain_count,
                     MAX(NULLIF(origin.published_at, '')) AS latest_published_at
                FROM resource_origin origin
                LEFT JOIN resource_link_health health
                  ON health.url_hash = origin.health_url_hash
               GROUP BY origin.resource_id
            ),
            base AS (
              SELECT item.*, {state_expression} AS computed_link_state,
                     COALESCE(origin_summary.latest_published_at, item.first_seen_at)
                       AS latest_published_at
                FROM resource_item item
                LEFT JOIN origin_summary
                  ON origin_summary.resource_id = item.id
                {where}
            )
        """
        cte_params: List[Any] = [now] * 11 + params
        outer_clauses: List[str] = []
        outer_params: List[Any] = []
        if link_state:
            outer_clauses.append("computed_link_state = ?")
            outer_params.append(link_state)
        cursor_value, cursor_id = self._decode_keyset_cursor(cursor, sort)
        if cursor_value is not None and cursor_id:
            field = {
                "first_seen": "first_seen_at",
                "title": "normalized_title",
                "last_seen": "last_seen_at",
                "latest_published": "latest_published_at",
            }[sort]
            operator = ">" if sort == "title" else "<"
            outer_clauses.append(f"({field} {operator} ? OR ({field} = ? AND id > ?))")
            outer_params.extend((cursor_value, cursor_value, cursor_id))
        outer_where = " WHERE " + " AND ".join(outer_clauses) if outer_clauses else ""
        order_by = {
            "first_seen": "first_seen_at DESC, id",
            "title": "normalized_title, id",
            "last_seen": "last_seen_at DESC, id",
            "latest_published": "latest_published_at DESC, id",
        }.get(sort, "last_seen_at DESC, id")
        bounded_limit = max(1, min(int(limit), 100))
        rows = self.conn.execute(
            f"""{cte} SELECT * FROM base{outer_where}
                 ORDER BY {order_by} LIMIT ?""",
            (*cte_params, *outer_params, bounded_limit + 1),
        ).fetchall()
        has_more = len(rows) > bounded_limit
        rows = rows[:bounded_limit]
        grouped_origins = self._origin_rows_for([row["id"] for row in rows])
        items = [
            self._resource_public(dict(row), origin_rows=grouped_origins.get(row["id"], []))
            for row in rows
        ]
        profiles = self._display_profiles([dict(row) for row in rows], grouped_origins)
        for item in items:
            item.update(profiles.get(item["id"], {}))
        count_where = " WHERE computed_link_state = ?" if link_state else ""
        count_params = (*cte_params, *((link_state,) if link_state else ()))
        total = int(
            self.conn.execute(
                f"{cte} SELECT COUNT(*) AS n FROM base{count_where}",
                count_params,
            ).fetchone()["n"]
        )
        next_cursor = None
        if has_more and rows:
            field = {
                "first_seen": "first_seen_at",
                "title": "normalized_title",
                "last_seen": "last_seen_at",
                "latest_published": "latest_published_at",
            }[sort]
            next_cursor = self._encode_keyset_cursor(sort, rows[-1][field], rows[-1]["id"])
        providers = {
            row["provider"]: int(row["n"])
            for row in self.conn.execute(
                """SELECT provider, COUNT(DISTINCT resource_id) AS n
                   FROM resource_origin GROUP BY provider"""
            ).fetchall()
        }
        return {
            "items": items,
            "total": total,
            "nextCursor": next_cursor,
            "facets": {"providers": providers},
        }

    def resource_detail(self, resource_id: str) -> Dict[str, Any]:
        row = self.conn.execute(
            "SELECT * FROM resource_item WHERE id = ?", (resource_id,)
        ).fetchone()
        if not row:
            raise KeyError(resource_id)
        grouped_origins = self._origin_rows_for([resource_id])
        item = self._resource_public(
            dict(row),
            include_origins=True,
            origin_rows=grouped_origins.get(resource_id, []),
        )
        item.update(self._display_profiles([dict(row)], grouped_origins).get(resource_id, {}))
        origin_coverage = self._origin_coverage_groups(
            [origin["id"] for origin in item.get("origins", [])]
        )
        for origin in item.get("origins", []):
            origin["coverageGroups"] = origin_coverage.get(origin["id"], [])
            origin["coverageLabel"] = _coverage_label(origin["coverageGroups"])
        events = self.conn.execute(
            """SELECT event.id, event.origin_id, event.job_id, event.kind,
                      event.result_code, event.previous_state, event.new_state,
                      event.detail, event.created_at, origin.access_code
               FROM resource_validation_event event
               LEFT JOIN resource_origin origin ON origin.id = event.origin_id
               WHERE event.resource_id = ?
               ORDER BY event.created_at DESC LIMIT 100""",
            (resource_id,),
        ).fetchall()
        item["validationEvents"] = [
            {
                "id": event["id"],
                "originId": event["origin_id"],
                "jobId": f"job:{event['job_id']}" if event["job_id"] else None,
                "kind": event["kind"],
                "resultCode": event["result_code"],
                "previousState": event["previous_state"],
                "newState": event["new_state"],
                "detail": redact_sensitive(event["detail"] or ""),
                "accessCode": str(event["access_code"] or "") or None,
                "shareUrl": (
                    canonical_share_url(
                        str(item.get("shareURL") or ""),
                        str(event["access_code"] or ""),
                    )
                    if event["origin_id"]
                    else None
                ),
                "createdAt": event["created_at"],
            }
            for event in events
        ]
        item["mediaBindings"] = self.media_bindings(resource_id)
        item["classificationEvents"] = [
            {
                "id": row["id"],
                "bindingId": row["binding_id"],
                "kind": row["kind"],
                "detail": redact_sensitive(row["detail"] or ""),
                "createdAt": row["created_at"],
            }
            for row in self.conn.execute(
                """SELECT id, binding_id, kind, detail, created_at
                   FROM resource_classification_event WHERE resource_id = ?
                   ORDER BY created_at DESC LIMIT 100""",
                (resource_id,),
            ).fetchall()
        ]
        return item

    def media_bindings(self, resource_id: str) -> List[Dict[str, Any]]:
        rows = self.conn.execute(
            """SELECT binding.*, media.tmdb_id, media.media_kind, media.title,
                       media.original_title, media.release_date, media.first_air_date,
                       media.poster_path
                FROM resource_media_binding binding
                JOIN catalog_media media ON media.id = binding.media_id
                WHERE binding.resource_id = ?
                ORDER BY CASE binding.match_state WHEN 'confirmed' THEN 0 ELSE 1 END,
                         binding.confidence DESC, binding.updated_at DESC""",
            (resource_id,),
        ).fetchall()
        result = []
        for raw in rows:
            binding = dict(raw)
            media = {
                "id": binding["media_id"],
                "tmdb_id": binding["tmdb_id"],
                "media_kind": binding["media_kind"],
                "title": binding["title"],
                "original_title": binding.get("original_title"),
                "release_date": binding.get("release_date"),
                "first_air_date": binding.get("first_air_date"),
                "poster_path": binding.get("poster_path"),
            }
            result.append(
                {
                    **self.dependencies._binding_public(binding),
                    "media": self.dependencies._media_public(media),
                }
            )
        return result

    def media_options(self, query: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
        clauses = []
        params: List[Any] = []
        if (query or "").strip():
            normalized = normalize_title(query or "")
            clauses.append("(normalized_title LIKE ? OR title LIKE ? OR original_title LIKE ?)")
            params.extend((f"%{normalized}%", f"%{query}%", f"%{query}%"))
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        params.append(max(1, min(int(limit), 200)))
        rows = self.conn.execute(
            f"""SELECT * FROM catalog_media{where}
               ORDER BY updated_at DESC, title COLLATE NOCASE ASC LIMIT ?""",
            params,
        ).fetchall()
        return [self.dependencies._media_public(dict(row)) for row in rows]

    @staticmethod
    def _encode_keyset_cursor(sort: str, value: Any, resource_id: str) -> str:
        return (
            base64.urlsafe_b64encode(
                json.dumps(
                    {"sort": sort, "value": value, "id": resource_id},
                    separators=(",", ":"),
                ).encode("utf-8")
            )
            .decode("ascii")
            .rstrip("=")
        )

    @staticmethod
    def _decode_keyset_cursor(
        cursor: Optional[str], sort: str
    ) -> Tuple[Optional[Any], Optional[str]]:
        if not cursor:
            return None, None
        try:
            padding = "=" * (-len(cursor) % 4)
            payload = json.loads(base64.urlsafe_b64decode(cursor + padding).decode("utf-8"))
            if payload.get("sort") != sort:
                return None, None
            value = payload.get("value")
            resource_id = payload.get("id")
            if value is None or not resource_id:
                return None, None
            return value, str(resource_id)
        except (ValueError, TypeError, json.JSONDecodeError):
            return None, None

    def _resource_public(
        self,
        item: Dict[str, Any],
        *,
        include_origins: bool = False,
        origin_rows: Optional[Sequence[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        rows = origin_rows
        if rows is None:
            rows = self.conn.execute(
                """SELECT origin.*, health.state AS link_state,
                      health.summary AS link_summary,
                      health.checked_at AS link_checked_at,
                      health.expires_at AS link_expires_at,
                      health.cache_hit AS link_cache_hit,
                      (SELECT COUNT(*) FROM telegram_resource_occurrence occurrence
                       WHERE occurrence.origin_id = origin.id AND occurrence.deleted = 0)
                      AS telegram_message_count
               FROM resource_origin origin
               LEFT JOIN resource_link_health health
                 ON health.url_hash = origin.health_url_hash
               WHERE origin.resource_id = ?
               ORDER BY origin.enabled DESC, origin.trust_score DESC,
                        origin.last_seen_at DESC""",
                (item["id"],),
            ).fetchall()
        now = utcnow()
        item_transfer_type = item.get("transfer_type") or transfer_type_for_url(
            item.get("share_url") or ""
        )
        item_link_applicable = item_transfer_type == "share"
        origins = []
        for raw in rows:
            origin = dict(raw)
            origin_transfer_type = origin.get("transfer_type") or item_transfer_type
            origin_link_applicable = origin_transfer_type == "share"
            current = health_is_current(origin.get("link_expires_at"), now)
            stale = bool(origin.get("stale_at") and origin["stale_at"] <= iso(now))
            origins.append(
                {
                    "id": origin["id"],
                    "provider": origin["provider"],
                    "sourceName": origin.get("source_name") or origin["provider"],
                    "sourceURL": origin.get("source_url"),
                    "title": origin["title"],
                    "workTitle": origin.get("work_title"),
                    "publishedAt": origin.get("published_at"),
                    "trustScore": int(origin.get("trust_score") or 0),
                    "enabled": bool(origin.get("enabled")),
                    "stale": stale,
                    "staleAt": origin.get("stale_at"),
                    "firstSeenAt": origin.get("first_seen_at"),
                    "lastSeenAt": origin.get("last_seen_at"),
                    "failureCode": origin.get("failure_code"),
                    "failureDetail": redact_sensitive(origin.get("failure_detail") or ""),
                    "accessCode": str(origin.get("access_code") or "") or None
                    if origin_link_applicable
                    else None,
                    "accessCodeConfigured": bool(origin.get("access_code"))
                    if origin_link_applicable
                    else False,
                    "accessCodeState": origin.get("access_code_state")
                    or ("configured" if origin.get("access_code") else "missing"),
                    "accessCodeReviewRequired": origin_link_applicable
                    and origin.get("access_code_state") in {"needs_review", "source_unavailable"},
                    "transferType": origin_transfer_type,
                    "transferLabel": transfer_label(origin_transfer_type),
                    "transferUrl": (
                        canonical_share_url(
                            str(item.get("share_url") or ""), str(origin.get("access_code") or "")
                        )
                        if origin_link_applicable
                        else str(item.get("share_url") or "")
                    ),
                    "shareURL": (
                        canonical_share_url(
                            str(item.get("share_url") or ""), str(origin.get("access_code") or "")
                        )
                        if origin_link_applicable
                        else str(item.get("share_url") or "")
                    ),
                    "linkCheckApplicable": origin_link_applicable,
                    "linkState": (origin.get("link_state") if current else None)
                    if origin_link_applicable
                    else "not_applicable",
                    "linkSummary": (
                        redact_sensitive(origin.get("link_summary") or "") if current else None
                    ),
                    "linkCheckedAt": origin.get("link_checked_at"),
                    "linkExpiresAt": origin.get("link_expires_at"),
                    "linkCacheHit": bool(origin.get("link_cache_hit")),
                    "structuredKind": origin.get("structured_kind"),
                    "structuredTitle": origin.get("structured_title"),
                    "structuredYear": origin.get("structured_year"),
                    "structuredSeason": origin.get("structured_season"),
                    "coverageKind": origin.get("coverage_kind"),
                    "structureConfidence": int(origin.get("structure_confidence") or 0),
                    "messageCount": int(origin.get("telegram_message_count") or 0),
                }
            )
        active = [origin for origin in origins if origin["enabled"] and not origin["stale"]]
        active_states = [origin["linkState"] for origin in active if origin["linkState"]]
        published_values = [
            str(origin["publishedAt"]) for origin in origins if origin.get("publishedAt")
        ]
        latest_published_at = (
            item.get("latest_published_at")
            or (max(published_values) if published_values else None)
            or item.get("first_seen_at")
        )
        link_state = resource_link_state(
            item_transfer_type, permanent=bool(item.get("permanent_state")),
            suspected=bool(item.get("suspected_state")), active_count=len(active), active_states=active_states,
        )
        checked = [origin for origin in origins if origin.get("linkCheckedAt")]
        latest = max(checked, key=lambda origin: origin["linkCheckedAt"]) if checked else None
        primary_origin = next(
            (origin for origin in active if origin.get("accessCode")),
            next((origin for origin in origins if origin.get("accessCode")), None),
        )
        result = {
            "id": item["id"],
            "title": item["title"],
            "workTitle": item.get("work_title"),
            "shareURL": item["share_url"],
            "shareURLWithAccess": (
                primary_origin["shareURL"] if primary_origin else item["share_url"]
            ),
            "accessCode": primary_origin.get("accessCode")
            if primary_origin and item_link_applicable
            else None,
            "cloudType": item["cloud_type"],
            "transferType": item_transfer_type,
            "transferLabel": transfer_label(item_transfer_type),
            "transferUrl": (
                primary_origin["shareURL"]
                if primary_origin and item_link_applicable
                else item["share_url"]
            ),
            "linkState": link_state,
            "linkCheckApplicable": item_link_applicable,
            "linkSummary": latest.get("linkSummary") if latest else None,
            "linkCheckedAt": latest.get("linkCheckedAt") if latest else None,
            "linkExpiresAt": latest.get("linkExpiresAt") if latest else None,
            "linkCacheHit": latest.get("linkCacheHit") if latest else False,
            "sourceCount": len(origins),
            "activeSourceCount": len(active),
            "providers": list(dict.fromkeys(origin["provider"] for origin in origins)),
            "accessCodeConfigured": item_link_applicable
            and any(origin["accessCodeConfigured"] for origin in origins),
            "accessCodeState": next(
                (
                    origin.get("accessCodeState")
                    for origin in origins
                    if origin.get("accessCodeState") in {"needs_review", "source_unavailable"}
                ),
                "configured"
                if any(origin["accessCodeConfigured"] for origin in origins)
                else "missing",
            )
            if item_link_applicable
            else "missing",
            "accessCodeReviewRequired": item_link_applicable
            and any(origin.get("accessCodeReviewRequired") for origin in origins),
            "structuredKind": item.get("structured_kind"),
            "structuredTitle": item.get("structured_title"),
            "structuredYear": item.get("structured_year"),
            "structuredSeason": item.get("structured_season"),
            "structuredEpisodeCount": int(item.get("structured_episode_count") or 0),
            "classificationState": item.get("classification_state") or "unresolved",
            "permanentState": item.get("permanent_state"),
            "permanentReason": redact_sensitive(item.get("permanent_reason") or ""),
            "permanentVerifiedAt": item.get("permanent_verified_at"),
            "permanentSource": item.get("permanent_source"),
            "suspectedState": item.get("suspected_state"),
            "suspectedReason": redact_sensitive(item.get("suspected_reason") or ""),
            "suspectedAt": item.get("suspected_at"),
            "lastRecheckAt": item.get("last_recheck_at"),
            "lastRecheckResult": item.get("last_recheck_result"),
            "firstSeenAt": item["first_seen_at"],
            "lastSeenAt": item["last_seen_at"],
            "latestPublishedAt": latest_published_at,
            "canCheck": bool(active) and item_link_applicable,
            "canRecheckPermanent": bool(
                item.get("permanent_state") and active and item_link_applicable
            ),
        }
        if include_origins:
            result["origins"] = origins
        return result

    def _origin_rows_for(self, resource_ids: Sequence[str]) -> Dict[str, List[Dict[str, Any]]]:
        ids = list(dict.fromkeys(resource_ids))
        if not ids:
            return {}
        marks = ",".join("?" for _ in ids)
        rows = self.conn.execute(
            f"""SELECT origin.*, health.state AS link_state,
                       health.summary AS link_summary,
                       health.checked_at AS link_checked_at,
                       health.expires_at AS link_expires_at,
                       health.cache_hit AS link_cache_hit,
                       (SELECT COUNT(*) FROM telegram_resource_occurrence occurrence
                        WHERE occurrence.origin_id = origin.id AND occurrence.deleted = 0)
                       AS telegram_message_count
                FROM resource_origin origin
                LEFT JOIN resource_link_health health
                  ON health.url_hash = origin.health_url_hash
                WHERE origin.resource_id IN ({marks})
                ORDER BY origin.resource_id, origin.enabled DESC,
                         origin.trust_score DESC, origin.last_seen_at DESC""",
            ids,
        ).fetchall()
        grouped: Dict[str, List[Dict[str, Any]]] = {}
        for row in rows:
            grouped.setdefault(row["resource_id"], []).append(dict(row))
        return grouped

    def _origin_coverage_groups(self, origin_ids: Sequence[str]) -> Dict[str, List[Dict[str, Any]]]:
        ids = list(dict.fromkeys(str(value) for value in origin_ids if value))
        if not ids:
            return {}
        marks = ",".join("?" for _ in ids)
        rows = self.conn.execute(
            f"""SELECT origin_id, season, episode, coverage_kind
                  FROM resource_origin_coverage
                 WHERE origin_id IN ({marks})
                 ORDER BY origin_id, season, episode""",
            ids,
        ).fetchall()
        raw: Dict[str, Dict[int, Dict[str, Any]]] = {}
        for row in rows:
            origin = raw.setdefault(str(row["origin_id"]), {})
            group = origin.setdefault(
                int(row["season"]),
                {
                    "season": int(row["season"]),
                    "episodes": [],
                    "coverageKind": str(row["coverage_kind"]),
                },
            )
            if int(row["episode"] or 0) > 0:
                group["episodes"].append(int(row["episode"]))
        return {origin_id: list(seasons.values()) for origin_id, seasons in raw.items()}

    def display_profiles_for(self, resource_ids: Sequence[str]) -> Dict[str, Dict[str, Any]]:
        """Normalized names for resources referenced from outside the catalog.

        Candidates carry a resource_id but no name of their own, so without
        this they can only show the raw provider caption.
        """
        ids = [str(value) for value in dict.fromkeys(resource_ids) if value]
        if not ids:
            return {}
        marks = ",".join("?" for _ in ids)
        rows = self.conn.execute(
            f"SELECT * FROM resource_item WHERE id IN ({marks})", ids
        ).fetchall()
        if not rows:
            return {}
        grouped_origins = self._origin_rows_for([row["id"] for row in rows])
        return self._display_profiles([dict(row) for row in rows], grouped_origins)

    def _display_profiles(
        self,
        item_rows: Sequence[Dict[str, Any]],
        origins_by_resource: Dict[str, List[Dict[str, Any]]],
    ) -> Dict[str, Dict[str, Any]]:
        resource_ids = [str(item["id"]) for item in item_rows]
        if not resource_ids:
            return {}
        marks = ",".join("?" for _ in resource_ids)
        binding_rows = self.conn.execute(
            f"""SELECT binding.resource_id, binding.id AS binding_id,
                       binding.match_state, binding.confidence,
                       media.media_kind, media.title, media.release_date,
                       media.first_air_date, coverage.season, coverage.episode,
                       coverage.coverage_kind
                  FROM resource_media_binding binding
                  JOIN catalog_media media ON media.id = binding.media_id
                  LEFT JOIN resource_episode_coverage coverage
                    ON coverage.binding_id = binding.id
                 WHERE binding.resource_id IN ({marks})
                   AND binding.match_state IN ('confirmed', 'auto')
                 ORDER BY binding.resource_id,
                          CASE binding.match_state WHEN 'confirmed' THEN 0 ELSE 1 END,
                          binding.confidence DESC, coverage.season, coverage.episode""",
            resource_ids,
        ).fetchall()
        bindings: Dict[str, Dict[str, Any]] = {}
        binding_seasons: Dict[str, Dict[int, Dict[str, Any]]] = {}
        for row in binding_rows:
            resource_id = str(row["resource_id"])
            selected = bindings.get(resource_id)
            if selected and selected["bindingId"] != row["binding_id"]:
                continue
            if not selected:
                selected = {
                    "bindingId": row["binding_id"],
                    "title": row["title"],
                    "kind": row["media_kind"],
                    "year": self._date_year(row["release_date"] or row["first_air_date"]),
                }
                bindings[resource_id] = selected
            if row["season"] is None or int(row["season"] or 0) <= 0:
                continue
            seasons = binding_seasons.setdefault(resource_id, {})
            group = seasons.setdefault(
                int(row["season"]),
                {
                    "season": int(row["season"]),
                    "episodes": [],
                    "coverageKind": row["coverage_kind"] or "episode",
                },
            )
            if int(row["episode"] or 0) > 0:
                group["episodes"].append(int(row["episode"]))

        all_origin_ids = [
            str(origin["id"]) for origins in origins_by_resource.values() for origin in origins
        ]
        origin_coverage = self._origin_coverage_groups(all_origin_ids)
        result: Dict[str, Dict[str, Any]] = {}
        for item in item_rows:
            resource_id = str(item["id"])
            binding = bindings.get(resource_id)
            origins = origins_by_resource.get(resource_id, [])
            preferred_origin = origins[0] if origins else None
            if binding:
                title = str(binding["title"] or item.get("structured_title") or item["title"])
                year = binding.get("year") or item.get("structured_year")
                kind = binding.get("kind") or item.get("structured_kind")
                groups = list(binding_seasons.get(resource_id, {}).values())
            else:
                title = str(
                    item.get("structured_title")
                    or (preferred_origin or {}).get("structured_title")
                    or item["title"]
                )
                year = item.get("structured_year") or (
                    (preferred_origin or {}).get("structured_year")
                )
                kind = item.get("structured_kind") or (
                    (preferred_origin or {}).get("structured_kind")
                )
                groups = origin_coverage.get(str((preferred_origin or {}).get("id") or ""), [])
            full_label = _coverage_label(groups)
            visible_groups = groups[:2]
            compact_label = _coverage_label(visible_groups)
            if len(groups) > 2:
                compact_label = f"{compact_label} +{len(groups) - 2} 季"
            result[resource_id] = {
                "displayTitle": _display_name(title, year, ""),
                "displayName": _display_name(title, year, full_label),
                "compactDisplayName": _display_name(title, year, compact_label),
                "coverageLabel": full_label,
                "coverageGroups": groups,
                "structuredKind": kind,
                "structuredYear": int(year) if year else None,
            }
        return result

    @staticmethod
    def _date_year(value: Optional[str]) -> Optional[int]:
        text = str(value or "")
        if len(text) >= 4 and text[:4].isdigit():
            return int(text[:4])
        return None
