"""Access-code-specific link health with a caller-supplied checker."""

from collections.abc import Callable, Sequence
from datetime import timedelta
from typing import Any

from app.domain import resource_url_hash, resource_url_with_access, transfer_type_for_url
from app.pipeline_store import PipelineStore, iso, parse_iso, utcnow
from app.services.pansou import PansouSearchEngine, PansouSearchError


class LinkHealthService:
    def __init__(self, store: PipelineStore, get_checker: Callable[[], PansouSearchEngine | None]):
        self.store = store
        self.get_checker = get_checker

    async def check_links(
        self, candidates: Sequence[dict[str, Any]], *, force: bool = False,
    ) -> dict[str, dict[str, Any]]:
        """Check uncached links once and persist only compact per-link state.

        ``force`` ignores a live cache entry.  Corroborating a 115 failure has
        to ask PanSou again: the cached verdict is usually the ``ok`` that let
        this transfer be submitted seconds earlier, and reading it back would
        only make 115 agree with itself.
        """
        now = utcnow()
        prepared = [
            (
                item,
                resource_url_with_access(item["url"], item.get("_access_code")),
            )
            for item in candidates
            if (item.get("transfer_type") or transfer_type_for_url(item.get("url") or "")) == "share"
        ]
        if not prepared:
            return {}
        check_urls = [checked_url for _, checked_url in prepared]
        cached = self.store.link_health_for(check_urls)
        due = []
        for item, checked_url in prepared:
            current = cached.get(resource_url_hash(checked_url))
            expires = parse_iso(current.get("expires_at")) if current else None
            if not force and current and (expires is None or expires > now):
                continue
            due.append(item)
        if due:
            engine = self.get_checker()
            if not engine:
                raise PansouSearchError("盘搜地址未配置")
            records = []
            # PanSou echoes the URL without its password. Keep each URL unique
            # within a batch so responses cannot cross-contaminate access codes.
            batches: list[dict[str, tuple[str, dict[str, str]]]] = []
            seen = set()
            for item in due:
                checked_url = resource_url_with_access(item["url"], item.get("_access_code"))
                if checked_url in seen:
                    continue
                seen.add(checked_url)
                request = engine.split_share_link(checked_url)
                batch = next((batch for batch in batches if request["url"] not in batch), None)
                if batch is None:
                    batch = {}
                    batches.append(batch)
                batch[request["url"]] = (checked_url, request)
            for batch in batches:
                raw = await engine.check_links([request for _, request in batch.values()])
                by_url = {check.url: check for check in raw}
                for url, (checked_url, _) in batch.items():
                    check = by_url.get(url)
                    records.append({
                        "url": checked_url, "state": check.state if check else "uncertain",
                        "summary": check.summary if check else "未返回该链接的检测结果",
                        "checked_at": check.checked_at if check else iso(now),
                        "expires_at": check.expires_at if check else iso(now + timedelta(minutes=30)),
                        "cache_hit": check.cache_hit if check else False,
                    })
            self.store.cache_link_health(records)
            cached = self.store.link_health_for(check_urls)
        return cached
