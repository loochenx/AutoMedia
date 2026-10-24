from __future__ import annotations
import sqlite3
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from app.domain import normalize_title
from app.services.resource_coverage import ResourceCoverage
from app.resource_catalog_common import (
    logger as logger,
    PERMANENT_SHARE_CODES as PERMANENT_SHARE_CODES,
    title_converters,
    evidence_label as evidence_label,
)

from app.resource_catalog_origins import ResourceCatalogOrigins, ResourceCatalogOriginsDependencies
from app.resource_catalog_coverage import (
    ResourceCatalogCoverage,
    ResourceCatalogCoverageDependencies,
)
from app.resource_catalog_queries import ResourceCatalogQueries, ResourceCatalogQueriesDependencies
from app.resource_catalog_validation import (
    ResourceCatalogValidation,
)
from app.resource_catalog_fetch import ResourceCatalogFetch, ResourceCatalogFetchDependencies


class ResourceCatalog:
    """Shared-connection facade over origin, coverage, query and fetch repositories."""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self.coverage = ResourceCoverage(conn)
        self._s2t, self._t2s = title_converters()
        self._origins = ResourceCatalogOrigins(
            conn,
            ResourceCatalogOriginsDependencies(
                _refresh_structured_profile_locked=lambda *args, **kwargs: (
                    self._refresh_structured_profile_locked(*args, **kwargs)
                )
            ),
            self.coverage,
        )
        self._coverage = ResourceCatalogCoverage(
            conn,
            ResourceCatalogCoverageDependencies(
                _origin_coverage_groups=lambda *args, **kwargs: self._origin_coverage_groups(
                    *args, **kwargs
                )
            ),
            self.coverage,
        )
        self._queries = ResourceCatalogQueries(
            conn,
            ResourceCatalogQueriesDependencies(
                _binding_public=lambda *args, **kwargs: self._binding_public(*args, **kwargs),
                _media_public=lambda *args, **kwargs: self._media_public(*args, **kwargs),
                _title_forms=lambda *args, **kwargs: self._title_forms(*args, **kwargs),
            ),
            self.coverage,
        )
        self._validation = ResourceCatalogValidation(conn)
        self._fetch = ResourceCatalogFetch(
            conn,
            ResourceCatalogFetchDependencies(
                _origin_rows_for=lambda *args, **kwargs: self._origin_rows_for(*args, **kwargs),
                _resource_public=lambda *args, **kwargs: self._resource_public(*args, **kwargs),
            ),
        )

    def _title_forms(self, value: str) -> List[str]:
        forms = [normalize_title(value)]
        if self._s2t and self._t2s:
            forms.extend(
                [
                    normalize_title(self._s2t.convert(value)),
                    normalize_title(self._t2s.convert(value)),
                ]
            )
        return list(dict.fromkeys((item for item in forms if item)))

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
        return self._origins.ingest(
            provider,
            title,
            share_url,
            source_key=source_key,
            source_name=source_name,
            source_url=source_url,
            work_title=work_title,
            access_code=access_code,
            published_at=published_at,
            trust_score=trust_score,
            metadata=metadata,
            transfer_type=transfer_type,
        )

    def ingest_pansou(self, query_id: str, hits: Iterable[Any]) -> int:
        return self._origins.ingest_pansou(query_id, hits)

    def update_origin_access_code(
        self, origin_id: str, access_code: str, share_url: Optional[str] = None
    ) -> bool:
        return self._origins.update_origin_access_code(origin_id, access_code, share_url)

    def set_origin_access_code_state(
        self,
        origin_id: str,
        access_code: Optional[str],
        state: str,
        share_url: Optional[str] = None,
    ) -> bool:
        return self._origins.set_origin_access_code_state(origin_id, access_code, state, share_url)

    def mark_origin_access_code_review(self, origin_id: str, state: str) -> bool:
        return self._origins.mark_origin_access_code_review(origin_id, state)

    def ensure_media_for_subscription(self, subscription: Dict[str, Any]) -> Dict[str, Any]:
        return self._coverage.ensure_media_for_subscription(subscription)

    def media_by_tmdb(self, tmdb_id: int, media_kind: str) -> Dict[str, Any]:
        return self._coverage.media_by_tmdb(tmdb_id, media_kind)

    def declared_seasons(self, subscription: Dict[str, Any]) -> Dict[int, int]:
        return self._coverage.declared_seasons(subscription)

    def declared_season_reach(self, subscription: Dict[str, Any]) -> Dict[int, int]:
        return self._coverage.declared_season_reach(subscription)

    def tmdb_season_lengths(self, tmdb_id: int) -> Dict[int, int]:
        return self._coverage.tmdb_season_lengths(tmdb_id)

    def unmapped_publisher_seasons(self, subscription: Dict[str, Any]) -> List[int]:
        return self._coverage.unmapped_publisher_seasons(subscription)

    def pending_publisher_seasons(self, subscription: Dict[str, Any]) -> List[int]:
        return self._coverage.pending_publisher_seasons(subscription)

    def pending_season_resource_count(
        self, subscription: Dict[str, Any], seasons: Sequence[int]
    ) -> int:
        return self._coverage.pending_season_resource_count(subscription, seasons)

    def alias_evidence(
        self, subscription: Dict[str, Any], publisher_season: int
    ) -> List[Dict[str, Any]]:
        return self._coverage.alias_evidence(subscription, publisher_season)

    def _alias_sources(self, subscription: Dict[str, Any]) -> List[Dict[str, Any]]:
        return self._coverage._alias_sources(subscription)

    def classify_for_subscription(self, subscription: Dict[str, Any]) -> int:
        return self._coverage.classify_for_subscription(subscription)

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
        return self._coverage.bind_resource_to_media(
            resource_id,
            tmdb_id=tmdb_id,
            media_kind=media_kind,
            title=title,
            original_title=original_title,
            release_date=release_date,
            first_air_date=first_air_date,
            season=season,
            episodes=episodes,
            coverage_kind=coverage_kind,
        )

    def record_observed_season(
        self,
        share_hash: str,
        observed: Dict[int, Sequence[int]],
        detail: str,
        *,
        source: str = "transfer_files",
    ) -> bool:
        return self._coverage.record_observed_season(share_hash, observed, detail, source=source)

    def _record_observed_season_locked(
        self,
        share_hash: str,
        observed: Dict[int, Sequence[int]],
        detail: str,
        *,
        source: str = "transfer_files",
    ) -> bool:
        return self._coverage._record_observed_season_locked(
            share_hash, observed, detail, source=source
        )

    @staticmethod
    def _subscription_titles(subscription: Dict[str, Any]) -> List[str]:
        return ResourceCatalogCoverage._subscription_titles(subscription)

    @staticmethod
    def _title_matches(value: str, titles: Sequence[str]) -> bool:
        return ResourceCatalogCoverage._title_matches(value, titles)

    def _note_sibling_skip(self, resource_id: str, sibling: Optional[Dict[str, Any]]) -> None:
        return self._coverage._note_sibling_skip(resource_id, sibling)

    @staticmethod
    def _sibling_blocked(
        value: str, titles: Sequence[str], blocking: Sequence[Dict[str, Any]]
    ) -> Optional[Dict[str, Any]]:
        return ResourceCatalogCoverage._sibling_blocked(value, titles, blocking)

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
        return self._coverage._upsert_binding(
            resource_id, media_id, match_state, confidence, match_source, evidence, coverage
        )

    def _refresh_structured_profile_locked(self, resource_id: str) -> None:
        return self._coverage._refresh_structured_profile_locked(resource_id)

    @staticmethod
    def _media_public(media: Dict[str, Any]) -> Dict[str, Any]:
        return ResourceCatalogCoverage._media_public(media)

    def _binding_public(self, binding: Dict[str, Any]) -> Dict[str, Any]:
        return self._coverage._binding_public(binding)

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
        return self._queries.structured_search(
            tmdb_id, media_kind, season, episode, preferred_resolution, preferred_quality, limit
        )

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
        return self._queries.search(
            titles, season, episode, media_kind, preferred_resolution, preferred_quality, limit
        )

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
        return self._queries.list_resources(
            query=query,
            cloud_type=cloud_type,
            transfer_type=transfer_type,
            provider=provider,
            link_state=link_state,
            access_code=access_code,
            source_state=source_state,
            sort=sort,
            cursor=cursor,
            limit=limit,
        )

    def resource_detail(self, resource_id: str) -> Dict[str, Any]:
        return self._queries.resource_detail(resource_id)

    def media_bindings(self, resource_id: str) -> List[Dict[str, Any]]:
        return self._queries.media_bindings(resource_id)

    def media_options(self, query: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
        return self._queries.media_options(query, limit)

    @staticmethod
    def _encode_keyset_cursor(sort: str, value: Any, resource_id: str) -> str:
        return ResourceCatalogQueries._encode_keyset_cursor(sort, value, resource_id)

    @staticmethod
    def _decode_keyset_cursor(
        cursor: Optional[str], sort: str
    ) -> Tuple[Optional[Any], Optional[str]]:
        return ResourceCatalogQueries._decode_keyset_cursor(cursor, sort)

    def _resource_public(
        self,
        item: Dict[str, Any],
        *,
        include_origins: bool = False,
        origin_rows: Optional[Sequence[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        return self._queries._resource_public(
            item, include_origins=include_origins, origin_rows=origin_rows
        )

    def _origin_rows_for(self, resource_ids: Sequence[str]) -> Dict[str, List[Dict[str, Any]]]:
        return self._queries._origin_rows_for(resource_ids)

    def _origin_coverage_groups(self, origin_ids: Sequence[str]) -> Dict[str, List[Dict[str, Any]]]:
        return self._queries._origin_coverage_groups(origin_ids)

    def display_profiles_for(self, resource_ids: Sequence[str]) -> Dict[str, Dict[str, Any]]:
        return self._queries.display_profiles_for(resource_ids)

    def _display_profiles(
        self,
        item_rows: Sequence[Dict[str, Any]],
        origins_by_resource: Dict[str, List[Dict[str, Any]]],
    ) -> Dict[str, Dict[str, Any]]:
        return self._queries._display_profiles(item_rows, origins_by_resource)

    @staticmethod
    def _date_year(value: Optional[str]) -> Optional[int]:
        return ResourceCatalogQueries._date_year(value)

    def mark_origin_access_error(self, origin_id: str, detail: str) -> None:
        return self._validation.mark_origin_access_error(origin_id, detail)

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
        return self._validation.add_validation_event(
            resource_id,
            kind,
            result_code,
            previous_state=previous_state,
            new_state=new_state,
            detail=detail,
            origin_id=origin_id,
            job_id=job_id,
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
        return self._validation.mark_share_invalid(
            share_hash, code, detail, source=source, job_id=job_id
        )

    def mark_share_suspected(self, share_hash: str, code: str, detail: str) -> None:
        return self._validation.mark_share_suspected(share_hash, code, detail)

    def clear_share_suspicion(self, share_hash: str, detail: str) -> None:
        return self._validation.clear_share_suspicion(share_hash, detail)

    def restore_share(self, resource_id: str, detail: str, job_id: str) -> None:
        return self._validation.restore_share(resource_id, detail, job_id)

    def record_recheck(
        self,
        resource_id: str,
        result: str,
        detail: str,
        job_id: str,
        origin_id: Optional[str] = None,
    ) -> None:
        return self._validation.record_recheck(resource_id, result, detail, job_id, origin_id)

    def resources_for_check(
        self, resource_ids: Sequence[str], *, permanent_only: bool = False
    ) -> List[Dict[str, Any]]:
        return self._validation.resources_for_check(resource_ids, permanent_only=permanent_only)

    def query(
        self, provider: str, query: str, media_kind: str, season: int
    ) -> Optional[Dict[str, Any]]:
        return self._fetch.query(provider, query, media_kind, season)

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
        return self._fetch.schedule_fetch(
            provider,
            query,
            media_kind,
            season,
            priority=priority,
            reason=reason,
            task_id=task_id,
            force=force,
        )

    def has_active_fetch(
        self, provider: str, titles: Sequence[str], media_kind: str, season: int
    ) -> bool:
        return self._fetch.has_active_fetch(provider, titles, media_kind, season)

    def acquire_fetch(self, lease_seconds: int = 90) -> Optional[Dict[str, Any]]:
        return self._fetch.acquire_fetch(lease_seconds)

    def finish_fetch(
        self,
        job: Dict[str, Any],
        state: str,
        count: int = 0,
        error_code: Optional[str] = None,
        retry_after: Optional[int] = None,
    ) -> str:
        return self._fetch.finish_fetch(job, state, count, error_code, retry_after)

    def query_id_for_job(self, job: Dict[str, Any]) -> str:
        return self._fetch.query_id_for_job(job)

    def stats(self) -> Dict[str, Any]:
        return self._fetch.stats()

    def prewarm_state(self, titles: Sequence[str], media_kind: str, season: int) -> Dict[str, Any]:
        return self._fetch.prewarm_state(titles, media_kind, season)

    def prune(self) -> Dict[str, int]:
        return self._fetch.prune()
