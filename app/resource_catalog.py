import base64
import hashlib
import json
import logging
import re
import sqlite3
import uuid
from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from app.domain import (
    CandidateMatcher,
    CandidateQuality,
    canonical_share_url,
    has_auto_exclusion,
    normalize_share_url,
    normalize_title,
    observed_coverage,
    observed_coverage_json,
    origin_works,
    origin_works_json,
    parse_download_link_structure,
    parse_resource_structure,
    preferred_share_url,
    resource_access_code,
    resource_share_hash,
    resource_url_hash,
    resource_url_with_access,
    transfer_label,
    transfer_type_for_url,
)
from app.services.season_alias import SeasonAliasStore, SiblingStore, translate_groups
from app.pipeline_store import iso, utcnow
from app.security import redact_sensitive

try:
    from opencc import OpenCC
except ImportError:  # pragma: no cover - compatibility fallback is intentional.
    OpenCC = None


logger = logging.getLogger("resource_catalog")

# A share leaves the candidate pool for good only on an explicit verdict.
# `share_unavailable_confirmed` is the one two sources agreed on: 115 refused
# it and PanSou independently reported the link dead.
PERMANENT_SHARE_CODES = frozenset(
    {"share_expired", "share_cancelled", "share_unavailable_confirmed"}
)


EVIDENCE_LABEL_PREFIX_RE = re.compile(r"^\s*(?:名称|資源名稱|资源名称)\s*[:：]\s*")
EVIDENCE_LABEL_LIMIT = 48


def evidence_label(title: Optional[str]) -> str:
    """季号对照的证据卡上给人看的那一行。

    ``resource_origin.title`` 存的是整条 TG 原文——往下翻是简介、几家网盘的
    分享链接和提取码。证据要写进 ``season_alias.evidence_json`` 再渲染到订阅
    详情页，把原文照搬过去等于给分享码开了第二个落点。这里只留第一行、砍掉
    链接起点之后的一切，够认出是哪份资源就行。
    """

    first_line = str(title or "").splitlines()[0] if title else ""
    first_line = EVIDENCE_LABEL_PREFIX_RE.sub("", first_line)
    for marker in ("http://", "https://", "magnet:", "ed2k:"):
        index = first_line.lower().find(marker)
        if index >= 0:
            first_line = first_line[:index]
    first_line = first_line.strip()
    if len(first_line) > EVIDENCE_LABEL_LIMIT:
        first_line = first_line[:EVIDENCE_LABEL_LIMIT].rstrip() + "…"
    return first_line


def _query_hash(query: str, media_kind: str, season: int) -> str:
    payload = f"{normalize_title(query)}|{media_kind}|{int(season or 0)}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _source_key(*values: Any) -> str:
    payload = "\x1f".join(str(value or "") for value in values)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _episode_parts(episodes: Sequence[int]) -> List[str]:
    values = sorted({int(value) for value in episodes if int(value) > 0})
    if not values:
        return []
    parts: List[str] = []
    start = previous = values[0]
    for value in values[1:]:
        if value == previous + 1:
            previous = value
            continue
        parts.append(
            f"E{start:02d}-E{previous:02d}" if start != previous else f"E{start:02d}"
        )
        start = previous = value
    parts.append(
        f"E{start:02d}-E{previous:02d}" if start != previous else f"E{start:02d}"
    )
    return parts


def _coverage_label(groups: Sequence[Dict[str, Any]]) -> str:
    ordered = sorted(groups, key=lambda item: int(item.get("season") or 0))
    if not ordered:
        return ""
    seasons = [int(item.get("season") or 0) for item in ordered]
    if (
        len(ordered) > 1
        and seasons == list(range(seasons[0], seasons[-1] + 1))
        and all(
            item.get("coverageKind") == "season_pack" and not item.get("episodes")
            for item in ordered
        )
    ):
        return f"S{seasons[0]:02d}-S{seasons[-1]:02d} 全集"
    labels: List[str] = []
    for group in ordered:
        season = int(group.get("season") or 0)
        episodes = _episode_parts(group.get("episodes") or [])
        if episodes:
            labels.append(f"S{season:02d}{'、'.join(episodes)}")
        elif group.get("coverageKind") == "season_pack":
            labels.append(f"S{season:02d} 全集")
        else:
            labels.append(f"S{season:02d}")
    return "、".join(labels)


def _display_name(title: str, year: Optional[int], coverage_label: str) -> str:
    base = (title or "").strip() or "未识别资源"
    if year:
        base = f"{base}（{int(year)}）"
    return f"{base}· {coverage_label}" if coverage_label else base


