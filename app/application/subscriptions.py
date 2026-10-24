"""Subscription rules shared by native and player transaction owners."""

import uuid
from dataclasses import dataclass, replace
from typing import Any, Protocol

from app.contracts.media import tmdb_poster_path
from app.contracts.subscriptions import SubscriptionCommand


class SubscriptionValidationError(ValueError):
    """An invalid subscription preference, without transport status codes."""


class SubscriptionAlreadyExists(ValueError):
    """The requested active subscription already exists."""


class SubscriptionNotFound(ValueError):
    """The requested active or archived subscription does not exist."""


def validate_preferences(resolution: str | None, quality: str | None) -> None:
    if resolution not in {None, "", "4K", "1080p", "720p"}:
        raise SubscriptionValidationError("不支持的分辨率偏好")
    if quality:
        allowed = {"Dolby Vision", "HDR", "HEVC", "AVC", "SDR"}
        requested = {
            part.strip() for part in quality.replace("，", ",").split(",") if part.strip()
        }
        if not requested <= allowed:
            raise SubscriptionValidationError("不支持的质量偏好")


class SubscriptionRepository(Protocol):
    def fetch_all(self, include_archived: bool = False) -> list[dict[str, Any]]: ...

    def add(self, sub: dict[str, Any]) -> dict[str, Any]: ...

    def delete(self, id: str) -> None: ...

    def restore(self, id: str) -> bool: ...


class ResourceClassifier(Protocol):
    def __call__(self, subscription: dict[str, Any]) -> int: ...


class ReconcileScheduler(Protocol):
    def __call__(
        self, subscription_id: str, source: str, *,
        prewarm_after_reconcile: bool,
    ) -> dict[str, Any]: ...


@dataclass(frozen=True, slots=True)
class SubscriptionResult:
    subscription: dict[str, Any]
    restored: bool
    job_id: str


class SubscriptionApplicationService:
    def __init__(
        self, repository: SubscriptionRepository,
        classify: ResourceClassifier, enqueue: ReconcileScheduler,
    ):
        self.repository = repository
        self.classify = classify
        self.enqueue = enqueue

    def create(self, command: SubscriptionCommand) -> SubscriptionResult:
        if command.kind not in {"movie", "tv"} or command.tmdb_id <= 0:
            raise SubscriptionValidationError("媒体身份无效")
        if command.kind == "movie":
            command = replace(command, season=None)
        elif command.season is not None and (type(command.season) is not int or command.season < 0):
            raise SubscriptionValidationError("季号无效")
        validate_preferences(command.resolution, command.quality)
        if any(
            int(item["tmdb_id"]) == command.tmdb_id
            and item["kind"] == command.kind
            and (command.kind == "movie" or item.get("season") == command.season)
            for item in self.repository.fetch_all()
        ):
            raise SubscriptionAlreadyExists("该媒体已在订阅列表中")
        subscription: dict[str, Any] = {
            "id": str(uuid.uuid4()), "title": command.title,
            "original_title": command.original_title,
            "tmdb_id": command.tmdb_id, "season": command.season, "kind": command.kind,
            "category": command.category or ("电影" if command.kind == "movie" else "剧集"),
            "aliases": command.aliases,
            "poster_path": tmdb_poster_path(command.poster_path),
            "release_date": command.release_date, "first_air_date": command.first_air_date,
            "start_episode": max(1, command.start_episode), "enabled": True,
            "resolution": command.resolution, "quality": command.quality,
        }
        saved = self.repository.add(subscription)
        subscription["id"] = saved["id"]
        # Classification is catalog-only; provider calls remain queued work.
        self.classify(subscription)
        job = self.enqueue(
            subscription["id"], "subscription",
            prewarm_after_reconcile=True,
        )
        return SubscriptionResult(subscription, bool(saved["restored"]), job["jobId"])

    def archive(self, subscription_id: str) -> None:
        if not any(item["id"] == subscription_id for item in self.repository.fetch_all(True)):
            raise SubscriptionNotFound("订阅不存在")
        self.repository.delete(subscription_id)

    def restore(self, subscription_id: str) -> str:
        try:
            restored = self.repository.restore(subscription_id)
        except Exception as exc:
            if "UNIQUE constraint failed" in str(exc):
                raise SubscriptionAlreadyExists("已有相同的活跃订阅") from exc
            raise
        if not restored:
            raise SubscriptionNotFound("归档订阅不存在")
        job = self.enqueue(
            subscription_id, "subscription",
            prewarm_after_reconcile=True,
        )
        return str(job["jobId"])
