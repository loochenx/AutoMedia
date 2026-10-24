"""Resource link-check job with explicit storage and I/O capabilities."""

from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from app.resource_catalog import ResourceCatalog
from app.services.pansou import PansouSearchError

from .constants import _json
from .store import JobStore


LinkChecker = Callable[[Sequence[dict[str, Any]]], Awaitable[dict[str, dict[str, Any]]]]


class ResourceLinkCheckJob:
    def __init__(
        self, store: JobStore, resources: ResourceCatalog, check_links: LinkChecker,
        checkpoint: Callable[[str], None], defer: Callable[[dict[str, Any], PansouSearchError], None],
    ):
        if store.conn is not resources.conn:
            raise ValueError("link_check_connection_mismatch")
        self.conn = store.conn
        self.store = store
        self.resources = resources
        self.check_links = check_links
        self.checkpoint = checkpoint
        self.defer = defer

    async def execute(self, job: dict[str, Any]) -> None:
        metadata = _json(job["metadata_json"])
        resource_ids = list(metadata.get("resourceIds") or [])
        targets = self.resources.resources_for_check(resource_ids)
        unique = {
            target["health_url_hash"]: target
            for target in targets if target.get("origin_id")
        }
        ordered = list(unique.values())
        if metadata.get("force") and ordered:
            marks = ",".join("?" for _ in ordered)
            with self.conn:
                self.conn.execute(
                    f"""DELETE FROM resource_link_health
                        WHERE url_hash IN ({marks})""",
                    [target["health_url_hash"] for target in ordered],
                )
        total = len(ordered)
        self.store.progress(
            job["id"], "link_check", "准备检测资源链接", 0, total,
            indeterminate=False,
        )
        try:
            for offset in range(0, total, 100):
                self.checkpoint(job["id"])
                chunk = ordered[offset:offset + 100]
                await self.check_links([
                    {
                        "url": target["share_url"],
                        "_access_code": target.get("access_code"),
                        "url_hash": target["health_url_hash"],
                    }
                    for target in chunk
                ])
                current = min(offset + len(chunk), total)
                self.store.progress(
                    job["id"], "link_check",
                    f"已检测 {current}/{total} 个链接",
                    current, total, indeterminate=False,
                )
        except PansouSearchError as exc:
            self.defer(job, exc)
        seen_resources = set()
        for target in ordered:
            resource_id = target["resource_id"]
            if resource_id in seen_resources:
                continue
            seen_resources.add(resource_id)
            self.resources.add_validation_event(
                resource_id, "pansou_check", "completed",
                detail="PanSou 链接检测完成", job_id=job["id"],
            )
            self.store.relate(
                job["id"], "resource_item", resource_id, "related", "资源链接"
            )