class ResourceCatalog:
    """Persistent, provider-neutral catalog used by pipeline task searches."""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self._s2t = OpenCC("s2t") if OpenCC else None
        self._t2s = OpenCC("t2s") if OpenCC else None

    def _title_forms(self, value: str) -> List[str]:
        forms = [normalize_title(value)]
        if self._s2t and self._t2s:
            forms.extend(
                [normalize_title(self._s2t.convert(value)), normalize_title(self._t2s.convert(value))]
            )
        return list(dict.fromkeys(item for item in forms if item))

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
        access_code = (
            str(access_code or "").strip()
            or resource_access_code(share_url)
            or None
        )
        transfer_type = transfer_type if transfer_type in {"share", "ed2k", "magnet"} else transfer_type_for_url(share_url)
        if transfer_type != "share":
            access_code = None
        caption = " ".join(value for value in (title, work_title) if value)
        # An offline-download link delivers exactly the one file it names; it
        # must not inherit the surrounding caption's season-wide span.
        structure = (
            parse_resource_structure(caption) if transfer_type == "share"
            else parse_download_link_structure(caption, share_url)
        )
        share_hash = resource_share_hash(share_url)
        row = self.conn.execute(
            "SELECT id, share_url, transfer_type FROM resource_item WHERE share_hash = ?", (share_hash,)
        ).fetchone()
        resource_id = row["id"] if row else str(uuid.uuid4())
        origin_key = source_key or _source_key(
            provider, source_name, source_url, share_hash, title, published_at, access_code
        )
        with self.conn:
            if row:
                self.conn.execute(
                    """UPDATE resource_item SET last_seen_at = ?, updated_at = ?,
                       share_url = ?, transfer_type = ?,
                       title = CASE WHEN length(?) > length(title) THEN ? ELSE title END,
                       work_title = COALESCE(work_title, ?)
                       WHERE id = ?""",
                    (
                        now, now,
                        preferred_share_url(row["share_url"], share_url), transfer_type,
                        title, title, work_title, resource_id,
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
                        normalize_title(" ".join(
                            item for item in (current["title"], current["work_title"])
                            if item
                        )),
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
                        resource_id, share_hash, normalize_share_url(share_url), transfer_type, title, work_title,
                        normalize_title(" ".join(item for item in (title, work_title) if item)),
                        now, now, now,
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
            if (
                existing_origin is None
                and provider == "pansou"
                and (source_name or published_at)
            ):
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
                    season_guessed, classified_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                     failure_code=NULL, failure_detail=NULL""",
                (
                    origin_id, resource_id, provider, origin_key, source_name, source_url,
                    title, work_title, (access_code or "").strip() or None,
                    "configured" if (access_code or "").strip() else "missing", transfer_type, published_at,
                    max(0, min(int(trust_score), 100)),
                    json.dumps(metadata or {}, ensure_ascii=False),
                    now, now, iso(utcnow() + timedelta(days=90)) if provider == "pansou" else None,
                    resource_url_hash(
                        resource_url_with_access(
                            normalize_share_url(share_url),
                            (access_code or "").strip() or None,
                        )
                    ),
                    structure.kind, structure.title, structure.year,
                    structure.season, json.dumps(structure.episodes),
                    origin_works_json(structure),
                    structure.coverage_kind, structure.confidence,
                    int(structure.season_guessed), now,
                ),
            )
            self._replace_origin_coverage_locked(origin_id, structure)
            # 解析刚刚又跑了一遍。这份分享要是已经被转存回来的文件打过脸，观测
            # 结论必须重新压上去，否则同一个包每被 PanSou 发现一次就复活一次。
            self._apply_observed_coverage_locked(resource_id)
            self._refresh_structured_profile_locked(resource_id)
        return resource_id, origin_id

    def ingest_pansou(self, query_id: str, hits: Iterable[Any]) -> int:
        count = 0
        with self.conn:
            self.conn.execute("DELETE FROM resource_query_result WHERE query_id = ?", (query_id,))
        for rank, hit in enumerate(hits):
            resource_id, origin_id = self.ingest(
                "pansou", hit.title, hit.link,
                source_key=_source_key(
                    "pansou", str(hit.source or "").strip().casefold(),
                    resource_share_hash(hit.link), hit.published_at,
                ),
                source_name=hit.source or "PanSou",
                work_title=hit.work_title,
                access_code=hit.password,
                published_at=hit.published_at,
                metadata={"queryId": query_id},
            )
            with self.conn:
                self.conn.execute(
                    """INSERT OR REPLACE INTO resource_query_result
                       (query_id, resource_id, origin_id, rank) VALUES (?, ?, ?, ?)""",
                    (query_id, resource_id, origin_id, rank),
                )
            count += 1
        return count

    def update_origin_access_code(
        self, origin_id: str, access_code: str, share_url: Optional[str] = None,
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
                    resource_url_hash(resource_url_with_access(
                        normalize_share_url(candidate_url), code,
                    )),
                    iso(), origin_id,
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

    def ensure_media_for_subscription(self, subscription: Dict[str, Any]) -> Dict[str, Any]:
        """Register a canonical TMDB media record from an existing subscription.

        This does not make any external request.  The subscription was created
        from TMDB already, so it is the safest local source for a canonical
        identity that can be used to classify collected resources.
        """

        tmdb_id = int(subscription.get("tmdb_id") or subscription.get("tmdbId") or 0)
        media_kind = str(subscription.get("kind") or "tv")
        if not tmdb_id or media_kind not in {"movie", "tv"}:
            raise ValueError("订阅缺少可用的 TMDB 媒体身份")
        now = iso()
        existing = self.conn.execute(
            "SELECT id FROM catalog_media WHERE tmdb_id = ? AND media_kind = ?",
            (tmdb_id, media_kind),
        ).fetchone()
        media_id = existing["id"] if existing else str(uuid.uuid4())
        title = str(subscription.get("title") or "").strip()
        if not title:
            raise ValueError("订阅缺少媒体标题")
        with self.conn:
            self.conn.execute(
                """INSERT INTO catalog_media
                   (id, tmdb_id, media_kind, title, original_title,
                    normalized_title, release_date, first_air_date, poster_path,
                    source, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'subscription', ?, ?)
                   ON CONFLICT(tmdb_id, media_kind) DO UPDATE SET
                     title=excluded.title,
                     original_title=COALESCE(excluded.original_title, catalog_media.original_title),
                     normalized_title=excluded.normalized_title,
                     release_date=COALESCE(excluded.release_date, catalog_media.release_date),
                     first_air_date=COALESCE(excluded.first_air_date, catalog_media.first_air_date),
                     poster_path=COALESCE(excluded.poster_path, catalog_media.poster_path),
                     updated_at=excluded.updated_at""",
                (
                    media_id, tmdb_id, media_kind, title,
                    subscription.get("original_title") or subscription.get("originalTitle"),
                    normalize_title(title),
                    subscription.get("release_date") or subscription.get("releaseDate"),
                    subscription.get("first_air_date") or subscription.get("firstAirDate"),
                    subscription.get("poster_path") or subscription.get("posterPath"),
                    now, now,
                ),
            )
        return self.media_by_tmdb(tmdb_id, media_kind)

    def media_by_tmdb(self, tmdb_id: int, media_kind: str) -> Dict[str, Any]:
        row = self.conn.execute(
            "SELECT * FROM catalog_media WHERE tmdb_id = ? AND media_kind = ?",
            (int(tmdb_id), media_kind),
        ).fetchone()
        if not row:
            raise KeyError(f"tmdb:{tmdb_id}:{media_kind}")
        return dict(row)

    def declared_seasons(self, subscription: Dict[str, Any]) -> Dict[int, int]:
        """这部剧的资源都声称自己是第几季，各有几份。

        判两套编号并存的两个特征之一：TMDB 只有一季而资源写着 S02、S03。另一个
        看的是集号，在 ``declared_season_reach``。
        """

        counted: Dict[int, int] = {}
        for row in self._alias_sources(subscription):
            counted[row["season"]] = counted.get(row["season"], 0) + 1
        return counted

    def declared_season_reach(self, subscription: Dict[str, Any]) -> Dict[int, int]:
        """这部剧的资源在每个发布组季号下，集号最远排到了第几集。

        「资源写着 S01E107、而 TMDB 第 1 季只有 15 集」也是两套编号并存的特征：
        发布组把整部剧当第一季，集号一路连续排下去。这个数就是用来发现它的。
        """

        reach: Dict[int, int] = {}
        for row in self._alias_sources(subscription):
            season = int(row["season"])
            top = max(row["episodes"])
            if top > reach.get(season, 0):
                reach[season] = top
        return reach

    def tmdb_season_lengths(self, tmdb_id: int) -> Dict[int, int]:
        """TMDB 各季有多少集，从本地集表读——这里绝不能打 TMDB。"""

        rows = self.conn.execute(
            """SELECT season, MAX(episode) AS reach FROM tmdb_episode_cache
                WHERE tmdb_id = ? GROUP BY season""",
            (int(tmdb_id),),
        ).fetchall()
        return {int(row["season"]): int(row["reach"] or 0) for row in rows}

    def unmapped_publisher_seasons(self, subscription: Dict[str, Any]) -> List[int]:
        """看着像两套编号、而这部剧还没有任何对照记录的那些发布组季号。

        两个特征各管一种写法：**季号超出 TMDB 的季数**（发布组按篇章分季），
        **集号超出 TMDB 该季的长度**（发布组把整部剧当第一季连续排号）。

        只是一个本地信号：``classify_for_subscription`` 在分类循环里跑，一次要
        过几百条资源，绝不能在里面打 TMDB。真正的判定由 ``season_alias_probe``
        作业做，这里只负责说「有东西要查」。
        """

        reach = self.declared_season_reach(subscription)
        if not reach:
            return []
        tmdb_id = int(subscription.get("tmdb_id") or 0)
        known = {
            int(row["publisher_season"]) for row in self.conn.execute(
                "SELECT publisher_season FROM season_alias WHERE tmdb_id = ?",
                (tmdb_id,),
            ).fetchall()
        }
        lengths = self.tmdb_season_lengths(tmdb_id)
        targets = []
        for season, top in reach.items():
            if season in known:
                continue
            length = lengths.get(season)
            if season > 1 and length is None:
                targets.append(season)
            elif length and top > length:
                targets.append(season)
        return sorted(targets)

    def pending_publisher_seasons(self, subscription: Dict[str, Any]) -> List[int]:
        """资源声称、而本订阅**翻不动**的发布组季号。

        和 ``unmapped_publisher_seasons`` 只差一处，但差得要紧：那个看「这一季有
        没有 ``season_alias`` 行」，因为它的活是给探测作业排队——行一没就该被重新
        排上，口径不能动。这个看「翻不翻得动」，因为它的活是请人来点一下：翻译走
        的是 ``applied_map``，**算出来了没应用的对照一条都翻不动**。

        《沧元图》就卡在这两个口径的缝里：2 条对照算出来摆在那儿等人点，旧口径把
        它判成「已知，没问题」，而它第 2、3 季的资源一条都用不了。

        看着像两套编号的特征照抄旧的两个：**季号超出 TMDB 的季数**（发布组按篇章
        分季）、**集号超出 TMDB 该季的长度**（发布组把整部剧当第一季连续排号）。
        纯本地 SQL，绝不打 TMDB。
        """

        reach = self.declared_season_reach(subscription)
        if not reach:
            return []
        tmdb_id = int(subscription.get("tmdb_id") or 0)
        applied = set(SeasonAliasStore(self.conn).applied_map(tmdb_id, "tv"))
        lengths = self.tmdb_season_lengths(tmdb_id)
        targets = []
        for season, top in reach.items():
            if season in applied:
                continue
            length = lengths.get(season)
            if season > 1 and length is None:
                targets.append(season)
            elif length and top > length:
                targets.append(season)
        return sorted(targets)

    def pending_season_resource_count(
        self, subscription: Dict[str, Any], seasons: Sequence[int]
    ) -> int:
        """这几个还没对上的季号底下，一共压着多少条资源。

        口径必须和 ``pending_publisher_seasons`` 同源——两处都数 ``_alias_sources``
        认下的那些行，否则会出现「这里说有 10 条、那里说一条没有」。
        """

        wanted = {int(value) for value in seasons}
        if not wanted:
            return 0
        return len({
            row["origin_id"] for row in self._alias_sources(subscription)
            if int(row["season"]) in wanted
        })

    def alias_evidence(
        self, subscription: Dict[str, Any], publisher_season: int
    ) -> List[Dict[str, Any]]:
        """声称自己是发布组第 N 季、并且带着发布日期和集号的资源。

        日期对齐要的就是这几条：把最大的那个集号按候选偏移翻成 TMDB 集号，
        看播出日期和发布日期差几天。
        """

        return [
            row for row in self._alias_sources(subscription)
            if row["season"] == int(publisher_season) and row["published_at"]
        ]

    def _alias_sources(self, subscription: Dict[str, Any]) -> List[Dict[str, Any]]:
        """这部剧的资源各自声称的季集，口径与 ``classify_for_subscription`` 一致。

        混合包只取写着这部剧名字的那几段——整串的 ``structured_season`` 是首段
        那一份，拿它当证据就是拿别人的季号替这部剧作证。
        """

        titles = self._subscription_titles(subscription)
        patterns = [f"%{normalize_title(title)}%" for title in titles if normalize_title(title)]
        if not patterns:
            return []
        title_clause = " OR ".join("item.normalized_title LIKE ?" for _ in patterns)
        rows = self.conn.execute(
            f"""SELECT origin.id AS origin_id, origin.title, origin.work_title,
                       origin.structured_title, origin.structured_season,
                       origin.structured_episodes_json, origin.structured_works_json,
                       origin.published_at
                  FROM resource_item item
                  JOIN resource_origin origin ON origin.resource_id = item.id
                 WHERE item.permanent_state IS NULL AND origin.enabled = 1
                   AND origin.structured_kind = 'tv'
                   AND ({title_clause})
                 ORDER BY origin.published_at DESC LIMIT 500""",
            patterns,
        ).fetchall()
        # 同族条目的资源不能替订阅作证：《完美世界合集篇》是重剪版，它的发布
        # 日期和正片的播出日期差着十万八千里，混进来直接把日期评分带偏。
        blocking = SiblingStore(self.conn).blocking_titles(int(subscription["tmdb_id"]))
        kept = []
        for row in rows:
            source = dict(row)
            works = origin_works(source.get("structured_works_json"))
            if works:
                segments = [
                    work for work in works
                    if self._title_matches(work["title"], titles)
                    and not self._sibling_blocked(work["title"], titles, blocking)
                ]
                if not segments:
                    continue
                groups = [group for work in segments for group in work["coverage"]]
            else:
                # 只认解析出来的作品名。``origin.title`` 是整条 TG 原文，简介里
                # 随口一句「创造完美世界的宏伟愿景」就足以让《人生复本》替
                # 《完美世界》的季号作证——证据要喂给一条自动判定，宁可漏也
                # 不能错。
                searchable = " ".join(
                    value for value in (
                        source.get("structured_title"), source.get("work_title"),
                    ) if value
                )
                if not self._title_matches(searchable, titles):
                    continue
                if self._sibling_blocked(searchable, titles, blocking):
                    continue
                try:
                    legacy = [
                        int(value) for value in json.loads(
                            source.get("structured_episodes_json") or "[]"
                        ) if int(value) > 0
                    ]
                except (TypeError, ValueError, json.JSONDecodeError):
                    legacy = []
                groups = [{
                    "season": int(source.get("structured_season") or 0),
                    "episodes": legacy,
                }]
            for group in groups:
                season = int(group.get("season") or 0)
                episodes = sorted(
                    {int(value) for value in group.get("episodes") or [] if int(value) > 0}
                )
                if season <= 0 or not episodes:
                    continue
                kept.append({
                    "origin_id": source["origin_id"],
                    "title": evidence_label(source["title"]),
                    "published_at": source["published_at"],
                    "season": season,
                    "episodes": episodes,
                })
        return kept

    def classify_for_subscription(self, subscription: Dict[str, Any]) -> int:
        """Bind only locally collected, high-confidence resources to a subscription.

        The matcher is intentionally strict: title must match a subscription
        title/alias, TV resources must declare the selected season, and a
        resource without observable episode/season-pack coverage stays
        unresolved.  This is what prevents different shows from sharing a
        generic PanSou result.
        """

        media = self.ensure_media_for_subscription(subscription)
        media_kind = media["media_kind"]
        target_season = int(subscription.get("season") or 0)
        titles = self._subscription_titles(subscription)
        if not titles:
            return 0
        patterns = [f"%{normalize_title(title)}%" for title in titles if normalize_title(title)]
        if not patterns:
            return 0
        title_clause = " OR ".join("item.normalized_title LIKE ?" for _ in patterns)
        rows = self.conn.execute(
            f"""SELECT item.id AS resource_id, item.permanent_state,
                       origin.id AS origin_id, origin.title, origin.work_title,
                       origin.structured_kind, origin.structured_title,
                       origin.structured_year, origin.structured_season,
                       origin.structured_episodes_json, origin.structured_works_json,
                       origin.coverage_kind, origin.structure_confidence
                FROM resource_item item
                JOIN resource_origin origin ON origin.resource_id = item.id
                WHERE item.permanent_state IS NULL AND origin.enabled = 1
                  AND ({title_clause})
                ORDER BY origin.structure_confidence DESC, origin.trust_score DESC,
                         origin.last_seen_at DESC LIMIT 500""",
            patterns,
        ).fetchall()
        coverage_by_origin = self._origin_coverage_groups(
            [str(row["origin_id"]) for row in rows]
        )
        # 发布组的季号和 TMDB 的不是一套编号。已经被人应用过的对照在这里生效：
        # 资源写着 S03E01，翻成 TMDB 的 S01E107 再往下比，订阅要的那一集才找得到
        # 源。没有对照就原样放行——翻译不了就保持现状。
        aliases = SeasonAliasStore(self.conn).applied_map(
            int(media["tmdb_id"]), media_kind,
        ) if media_kind == "tv" else {}
        # 已知兄弟默认不绑。TMDB 把一部剧拆成好几条，而 ``_title_matches`` 是
        # 子串匹配——「完美世界合集篇」今天会被吸到《完美世界》名下，把重剪版
        # 的集号记成正片的。名单一次读出来，别在循环里查库。
        blocking = SiblingStore(self.conn).blocking_titles(int(media["tmdb_id"]))
        bound = 0
        for row in rows:
            source = dict(row)
            # 一个分享装两部剧时，标题里每一段各说各的作品和集号。整串一起比对
            # 就等于说「标题里提到了沧元图」——灵笼的第 9 集也因此算进了沧元图
            # 的覆盖。多作品资源改成逐段比，只认写着自己名字的那几段。
            works = origin_works(source.get("structured_works_json"))
            sibling: Optional[Dict[str, Any]] = None
            if works:
                segments: Optional[List[Dict[str, Any]]] = []
                for work in works:
                    if not self._title_matches(work["title"], titles):
                        continue
                    hit = self._sibling_blocked(work["title"], titles, blocking)
                    if hit:
                        sibling = sibling or hit
                        continue
                    assert segments is not None
                    segments.append(work)
            else:
                segments = None
            if segments is not None:
                if not segments:
                    self._note_sibling_skip(str(source["resource_id"]), sibling)
                    continue
            else:
                # 只认解析出来的作品名，口径和 ``_alias_sources`` 一致。
                # ``origin.title`` 是整条 TG 原文，最长 512 字，简介里随口一句
                # 「执着地追逐着创造完美世界的宏伟愿景」就足以让《人生复本》被
                # 绑到《完美世界》名下——生产库里真的绑上了。
                searchable = " ".join(
                    value for value in (
                        source.get("structured_title"), source.get("work_title"),
                    ) if value
                )
                if not self._title_matches(searchable, titles):
                    continue
                sibling = self._sibling_blocked(searchable, titles, blocking)
                if sibling:
                    self._note_sibling_skip(str(source["resource_id"]), sibling)
                    continue
            structured_kind = source.get("structured_kind")
            if media_kind == "movie":
                if structured_kind == "tv":
                    continue
                coverage = [(0, 0, "movie")]
            else:
                if segments is not None:
                    # 同一个作品名可能出现在不止一段里（``work_title`` 会被接在
                    # 标题后面一起解析），这几段的覆盖并起来才是这部作品在这个包
                    # 里拿到的集。覆盖表存的是整串合并后的那一份，不能读。
                    groups = [group for work in segments for group in work["coverage"]]
                else:
                    groups = coverage_by_origin.get(str(source["origin_id"]), [])
                    if not groups:
                        season = int(source.get("structured_season") or 0)
                        try:
                            legacy_episodes = [
                                int(value) for value in json.loads(
                                    source.get("structured_episodes_json") or "[]"
                                ) if int(value) > 0
                            ]
                        except (TypeError, ValueError, json.JSONDecodeError):
                            legacy_episodes = []
                        if season:
                            groups = [{
                                "season": season,
                                "episodes": legacy_episodes,
                                "coverageKind": source.get("coverage_kind") or "episode",
                            }]
                groups = translate_groups(groups, aliases)
                selected_groups = [
                    group for group in groups
                    if not target_season or int(group["season"]) == target_season
                ]
                if not selected_groups:
                    continue
                coverage = []
                for group in selected_groups:
                    season = int(group["season"])
                    episodes = [int(value) for value in group.get("episodes") or []]
                    kind = str(group.get("coverageKind") or "episode")
                    if episodes:
                        coverage.extend((season, episode, kind) for episode in episodes)
                    elif kind in {"season_pack", "season"}:
                        coverage.append((season, 0, kind))
                if not coverage:
                    continue
            confidence = min(100, max(90, int(source.get("structure_confidence") or 0)))
            self._upsert_binding(
                source["resource_id"], media["id"], "auto", confidence,
                "subscription_match",
                {
                    "originId": source["origin_id"],
                    "matchedTitles": titles,
                    "structuredTitle": source.get("structured_title"),
                    "structuredSeason": source.get("structured_season"),
                    **(
                        {"matchedWorks": [work["title"] for work in segments]}
                        if segments is not None else {}
                    ),
                    **(
                        {"aliasedSeasons": sorted({
                            int(group["aliasedFrom"]) for group in selected_groups
                            if group.get("aliasedFrom")
                        })}
                        if media_kind != "movie" and any(
                            group.get("aliasedFrom") for group in selected_groups
                        ) else {}
                    ),
                },
                coverage,
            )
            bound += 1
        return bound

    def bind_resource_to_media(
        self,
        resource_id: str,
        *,
        tmdb_id: int,
        media_kind: str,
        title: str,
        original_title: Optional[str] = None,
        release_date: Optional[str] = None,
        first_air_date: Optional[str] = None,
        season: Optional[int] = None,
        episodes: Optional[Sequence[int]] = None,
        coverage_kind: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Confirm a resource against a canonical media chosen by an admin."""

        if media_kind not in {"movie", "tv"}:
            raise ValueError("媒体类型仅支持 movie 或 tv")
        if not self.conn.execute("SELECT 1 FROM resource_item WHERE id = ?", (resource_id,)).fetchone():
            raise KeyError(resource_id)
        subscription = {
            "tmdb_id": int(tmdb_id), "kind": media_kind, "title": title,
            "original_title": original_title, "release_date": release_date,
            "first_air_date": first_air_date,
        }
        media = self.ensure_media_for_subscription(subscription)
        if media_kind == "movie":
            coverage = [(0, 0, "movie")]
        else:
            current = self.conn.execute(
                """SELECT structured_season, structured_episodes_json, coverage_kind
                   FROM resource_origin WHERE resource_id = ?
                   ORDER BY structure_confidence DESC, trust_score DESC LIMIT 1""",
                (resource_id,),
            ).fetchone()
            resolved_season = int(season or (current["structured_season"] if current else 0) or 0)
            if not resolved_season:
                raise ValueError("剧集资源必须指定季度")
            raw_episodes = list(episodes or [])
            if not raw_episodes and current:
                try:
                    raw_episodes = json.loads(current["structured_episodes_json"] or "[]")
                except (TypeError, ValueError, json.JSONDecodeError):
                    raw_episodes = []
            numeric = sorted({int(item) for item in raw_episodes if int(item) > 0})
            kind = coverage_kind or (
                current["coverage_kind"]
                if current and current["coverage_kind"] == "season_pack"
                else ("episode" if numeric else (current["coverage_kind"] if current else "season_pack"))
            )
            if kind == "episode" and not numeric:
                raise ValueError("逐集资源必须至少包含一集")
            if kind not in {"episode", "season_pack", "season"}:
                raise ValueError("不支持的覆盖范围")
            coverage = (
                [(resolved_season, episode, kind) for episode in numeric]
                if numeric else [(resolved_season, 0, kind)]
            )
        binding = self._upsert_binding(
            resource_id, media["id"], "confirmed", 100, "manual",
            {"manual": True}, coverage,
        )
        return {"binding": self._binding_public(binding), "media": self._media_public(media)}

    def record_observed_season(
        self,
        share_hash: str,
        observed: Dict[int, Sequence[int]],
        detail: str,
        *,
        source: str = "transfer_files",
    ) -> bool:
        """把「包里实际是第几季」写回资源库，覆盖从标题读来的那个季号。

        标题不写季号时解析会兜底记成第 1 季（``parse_resource_structure`` 的
        「更新至 N 集」分支），发布组按自己的编号切包时这个兜底就是错的：一份
        S03E01–E16 被记成 S01E01–E16，第 1 季的订阅照样选中它，转存 8.5 GB 回来
        一集也对不上，16 个任务一起 ``file_not_matched``。

        文件名是比标题硬得多的证据——那是包自己写的名字。所以这里以它为准，
        先存进 ``observed_coverage_json``，再由
        ``_apply_observed_coverage_locked`` 压到解析结果上。

        ``source`` 说的是这个名字什么时候读到的：``transfer_files`` 是转存完
        才看见，代价是一次白转存和一个没人认领的文件；``share_names`` 是转存
        **前**读分享根目录就看见了，一个字节都没花。同一条证据，早看见一步，
        省的就是那 8.5 GB。

        binding 本身不动。资源确实是这部剧，错的只是季号；把 binding 标成人工
        确认才是在谎报来源。
        """

        with self.conn:
            return self._record_observed_season_locked(
                share_hash, observed, detail, source=source,
            )

    def _record_observed_season_locked(
        self,
        share_hash: str,
        observed: Dict[int, Sequence[int]],
        detail: str,
        *,
        source: str = "transfer_files",
    ) -> bool:
        """``record_observed_season`` 的正文，自己不开事务。

        迁移的事务由 ``Database.run_migrations`` 持有（``apply()`` 里不能再写
        ``with conn``），存量更正要走的是这一个入口。
        """

        groups: Dict[int, Sequence[int]] = {
            int(season): sorted({int(value) for value in episodes if int(value) > 0})
            for season, episodes in observed.items()
            if int(season) > 0
        }
        if not groups:
            return False
        item = self.conn.execute(
            "SELECT id FROM resource_item WHERE share_hash = ?", (share_hash,)
        ).fetchone()
        if not item:
            return False
        resource_id = str(item["id"])
        now = iso()
        self.conn.execute(
            """UPDATE resource_origin
                  SET observed_coverage_json = ?, observed_at = ?, observed_source = ?
                WHERE resource_id = ?""",
            (observed_coverage_json(groups), now, source, resource_id),
        )
        if not self._apply_observed_coverage_locked(resource_id):
            return False
        # 同一份包每失败一条任务就报一次，16 条任务写 16 行一模一样的话，重来一轮
        # 再写 16 行。生产库里已经攒了 32 行同样的话。同一句记一次就够了。
        seen = self.conn.execute(
            """SELECT 1 FROM resource_classification_event
                WHERE resource_id = ? AND kind = 'auto' AND detail = ? LIMIT 1""",
            (resource_id, detail),
        ).fetchone()
        if not seen:
            binding = self.conn.execute(
                "SELECT id FROM resource_media_binding WHERE resource_id = ? LIMIT 1",
                (resource_id,),
            ).fetchone()
            self.conn.execute(
                """INSERT INTO resource_classification_event
                   (id, resource_id, binding_id, kind, detail, created_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    str(uuid.uuid4()), resource_id,
                    str(binding["id"]) if binding else None, "auto", detail, now,
                ),
            )
        self._refresh_structured_profile_locked(resource_id)
        return True

    def _apply_observed_coverage_locked(self, resource_id: str) -> bool:
        """把观测到的季集压回标题解析的结果上。

        解析每次重新入库都会重跑，观测一份分享只发生一次。原先两边共用
        ``structured_season`` 这一组列，于是 PanSou 再发现一次同一个分享，
        ``ingest`` 的 upsert 就把观测碾回标题里那个兜底的第 1 季——生产库里
        一念永恒的更正被碾掉两次，同一份 8.5 GB 转了三轮，第三轮才被 115 挡下。
        另一个频道转发同一个分享时更直接：新 origin 天生就带着错的季号。

        所以观测另存一列，入库收尾时再压回去，顺带补给同一份分享后来新增的
        origin。**必须落到 origin 覆盖上**：``classify_for_subscription`` 读的是
        ``_origin_coverage_groups``，只改 binding 会被下一次分类按 origin 上那个
        错季号重新写回来。

        带分段的混合包不压：观测的是整包，压回去等于把别的作品的集号又算到这部
        剧头上，正是分段要修掉的那件事。
        """

        stored = self.conn.execute(
            """SELECT observed_coverage_json FROM resource_origin
                WHERE resource_id = ? AND observed_coverage_json IS NOT NULL
                ORDER BY observed_at DESC LIMIT 1""",
            (resource_id,),
        ).fetchone()
        if not stored:
            return False
        groups = observed_coverage(stored["observed_coverage_json"])
        if not groups:
            return False
        origins = [
            str(row["id"]) for row in self.conn.execute(
                """SELECT id FROM resource_origin
                    WHERE resource_id = ? AND COALESCE(structured_works_json, '') = ''""",
                (resource_id,),
            ).fetchall()
        ]
        if not origins:
            return False
        bindings = [
            str(row["id"]) for row in self.conn.execute(
                "SELECT id FROM resource_media_binding WHERE resource_id = ?", (resource_id,)
            ).fetchall()
        ]
        rows = [
            (season, episode, "episode" if numbers else "season")
            for season, numbers in sorted(groups.items())
            for episode in (numbers or [0])
        ]
        primary = min(groups)
        now = iso()
        for origin_id in origins:
            self.conn.execute(
                """UPDATE resource_origin
                      SET structured_season = ?, structured_episodes_json = ?,
                          coverage_kind = ?
                    WHERE id = ?""",
                (
                    primary, json.dumps(groups[primary]),
                    "episode" if groups[primary] else "season", origin_id,
                ),
            )
            self.conn.execute(
                "DELETE FROM resource_origin_coverage WHERE origin_id = ?", (origin_id,)
            )
            self.conn.executemany(
                """INSERT INTO resource_origin_coverage
                   (origin_id, season, episode, coverage_kind, created_at)
                   VALUES (?, ?, ?, ?, ?)""",
                [(origin_id, season, episode, kind, now) for season, episode, kind in rows],
            )
        for binding_id in bindings:
            self.conn.execute(
                "DELETE FROM resource_episode_coverage WHERE binding_id = ?", (binding_id,)
            )
            self.conn.executemany(
                """INSERT INTO resource_episode_coverage
                   (binding_id, season, episode, coverage_kind, created_at)
                   VALUES (?, ?, ?, ?, ?)""",
                [(binding_id, season, episode, kind, now) for season, episode, kind in rows],
            )
        return True

    def structured_search(
        self,
        tmdb_id: int,
        media_kind: str,
        season: int,
        episode: int,
        preferred_resolution: Optional[str] = None,
        preferred_quality: Optional[str] = None,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        """Return candidates only from canonical, already-structured resources."""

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
                       origin.season_guessed
                FROM resource_media_binding binding
                JOIN catalog_media media ON media.id = binding.media_id
                JOIN resource_item item ON item.id = binding.resource_id
                JOIN resource_origin origin ON origin.resource_id = item.id
                WHERE media.tmdb_id = ? AND media.media_kind = ?
                  AND binding.match_state IN ('auto', 'confirmed')
                  AND binding.confidence >= 90
                  AND item.permanent_state IS NULL AND origin.enabled = 1
                  AND (origin.stale_at IS NULL OR origin.stale_at > ?)
                  {coverage_clause}
                ORDER BY CASE WHEN item.suspected_state IS NULL THEN 0
                              ELSE 1 END ASC,
                         binding.confidence DESC, origin.trust_score DESC,
                         item.last_seen_at DESC LIMIT 1000""",
            params,
        ).fetchall()
        grouped: Dict[str, Dict[str, Any]] = {}
        for raw in rows:
            row = dict(raw)
            item = grouped.setdefault(row["id"], {
                "resource_id": row["id"], "share_hash": row["share_hash"],
                "title": row["origin_title"] or row["title"], "url": row["share_url"],
                "work_title": row.get("origin_work_title") or row.get("work_title"),
                "transfer_type": row.get("origin_transfer_type") or row.get("transfer_type") or "share",
                "published_at": row.get("published_at"), "origin_id": row["origin_id"],
                "source": row.get("source_name") or row["provider"], "sources": [],
                "source_count": 0, "access_code_configured": False,
                "access_code": str(row.get("access_code") or "") or None,
                "access_code_state": row.get("access_code_state") or (
                    "configured" if row.get("access_code") else "missing"
                ),
                "health_url": resource_url_with_access(row["share_url"], row.get("access_code")),
                "trust_score": 0, "title_matched": True, "season_matched": True,
                "episode_matched": True, "high_confidence": True,
                # 一条资源可以有好几个来源，标题各写各的。只要**有一个**来源的季号
                # 是解析猜出来的，这条就算存疑——转存前那道闸宁可多问一句。
                "season_guessed": False,
                "match_reasons": ["已绑定 TMDB 媒体", "已结构化覆盖季集"],
                "coverage_kind": self._coverage_for_task(
                    row["binding_id"], media_kind, season, episode
                ),
                "coverage_episode_count": self._coverage_count(row["binding_id"]),
                **CandidateQuality.score(
                    " ".join(value for value in (row.get("origin_title"), row.get("origin_work_title")) if value),
                    preferred_resolution, preferred_quality,
                ),
            })
            item["sources"].append({
                "provider": row["provider"], "name": row.get("source_name") or row["provider"],
                "sourceUrl": row.get("source_url"), "publishedAt": row.get("published_at"),
                "trustScore": int(row.get("trust_score") or 0),
                "accessCode": str(row.get("access_code") or "") or None,
                "accessCodeConfigured": bool(row.get("access_code")),
                "accessCodeState": row.get("access_code_state") or (
                    "configured" if row.get("access_code") else "missing"
                ),
                "accessCodeReviewRequired": row.get("access_code_state") in {
                    "needs_review", "source_unavailable"
                },
                "transferType": row.get("origin_transfer_type") or row.get("transfer_type") or "share",
                "transferLabel": transfer_label(row.get("origin_transfer_type") or row.get("transfer_type") or "share"),
            })
            item["source_count"] += 1
            item["season_guessed"] = item["season_guessed"] or bool(row.get("season_guessed"))
            item["access_code_configured"] = item["access_code_configured"] or bool(row.get("access_code"))
            if row.get("access_code_state") in {"needs_review", "source_unavailable"}:
                item["access_code_review_required"] = True
            if int(row.get("trust_score") or 0) > item["trust_score"]:
                item["trust_score"] = int(row.get("trust_score") or 0)
                item["origin_id"] = row["origin_id"]
                item["access_code"] = str(row.get("access_code") or "") or None
                item["health_url"] = resource_url_with_access(row["share_url"], row.get("access_code"))
                item["access_code_state"] = row.get("access_code_state") or (
                    "configured" if row.get("access_code") else "missing"
                )
        for item in grouped.values():
            item["transfer_type"] = item.get("transfer_type") or transfer_type_for_url(item.get("url") or "")
            item["transfer_url"] = (
                resource_url_with_access(item["url"], item.get("access_code"))
                if item["transfer_type"] == "share" else item["url"]
            )
            item["transferUrl"] = item["transfer_url"]
            item["link_check_applicable"] = item["transfer_type"] == "share"
            item["linkCheckApplicable"] = item["link_check_applicable"]
            if not item["link_check_applicable"]:
                item["access_code"] = None
                item["access_code_configured"] = False
            item["accessCodeState"] = (
                item.get("access_code_state") or ("configured" if item.get("access_code") else "missing")
            ) if item["link_check_applicable"] else "missing"
            item["accessCodeReviewRequired"] = bool(
                item.get("access_code_review_required")
                or item["accessCodeState"] in {"needs_review", "source_unavailable"}
            ) if item["link_check_applicable"] else False
        return sorted(
            grouped.values(),
            key=lambda item: (
                item["quality_score"], item["source_count"], item["trust_score"],
                item.get("published_at") or "",
            ),
            reverse=True,
        )[:max(1, min(int(limit), 100))]

    @staticmethod
    def _subscription_titles(subscription: Dict[str, Any]) -> List[str]:
        values = [subscription.get("title"), subscription.get("original_title") or subscription.get("originalTitle")]
        values.extend(str(subscription.get("aliases") or "").replace("，", ",").split(","))
        return list(dict.fromkeys(str(value).strip() for value in values if str(value or "").strip()))

    @staticmethod
    def _title_matches(value: str, titles: Sequence[str]) -> bool:
        normalized = normalize_title(value)
        return any(
            normalize_title(title) and normalize_title(title) in normalized
            for title in titles
        )

    def _note_sibling_skip(
        self, resource_id: str, sibling: Optional[Dict[str, Any]]
    ) -> None:
        """记一句「这条没绑，因为它说的是那个兄弟」，界面上看得见。

        同一条资源每次对账都会重新走一遍这里，所以按 ``detail`` 去重——
        等资源的任务曾经因为这种复读把 ``pipeline_event`` 撑到 99.5% 全是废话。
        """

        if not sibling:
            return
        detail = (
            f"标题指向同族条目《{sibling['title']}》({sibling['tmdbId']})，未绑定；"
            f"要归入本订阅请在订阅详情页的「更多 → 剧集映射」里放行"
        )
        seen = self.conn.execute(
            """SELECT 1 FROM resource_classification_event
                WHERE resource_id = ? AND kind = 'auto' AND detail = ? LIMIT 1""",
            (resource_id, detail),
        ).fetchone()
        if seen:
            return
        with self.conn:
            self.conn.execute(
                """INSERT INTO resource_classification_event
                   (id, resource_id, binding_id, kind, detail, created_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (str(uuid.uuid4()), resource_id, None, "auto", detail, iso()),
            )

    @staticmethod
    def _sibling_blocked(
        value: str, titles: Sequence[str], blocking: Sequence[Dict[str, Any]]
    ) -> Optional[Dict[str, Any]]:
        """这条标题说的其实是同族的另一个 TMDB 条目吗。

        ``_title_matches`` 是子串匹配，「完美世界合集篇」照样命中《完美世界》，
        重剪版的集号就这么记成了正片的。判别的办法是**比谁更具体**：兄弟的名字
        比命中的订阅名更长，说明标题写的是兄弟那一条，不是订阅这一部。

        「动漫|仙逆」里没有「仙逆合集篇」，不命中，照旧绑得上——名单里的名字
        必须整个出现在标题里才算数。
        """

        if not blocking:
            return None
        normalized = normalize_title(value)
        if not normalized:
            return None
        own = max(
            (
                len(candidate)
                for candidate in (normalize_title(title) for title in titles)
                if candidate and candidate in normalized
            ),
            default=0,
        )
        return next(
            (
                item for item in blocking
                if len(item["normalized"]) > own and item["normalized"] in normalized
            ),
            None,
        )

    def _upsert_binding(
        self,
        resource_id: str,
        media_id: str,
        match_state: str,
        confidence: int,
        match_source: str,
        evidence: Dict[str, Any],
        coverage: Sequence[Tuple[int, int, str]],
    ) -> Dict[str, Any]:
        now = iso()
        existing = self.conn.execute(
            "SELECT id FROM resource_media_binding WHERE resource_id = ? AND media_id = ?",
            (resource_id, media_id),
        ).fetchone()
        binding_id = existing["id"] if existing else str(uuid.uuid4())
        with self.conn:
            self.conn.execute(
                """INSERT INTO resource_media_binding
                   (id, resource_id, media_id, match_state, confidence,
                    match_source, evidence_json, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(resource_id, media_id) DO UPDATE SET
                     match_state=CASE
                       WHEN resource_media_binding.match_state = 'confirmed' THEN 'confirmed'
                       ELSE excluded.match_state END,
                     confidence=MAX(resource_media_binding.confidence, excluded.confidence),
                     match_source=excluded.match_source, evidence_json=excluded.evidence_json,
                     updated_at=excluded.updated_at""",
                (
                    binding_id, resource_id, media_id, match_state,
                    max(0, min(int(confidence), 100)), match_source,
                    json.dumps(evidence, ensure_ascii=False), now, now,
                ),
            )
            if coverage:
                self.conn.execute(
                    "DELETE FROM resource_episode_coverage WHERE binding_id = ?",
                    (binding_id,),
                )
                self.conn.executemany(
                    """INSERT INTO resource_episode_coverage
                       (binding_id, season, episode, coverage_kind, created_at)
                       VALUES (?, ?, ?, ?, ?)""",
                    [
                        (binding_id, int(season), int(episode), kind, now)
                        for season, episode, kind in coverage
                    ],
                )
            if existing is None or match_source == "manual":
                self.conn.execute(
                    """INSERT INTO resource_classification_event
                       (id, resource_id, binding_id, kind, detail, created_at)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (
                        str(uuid.uuid4()), resource_id, binding_id,
                        "manual" if match_source == "manual" else "auto",
                        f"已关联到媒体库（{match_source}）", now,
                    ),
                )
            self._refresh_structured_profile_locked(resource_id)
        row = self.conn.execute(
            "SELECT * FROM resource_media_binding WHERE id = ?", (binding_id,)
        ).fetchone()
        return dict(row)

    def _refresh_structured_profile_locked(self, resource_id: str) -> None:
        origin = self.conn.execute(
            """SELECT * FROM resource_origin WHERE resource_id = ?
               ORDER BY structure_confidence DESC, trust_score DESC, last_seen_at DESC LIMIT 1""",
            (resource_id,),
        ).fetchone()
        if not origin:
            return
        binding = self.conn.execute(
            """SELECT media.media_kind FROM resource_media_binding binding
               JOIN catalog_media media ON media.id = binding.media_id
               WHERE binding.resource_id = ? AND binding.match_state IN ('auto', 'confirmed')
               ORDER BY CASE binding.match_state WHEN 'confirmed' THEN 0 ELSE 1 END,
                        binding.confidence DESC LIMIT 1""",
            (resource_id,),
        ).fetchone()
        episode_count = int(self.conn.execute(
            """SELECT COUNT(*) AS n FROM resource_origin_coverage
               WHERE origin_id = ? AND episode > 0""",
            (origin["id"],),
        ).fetchone()["n"])
        state = "matched" if binding else (
            "structured" if int(origin["structure_confidence"] or 0) >= 50 else "unresolved"
        )
        self.conn.execute(
            """UPDATE resource_item SET structured_kind = ?, structured_title = ?,
                   structured_year = ?, structured_season = ?,
                   structured_episode_count = ?, classification_state = ?, updated_at = ?
               WHERE id = ?""",
            (
                origin["structured_kind"] or (binding["media_kind"] if binding else None),
                origin["structured_title"],
                origin["structured_year"], origin["structured_season"],
                episode_count, state, iso(), resource_id,
            ),
        )

    def _replace_origin_coverage_locked(self, origin_id: str, structure: Any) -> None:
        self.conn.execute(
            "DELETE FROM resource_origin_coverage WHERE origin_id = ?", (origin_id,)
        )
        now = iso()
        for group in structure.coverage_groups:
            episodes = group.episodes or (0,)
            kind = (
                "season_pack"
                if group.coverage_kind == "season_pack"
                else ("episode" if group.episodes else "season")
            )
            self.conn.executemany(
                """INSERT INTO resource_origin_coverage
                   (origin_id, season, episode, coverage_kind, created_at)
                   VALUES (?, ?, ?, ?, ?)""",
                [
                    (origin_id, int(group.season), int(episode), kind, now)
                    for episode in episodes
                ],
            )

    def _coverage_for_task(self, binding_id: str, media_kind: str, season: int, episode: int) -> str:
        if media_kind == "movie":
            return "movie"
        row = self.conn.execute(
            """SELECT coverage_kind FROM resource_episode_coverage
               WHERE binding_id = ? AND season = ? AND (episode = ? OR episode = 0)
               ORDER BY CASE episode WHEN ? THEN 0 ELSE 1 END LIMIT 1""",
            (binding_id, int(season), int(episode), int(episode)),
        ).fetchone()
        return row["coverage_kind"] if row else "unknown"

    def _coverage_count(self, binding_id: str) -> int:
        return int(self.conn.execute(
            "SELECT COUNT(*) AS n FROM resource_episode_coverage WHERE binding_id = ?",
            (binding_id,),
        ).fetchone()["n"])

    @staticmethod
    def _media_public(media: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "id": media["id"], "tmdbId": int(media["tmdb_id"]),
            "mediaKind": media["media_kind"], "title": media["title"],
            "originalTitle": media.get("original_title"),
            "releaseDate": media.get("release_date"),
            "firstAirDate": media.get("first_air_date"),
            "posterPath": media.get("poster_path"),
        }

    def _binding_public(self, binding: Dict[str, Any]) -> Dict[str, Any]:
        coverage = self.conn.execute(
            """SELECT season, episode, coverage_kind FROM resource_episode_coverage
               WHERE binding_id = ? ORDER BY season, episode""",
            (binding["id"],),
        ).fetchall()
        return {
            "id": binding["id"], "matchState": binding["match_state"],
            "confidence": int(binding["confidence"]), "matchSource": binding["match_source"],
            "coverage": [
                {"season": int(row["season"]), "episode": int(row["episode"]), "kind": row["coverage_kind"]}
                for row in coverage
            ],
        }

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
        title_forms = {
            form for title in titles for form in self._title_forms(title)
        }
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
                value for value in (
                    row.get("origin_title"), row.get("origin_work_title"),
                    row.get("title"), row.get("work_title"),
                ) if value
            )
            normalized = normalize_title(searchable)
            if not any(form in normalized for form in title_forms):
                continue
            match = CandidateMatcher.evaluate(
                searchable, titles, int(season), int(episode), media_kind
            )
            if not match["title_matched"]:
                continue
            item = grouped.setdefault(row["id"], {
                "resource_id": row["id"],
                "share_hash": row["share_hash"],
                "title": row["origin_title"] or row["title"],
                "url": row["share_url"],
                "work_title": row.get("origin_work_title") or row.get("work_title"),
                "transfer_type": row.get("origin_transfer_type") or row.get("transfer_type") or "share",
                "published_at": row.get("published_at"),
                "origin_id": row["origin_id"],
                "source": row.get("source_name") or row["provider"],
                "sources": [],
                "source_count": 0,
                "access_code_configured": False,
                "access_code": str(row.get("access_code") or "") or None,
                "access_code_state": row.get("access_code_state") or (
                    "configured" if row.get("access_code") else "missing"
                ),
                "health_url": resource_url_with_access(row["share_url"], row.get("access_code")),
                "trust_score": 0,
                "ambiguous_origin": False,
                **match,
                **CandidateQuality.score(
                    searchable, preferred_resolution, preferred_quality
                ),
            })
            item["sources"].append({
                "provider": row["provider"],
                "name": row.get("source_name") or row["provider"],
                "sourceUrl": row.get("source_url"),
                "publishedAt": row.get("published_at"),
                "trustScore": int(row.get("trust_score") or 0),
                "accessCode": str(row.get("access_code") or "") or None,
                "accessCodeConfigured": bool(row.get("access_code")),
                "accessCodeState": row.get("access_code_state") or (
                    "configured" if row.get("access_code") else "missing"
                ),
                "accessCodeReviewRequired": row.get("access_code_state") in {
                    "needs_review", "source_unavailable"
                },
                "transferType": row.get("origin_transfer_type") or row.get("transfer_type") or "share",
                "transferLabel": transfer_label(row.get("origin_transfer_type") or row.get("transfer_type") or "share"),
            })
            item["source_count"] += 1
            item["access_code_configured"] = (
                item["access_code_configured"] or bool(row.get("access_code"))
            )
            item["ambiguous_origin"] = (
                item["ambiguous_origin"]
                or bool(origin_metadata.get("multiLinkAmbiguous"))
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
            item["transfer_type"] = item.get("transfer_type") or transfer_type_for_url(item.get("url") or "")
            item["transfer_url"] = (
                resource_url_with_access(item["url"], item.get("access_code"))
                if item["transfer_type"] == "share" else item["url"]
            )
            item["transferUrl"] = item["transfer_url"]
            item["link_check_applicable"] = item["transfer_type"] == "share"
            item["linkCheckApplicable"] = item["link_check_applicable"]
            if not item["link_check_applicable"]:
                item["access_code"] = None
                item["access_code_configured"] = False
            item["accessCodeState"] = (
                item.get("access_code_state") or ("configured" if item.get("access_code") else "missing")
            ) if item["link_check_applicable"] else "missing"
            item["accessCodeReviewRequired"] = bool(
                item.get("access_code_review_required")
                or item["accessCodeState"] in {"needs_review", "source_unavailable"}
            ) if item["link_check_applicable"] else False
            source_names = list(dict.fromkeys(
                source["name"] for source in item["sources"] if source.get("name")
            ))
            item["source"] = " · ".join(source_names[:3])
            word_excluded = has_auto_exclusion(item["title"])
            excluded = word_excluded or item["ambiguous_origin"]
            item["auto_excluded"] = excluded
            reasons = []
            if item["title_matched"]: reasons.append("标题匹配")
            if item["season_matched"]: reasons.append("季度匹配")
            if item["episode_matched"]: reasons.append("集数覆盖")
            if item["source_count"] > 1: reasons.append(f"{item['source_count']} 个来源交叉验证")
            if word_excluded: reasons.append("包含自动排除词")
            if item["ambiguous_origin"]: reasons.append("多链接消息需人工确认")
            item["match_reasons"] = reasons
            item["high_confidence"] = bool(item["high_confidence"] and not excluded)
            results.append(item)
        return sorted(
            results,
            key=lambda item: (
                item["high_confidence"], item["episode_matched"], item["season_matched"],
                item["quality_score"], item["source_count"], item["trust_score"],
                item.get("published_at") or "",
            ),
            reverse=True,
        )[:max(1, min(int(limit), 100))]

    def mark_origin_access_error(self, origin_id: str, detail: str) -> None:
        with self.conn:
            self.conn.execute(
                """UPDATE resource_origin SET enabled = 0,
                   failure_code = 'access_code_invalid', failure_detail = ?
                   WHERE id = ?""",
                (detail, origin_id),
            )

    def add_validation_event(
        self,
        resource_id: str,
        kind: str,
        result_code: str,
        *,
        previous_state: Optional[str] = None,
        new_state: Optional[str] = None,
        detail: Optional[str] = None,
        origin_id: Optional[str] = None,
        job_id: Optional[str] = None,
    ) -> None:
        with self.conn:
            self.conn.execute(
                """INSERT INTO resource_validation_event
                   (id, resource_id, origin_id, job_id, kind, result_code,
                    previous_state, new_state, detail, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    str(uuid.uuid4()), resource_id, origin_id, job_id, kind,
                    result_code, previous_state, new_state,
                    redact_sensitive(detail or "")[:1000] or None, iso(),
                ),
            )

    def mark_share_invalid(
        self,
        share_hash: str,
        code: str,
        detail: str,
        *,
        source: str = "pan115",
        job_id: Optional[str] = None,
    ) -> None:
        if code not in PERMANENT_SHARE_CODES:
            raise ValueError("only explicit permanent share failures may be persisted")
        row = self.conn.execute(
            "SELECT id, permanent_state FROM resource_item WHERE share_hash = ?",
            (share_hash,),
        ).fetchone()
        if not row:
            return
        now = iso()
        with self.conn:
            self.conn.execute(
                """UPDATE resource_item SET permanent_state = ?,
                   permanent_reason = ?, permanent_verified_at = ?,
                   permanent_source = ?, suspected_state = NULL,
                   suspected_reason = NULL, suspected_at = NULL,
                   last_recheck_at = CASE WHEN ? IS NULL THEN last_recheck_at ELSE ? END,
                   last_recheck_result = CASE WHEN ? IS NULL THEN last_recheck_result ELSE ? END,
                   updated_at = ? WHERE share_hash = ?""",
                (
                    code, redact_sensitive(detail)[:1000], now, source,
                    job_id, now, job_id, code, now, share_hash,
                ),
            )
            self.conn.execute(
                """INSERT INTO resource_validation_event
                   (id, resource_id, job_id, kind, result_code, previous_state,
                    new_state, detail, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    str(uuid.uuid4()), row["id"], job_id,
                    "permanent_recheck" if job_id else "pan115_confirmation",
                    code, row["permanent_state"], code,
                    redact_sensitive(detail)[:1000], now,
                ),
            )

    def mark_share_suspected(
        self, share_hash: str, code: str, detail: str
    ) -> None:
        row = self.conn.execute(
            "SELECT id, permanent_state FROM resource_item WHERE share_hash = ?",
            (share_hash,),
        ).fetchone()
        if not row or row["permanent_state"]:
            return
        now = iso()
        with self.conn:
            self.conn.execute(
                """UPDATE resource_item SET suspected_state = ?,
                   suspected_reason = ?, suspected_at = ?, updated_at = ?
                   WHERE share_hash = ?""",
                (code, redact_sensitive(detail)[:1000], now, now, share_hash),
            )
            self.conn.execute(
                """INSERT INTO resource_validation_event
                   (id, resource_id, kind, result_code, previous_state,
                    new_state, detail, created_at)
                   VALUES (?, ?, 'pan115_transfer', ?, NULL, 'suspected',
                           ?, ?)""",
                (
                    str(uuid.uuid4()), row["id"], code,
                    redact_sensitive(detail)[:1000], now,
                ),
            )

    def clear_share_suspicion(self, share_hash: str, detail: str) -> None:
        """Retire a suspicion once the share has actually been received again.

        Nothing else clears ``suspected_state``: ``restore_share`` only runs on
        permanently retired resources.  Without this, a share demoted after one
        refused transfer would stay demoted forever, even after 115 starts
        accepting it again.  A completed ``share/receive`` is the only evidence
        that settles the question, so this is the only caller.
        """

        row = self.conn.execute(
            """SELECT id, suspected_state FROM resource_item
               WHERE share_hash = ?""",
            (share_hash,),
        ).fetchone()
        if not row or not row["suspected_state"]:
            return
        now = iso()
        with self.conn:
            self.conn.execute(
                """UPDATE resource_item SET suspected_state = NULL,
                   suspected_reason = NULL, suspected_at = NULL, updated_at = ?
                   WHERE share_hash = ?""",
                (now, share_hash),
            )
            self.conn.execute(
                """INSERT INTO resource_validation_event
                   (id, resource_id, kind, result_code, previous_state,
                    new_state, detail, created_at)
                   VALUES (?, ?, 'pan115_transfer', 'restored', 'suspected',
                           NULL, ?, ?)""",
                (
                    str(uuid.uuid4()), row["id"],
                    redact_sensitive(detail)[:1000], now,
                ),
            )

    def restore_share(
        self, resource_id: str, detail: str, job_id: str
    ) -> None:
        row = self.conn.execute(
            "SELECT permanent_state FROM resource_item WHERE id = ?",
            (resource_id,),
        ).fetchone()
        if not row:
            raise KeyError(resource_id)
        now = iso()
        with self.conn:
            self.conn.execute(
                """UPDATE resource_item SET permanent_state = NULL,
                   permanent_reason = NULL, permanent_verified_at = NULL,
                   permanent_source = NULL, suspected_state = NULL,
                   suspected_reason = NULL, suspected_at = NULL,
                   last_recheck_at = ?, last_recheck_result = 'restored',
                   updated_at = ? WHERE id = ?""",
                (now, now, resource_id),
            )
            self.conn.execute(
                """INSERT INTO resource_validation_event
                   (id, resource_id, job_id, kind, result_code, previous_state,
                    new_state, detail, created_at)
                   VALUES (?, ?, ?, 'permanent_recheck', 'restored', ?,
                           'restored', ?, ?)""",
                (
                    str(uuid.uuid4()), resource_id, job_id,
                    row["permanent_state"], redact_sensitive(detail)[:1000], now,
                ),
            )

    def record_recheck(
        self,
        resource_id: str,
        result: str,
        detail: str,
        job_id: str,
        origin_id: Optional[str] = None,
    ) -> None:
        row = self.conn.execute(
            "SELECT permanent_state FROM resource_item WHERE id = ?",
            (resource_id,),
        ).fetchone()
        if not row:
            raise KeyError(resource_id)
        now = iso()
        with self.conn:
            self.conn.execute(
                """UPDATE resource_item SET last_recheck_at = ?,
                   last_recheck_result = ?, updated_at = ? WHERE id = ?""",
                (now, result, now, resource_id),
            )
            self.conn.execute(
                """INSERT INTO resource_validation_event
                   (id, resource_id, origin_id, job_id, kind, result_code,
                    previous_state, new_state, detail, created_at)
                   VALUES (?, ?, ?, ?, 'permanent_recheck', ?, ?, ?, ?, ?)""",
                (
                    str(uuid.uuid4()), resource_id, origin_id, job_id, result,
                    row["permanent_state"], row["permanent_state"],
                    redact_sensitive(detail)[:1000], now,
                ),
            )

    def resources_for_check(
        self, resource_ids: Sequence[str], *, permanent_only: bool = False
    ) -> List[Dict[str, Any]]:
        ids = list(dict.fromkeys(str(item) for item in resource_ids if item))
        if not ids:
            return []
        marks = ",".join("?" for _ in ids)
        permanent = " AND item.permanent_state IS NOT NULL" if permanent_only else ""
        rows = self.conn.execute(
            f"""SELECT item.id AS resource_id, item.share_hash, item.share_url,
                       item.permanent_state, origin.id AS origin_id,
                       origin.access_code, origin.trust_score,
                       origin.last_seen_at, origin.health_url_hash
                FROM resource_item item
                LEFT JOIN resource_origin origin
                  ON origin.resource_id = item.id
                 AND origin.enabled = 1
                 AND (origin.stale_at IS NULL OR origin.stale_at > ?)
                WHERE item.id IN ({marks}) AND item.transfer_type = 'share'{permanent}
                ORDER BY item.id, origin.trust_score DESC,
                         origin.last_seen_at DESC""",
            (iso(), *ids),
        ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["health_url"] = resource_url_with_access(
                item["share_url"], item.get("access_code")
            )
            item["health_url_hash"] = (
                item.get("health_url_hash")
                or resource_url_hash(item["health_url"])
            )
            result.append(item)
        order = {resource_id: index for index, resource_id in enumerate(ids)}
        return sorted(result, key=lambda item: order.get(item["resource_id"], len(order)))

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
                ids: List[str] = []
                try:
                    escaped = term.replace('"', '""')
                    ids = [
                        row["resource_id"]
                        for row in self.conn.execute(
                            """SELECT resource_id FROM resource_search_fts
                               WHERE resource_search_fts MATCH ? LIMIT 2000""",
                            (f'"{escaped}"',),
                        ).fetchall()
                    ]
                except sqlite3.OperationalError:
                    ids = []
                if ids:
                    marks = ",".join("?" for _ in ids)
                    clauses.append(
                        f"(item.id IN ({marks}) OR item.share_url LIKE ?)"
                    )
                    params.extend(ids)
                    params.append(f"%{term}%")
                else:
                    clauses.append(
                        "(item.normalized_title LIKE ? OR item.share_url LIKE ?)"
                    )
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
            outer_clauses.append(
                f"({field} {operator} ? OR ({field} = ? AND id > ?))"
            )
            outer_params.extend((cursor_value, cursor_value, cursor_id))
        outer_where = (
            " WHERE " + " AND ".join(outer_clauses) if outer_clauses else ""
        )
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
            self._resource_public(
                dict(row), origin_rows=grouped_origins.get(row["id"], [])
            )
            for row in rows
        ]
        profiles = self._display_profiles(
            [dict(row) for row in rows], grouped_origins
        )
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
            next_cursor = self._encode_keyset_cursor(
                sort, rows[-1][field], rows[-1]["id"]
            )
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
            dict(row), include_origins=True,
            origin_rows=grouped_origins.get(resource_id, []),
        )
        item.update(
            self._display_profiles([dict(row)], grouped_origins).get(resource_id, {})
        )
        origin_coverage = self._origin_coverage_groups(
            [origin["id"] for origin in item.get("origins", [])]
        )
        for origin in item.get("origins", []):
            origin["coverageGroups"] = origin_coverage.get(origin["id"], [])
            origin["coverageLabel"] = _coverage_label(
                origin["coverageGroups"]
            )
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
                    if event["origin_id"] else None
                ),
                "createdAt": event["created_at"],
            }
            for event in events
        ]
        item["mediaBindings"] = self.media_bindings(resource_id)
        item["classificationEvents"] = [
            {
                "id": row["id"], "bindingId": row["binding_id"],
                "kind": row["kind"], "detail": redact_sensitive(row["detail"] or ""),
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
                "id": binding["media_id"], "tmdb_id": binding["tmdb_id"],
                "media_kind": binding["media_kind"], "title": binding["title"],
                "original_title": binding.get("original_title"),
                "release_date": binding.get("release_date"),
                "first_air_date": binding.get("first_air_date"),
                "poster_path": binding.get("poster_path"),
            }
            result.append({
                **self._binding_public(binding), "media": self._media_public(media),
            })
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
        return [self._media_public(dict(row)) for row in rows]

    @staticmethod
    def _encode_keyset_cursor(sort: str, value: Any, resource_id: str) -> str:
        return base64.urlsafe_b64encode(
            json.dumps(
                {"sort": sort, "value": value, "id": resource_id},
                separators=(",", ":"),
            ).encode("utf-8")
        ).decode("ascii").rstrip("=")

    @staticmethod
    def _decode_keyset_cursor(
        cursor: Optional[str], sort: str
    ) -> Tuple[Optional[Any], Optional[str]]:
        if not cursor:
            return None, None
        try:
            padding = "=" * (-len(cursor) % 4)
            payload = json.loads(
                base64.urlsafe_b64decode(cursor + padding).decode("utf-8")
            )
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
        item_transfer_type = item.get("transfer_type") or transfer_type_for_url(item.get("share_url") or "")
        item_link_applicable = item_transfer_type == "share"
        origins = []
        for raw in rows:
            origin = dict(raw)
            origin_transfer_type = origin.get("transfer_type") or item_transfer_type
            origin_link_applicable = origin_transfer_type == "share"
            expires = None
            if origin.get("link_expires_at"):
                try:
                    expires = datetime.fromisoformat(origin["link_expires_at"])
                    if expires.tzinfo is None:
                        expires = expires.replace(tzinfo=now.tzinfo)
                except ValueError:
                    expires = None
            current = not origin.get("link_expires_at") or bool(expires and expires > now)
            stale = bool(origin.get("stale_at") and origin["stale_at"] <= iso(now))
            origins.append({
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
                "accessCode": str(origin.get("access_code") or "") or None if origin_link_applicable else None,
                "accessCodeConfigured": bool(origin.get("access_code")) if origin_link_applicable else False,
                "accessCodeState": origin.get("access_code_state") or (
                    "configured" if origin.get("access_code") else "missing"
                ),
                "accessCodeReviewRequired": origin_link_applicable and origin.get("access_code_state") in {
                    "needs_review", "source_unavailable"
                },
                "transferType": origin_transfer_type,
                "transferLabel": transfer_label(origin_transfer_type),
                "transferUrl": (
                    canonical_share_url(str(item.get("share_url") or ""), str(origin.get("access_code") or ""))
                    if origin_link_applicable else str(item.get("share_url") or "")
                ),
                "shareURL": (
                    canonical_share_url(str(item.get("share_url") or ""), str(origin.get("access_code") or ""))
                    if origin_link_applicable else str(item.get("share_url") or "")
                ),
                "linkCheckApplicable": origin_link_applicable,
                "linkState": (
                    origin.get("link_state") if current else None
                ) if origin_link_applicable else "not_applicable",
                "linkSummary": (
                    redact_sensitive(origin.get("link_summary") or "")
                    if current else None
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
            })
        active = [
            origin for origin in origins
            if origin["enabled"] and not origin["stale"]
        ]
        active_states = [origin["linkState"] for origin in active if origin["linkState"]]
        published_values = [
            str(origin["publishedAt"])
            for origin in origins if origin.get("publishedAt")
        ]
        latest_published_at = (
            item.get("latest_published_at")
            or (max(published_values) if published_values else None)
            or item.get("first_seen_at")
        )
        if not item_link_applicable:
            link_state = "not_applicable"
        elif item.get("permanent_state"):
            link_state = "permanent_invalid"
        elif item.get("suspected_state"):
            link_state = "suspected_invalid"
        elif not active:
            link_state = "no_active_source"
        elif "ok" in active_states:
            link_state = "ok"
        elif not active_states:
            link_state = "unchecked"
        elif all(state == "bad" for state in active_states):
            link_state = "bad"
        elif "locked" in active_states:
            link_state = "locked"
        elif "uncertain" in active_states:
            link_state = "uncertain"
        else:
            link_state = "unsupported"
        checked = [
            origin for origin in origins if origin.get("linkCheckedAt")
        ]
        latest = max(
            checked, key=lambda origin: origin["linkCheckedAt"]
        ) if checked else None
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
            "accessCode": primary_origin.get("accessCode") if primary_origin and item_link_applicable else None,
            "cloudType": item["cloud_type"],
            "transferType": item_transfer_type,
            "transferLabel": transfer_label(item_transfer_type),
            "transferUrl": (
                primary_origin["shareURL"] if primary_origin and item_link_applicable else item["share_url"]
            ),
            "linkState": link_state,
            "linkCheckApplicable": item_link_applicable,
            "linkSummary": latest.get("linkSummary") if latest else None,
            "linkCheckedAt": latest.get("linkCheckedAt") if latest else None,
            "linkExpiresAt": latest.get("linkExpiresAt") if latest else None,
            "linkCacheHit": latest.get("linkCacheHit") if latest else False,
            "sourceCount": len(origins),
            "activeSourceCount": len(active),
            "providers": list(dict.fromkeys(
                origin["provider"] for origin in origins
            )),
            "accessCodeConfigured": item_link_applicable and any(
                origin["accessCodeConfigured"] for origin in origins
            ),
            "accessCodeState": next(
                (origin.get("accessCodeState") for origin in origins
                 if origin.get("accessCodeState") in {"needs_review", "source_unavailable"}),
                "configured" if any(origin["accessCodeConfigured"] for origin in origins)
                else "missing",
            ) if item_link_applicable else "missing",
            "accessCodeReviewRequired": item_link_applicable and any(
                origin.get("accessCodeReviewRequired") for origin in origins
            ),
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
            "canRecheckPermanent": bool(item.get("permanent_state") and active and item_link_applicable),
        }
        if include_origins:
            result["origins"] = origins
        return result

    def _origin_rows_for(
        self, resource_ids: Sequence[str]
    ) -> Dict[str, List[Dict[str, Any]]]:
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

    def _origin_coverage_groups(
        self, origin_ids: Sequence[str]
    ) -> Dict[str, List[Dict[str, Any]]]:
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
            group = origin.setdefault(int(row["season"]), {
                "season": int(row["season"]),
                "episodes": [],
                "coverageKind": str(row["coverage_kind"]),
            })
            if int(row["episode"] or 0) > 0:
                group["episodes"].append(int(row["episode"]))
        return {
            origin_id: list(seasons.values())
            for origin_id, seasons in raw.items()
        }

    def display_profiles_for(
        self, resource_ids: Sequence[str]
    ) -> Dict[str, Dict[str, Any]]:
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
                    "year": self._date_year(
                        row["release_date"] or row["first_air_date"]
                    ),
                }
                bindings[resource_id] = selected
            if row["season"] is None or int(row["season"] or 0) <= 0:
                continue
            seasons = binding_seasons.setdefault(resource_id, {})
            group = seasons.setdefault(int(row["season"]), {
                "season": int(row["season"]), "episodes": [],
                "coverageKind": row["coverage_kind"] or "episode",
            })
            if int(row["episode"] or 0) > 0:
                group["episodes"].append(int(row["episode"]))

        all_origin_ids = [
            str(origin["id"])
            for origins in origins_by_resource.values() for origin in origins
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
                groups = origin_coverage.get(
                    str((preferred_origin or {}).get("id") or ""), []
                )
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

    def query(self, provider: str, query: str, media_kind: str, season: int) -> Optional[Dict[str, Any]]:
        digest = _query_hash(query, media_kind, season)
        row = self.conn.execute(
            "SELECT * FROM resource_query WHERE provider = ? AND query_hash = ?",
            (provider, digest),
        ).fetchone()
        return dict(row) if row else None

    def schedule_fetch(
        self,
        provider: str,
        query: str,
        media_kind: str,
        season: int,
        *,
        priority: int,
        reason: str,
        task_id: Optional[str] = None,
        force: bool = False,
    ) -> Dict[str, Any]:
        digest = _query_hash(query, media_kind, season)
        cached = self.query(provider, query, media_kind, season)
        if cached and not force and cached["expires_at"] > iso():
            return {
                "cached": True,
                "queryId": cached["id"],
                "jobId": None,
                "created": False,
                "externalQuery": False,
            }
        row = self.conn.execute(
            """SELECT * FROM resource_fetch_job WHERE provider = ? AND query_hash = ?
               AND state IN ('pending', 'running') LIMIT 1""",
            (provider, digest),
        ).fetchone()
        now = iso()
        job_id = row["id"] if row else str(uuid.uuid4())
        with self.conn:
            if not row:
                self.conn.execute(
                    """INSERT INTO resource_fetch_job
                       (id, provider, query_hash, query_text, media_kind, season,
                        priority, reason, state, next_run_at, created_at, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)""",
                    (
                        job_id, provider, digest, query, media_kind, int(season or 0),
                        int(priority), reason, now, now, now,
                    ),
                )
            elif int(priority) < int(row["priority"]):
                self.conn.execute(
                    "UPDATE resource_fetch_job SET priority = ?, updated_at = ? WHERE id = ?",
                    (int(priority), now, job_id),
                )
            if task_id:
                self.conn.execute(
                    """INSERT OR IGNORE INTO resource_fetch_waiter
                       (job_id, task_id, created_at) VALUES (?, ?, ?)""",
                    (job_id, task_id, now),
                )
        return {
            "cached": False,
            "queryId": cached["id"] if cached else None,
            "jobId": job_id,
            # A pre-existing active row will already make exactly one provider
            # request.  Callers can join it without spending another budget slot.
            "created": row is None,
            "externalQuery": row is None,
        }

    def has_active_fetch(
        self,
        provider: str,
        titles: Sequence[str],
        media_kind: str,
        season: int,
    ) -> bool:
        """Whether this media/season already has a coalesced provider request."""

        hashes = list(dict.fromkeys(
            _query_hash(title, media_kind, season)
            for title in titles if normalize_title(title)
        ))
        if not hashes:
            return False
        marks = ",".join("?" for _ in hashes)
        row = self.conn.execute(
            f"""SELECT 1 FROM resource_fetch_job
                WHERE provider = ? AND query_hash IN ({marks})
                  AND state IN ('pending', 'running') LIMIT 1""",
            (provider, *hashes),
        ).fetchone()
        return row is not None

    def acquire_fetch(self, lease_seconds: int = 90) -> Optional[Dict[str, Any]]:
        now = iso()
        row = self.conn.execute(
            """SELECT * FROM resource_fetch_job
               WHERE state = 'pending' AND (next_run_at IS NULL OR next_run_at <= ?)
                 AND (lease_until IS NULL OR lease_until <= ?)
               ORDER BY priority ASC, created_at ASC LIMIT 1""",
            (now, now),
        ).fetchone()
        if not row:
            return None
        lease = iso(utcnow() + timedelta(seconds=lease_seconds))
        with self.conn:
            changed = self.conn.execute(
                """UPDATE resource_fetch_job SET state = 'running', lease_until = ?,
                   updated_at = ? WHERE id = ? AND state = 'pending'""",
                (lease, now, row["id"]),
            )
        return dict(row) if changed.rowcount == 1 else None

    def finish_fetch(
        self, job: Dict[str, Any], state: str, count: int = 0,
        error_code: Optional[str] = None, retry_after: Optional[int] = None,
    ) -> str:
        now = utcnow()
        if state == "success":
            ttl = timedelta(hours=6) if count else timedelta(hours=2)
        elif error_code == "rate_limited":
            # Honor the provider's explicit Retry-After.  Without one, leave
            # a full 30-minute quiet period before the next automatic attempt.
            ttl = timedelta(seconds=max(60, int(retry_after or 1800)))
        else:
            ttl = timedelta(minutes=15)
        query_id = str(uuid.uuid4())
        existing = self.conn.execute(
            "SELECT id FROM resource_query WHERE provider = ? AND query_hash = ?",
            (job["provider"], job["query_hash"]),
        ).fetchone()
        if existing:
            query_id = existing["id"]
        with self.conn:
            self.conn.execute(
                """INSERT INTO resource_query
                   (id, provider, query_hash, query_text, media_kind, season, state,
                    result_count, error_code, requested_at, completed_at, expires_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(provider, query_hash) DO UPDATE SET
                     state=excluded.state, result_count=excluded.result_count,
                     error_code=excluded.error_code, requested_at=excluded.requested_at,
                     completed_at=excluded.completed_at, expires_at=excluded.expires_at""",
                (
                    query_id, job["provider"], job["query_hash"], job["query_text"],
                    job.get("media_kind"), int(job.get("season") or 0), state,
                    int(count), error_code, iso(now), iso(now), iso(now + ttl),
                ),
            )
            self.conn.execute(
                """UPDATE resource_fetch_job SET state = 'completed',
                   error_code = ?, lease_until = NULL, completed_at = ?, updated_at = ?
                   WHERE id = ?""",
                (error_code, iso(now), iso(now), job["id"]),
            )
        return query_id

    def query_id_for_job(self, job: Dict[str, Any]) -> str:
        row = self.conn.execute(
            "SELECT id FROM resource_query WHERE provider = ? AND query_hash = ?",
            (job["provider"], job["query_hash"]),
        ).fetchone()
        if row:
            return row["id"]
        return self.finish_fetch(job, "running", 0)

    def stats(self) -> Dict[str, Any]:
        rows = self.conn.execute(
            "SELECT * FROM resource_item ORDER BY last_seen_at DESC"
        ).fetchall()
        grouped_origins = self._origin_rows_for([row["id"] for row in rows])
        items = [
            self._resource_public(
                dict(row), origin_rows=grouped_origins.get(row["id"], [])
            )
            for row in rows
        ]
        origins = {
            row["provider"]: int(row["n"])
            for row in self.conn.execute(
                "SELECT provider, COUNT(*) AS n FROM resource_origin WHERE enabled = 1 GROUP BY provider"
            ).fetchall()
        }
        queued = self.conn.execute(
            "SELECT COUNT(*) AS n FROM resource_fetch_job WHERE state IN ('pending', 'running')"
        ).fetchone()["n"]
        states: Dict[str, int] = {}
        transfer_type_counts: Dict[str, int] = {}
        for item in items:
            states[item["linkState"]] = states.get(item["linkState"], 0) + 1
            kind = item.get("transferType") or "share"
            transfer_type_counts[kind] = transfer_type_counts.get(kind, 0) + 1
        latest = self.conn.execute(
            """WITH resource_latest AS (
                   SELECT item.id,
                          COALESCE(MAX(NULLIF(origin.published_at, '')),
                                   item.first_seen_at) AS latest_at
                     FROM resource_item item
                     LEFT JOIN resource_origin origin ON origin.resource_id = item.id
                    GROUP BY item.id
                 )
                 SELECT latest.id, latest.latest_at,
                        (SELECT origin.provider FROM resource_origin origin
                          WHERE origin.resource_id = latest.id
                          ORDER BY NULLIF(origin.published_at, '') DESC,
                                   origin.enabled DESC, origin.last_seen_at DESC
                          LIMIT 1) AS provider
                   FROM resource_latest latest
                  ORDER BY latest.latest_at DESC, latest.id
                  LIMIT 1"""
        ).fetchone()
        telegram_last = self.conn.execute(
            "SELECT MAX(last_synced_at) AS value FROM telegram_channel"
        ).fetchone()
        return {
            "resourceCount": len(items),
            "availableCount": states.get("ok", 0),
            "uncheckedCount": states.get("unchecked", 0),
            "suspectedCount": states.get("suspected_invalid", 0),
            "permanentInvalidCount": states.get("permanent_invalid", 0),
            "transferTypeCounts": transfer_type_counts,
            "notCheckableCount": states.get("not_applicable", 0),
            "restoredCount": sum(
                item.get("lastRecheckResult") == "restored" for item in items
            ),
            "states": states,
            "origins": origins,
            "fetchQueueDepth": int(queued),
            "latestResourceAt": latest["latest_at"] if latest else None,
            "latestResourceProvider": latest["provider"] if latest else None,
            "latestTelegramSyncAt": telegram_last["value"] if telegram_last else None,
        }

    def prewarm_state(
        self, titles: Sequence[str], media_kind: str, season: int
    ) -> Dict[str, Any]:
        hashes = [_query_hash(title, media_kind, season) for title in titles if title]
        if not hashes:
            return {"status": "idle", "lastCompletedAt": None, "resultCount": 0}
        marks = ",".join("?" for _ in hashes)
        active = self.conn.execute(
            f"""SELECT COUNT(*) AS n FROM resource_fetch_job
                WHERE provider = 'pansou' AND query_hash IN ({marks})
                  AND state IN ('pending', 'running')""",
            hashes,
        ).fetchone()["n"]
        rows = self.conn.execute(
            f"""SELECT * FROM resource_query WHERE provider = 'pansou'
                AND query_hash IN ({marks}) ORDER BY completed_at DESC""",
            hashes,
        ).fetchall()
        if active:
            status = "queued"
        elif rows and any(row["state"] == "success" for row in rows):
            status = "ready"
        elif rows:
            status = "error"
        else:
            status = "idle"
        return {
            "status": status,
            "lastCompletedAt": rows[0]["completed_at"] if rows else None,
            "resultCount": sum(int(row["result_count"] or 0) for row in rows),
        }

    def prune(self) -> Dict[str, int]:
        cutoff = iso(utcnow() - timedelta(days=30))
        with self.conn:
            queries = self.conn.execute(
                "DELETE FROM resource_query WHERE expires_at < ?", (cutoff,)
            ).rowcount
            jobs = self.conn.execute(
                "DELETE FROM resource_fetch_job WHERE state = 'completed' AND completed_at < ?",
                (cutoff,),
            ).rowcount
        return {"queries": queries, "jobs": jobs}
