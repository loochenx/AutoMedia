"""Local asset observations, distinct from delivery and playback success."""

from collections import Counter
from dataclasses import asdict, dataclass, field
from typing import Any, Literal


InventoryBlockReason = Literal[
    "not_configured", "binding_unavailable", "scan_required", "scan_in_progress",
    "scan_stale", "scan_review", "scan_changed", "identity_backfill_pending",
]


@dataclass(frozen=True, slots=True)
class MediaIdentity:
    kind: Literal["movie", "tv"]
    tmdb_id: int
    season: int | None = None
    episode: int | None = None

    def __post_init__(self) -> None:
        if self.tmdb_id <= 0 or self.kind not in {"movie", "tv"}:
            raise ValueError("invalid_media_identity")
        if self.kind == "movie" and (self.season is not None or self.episode is not None):
            raise ValueError("movie_has_episode")
        if self.kind == "tv" and (
            self.season is None or self.season < 0 or self.episode is None or self.episode < 1
        ):
            raise ValueError("invalid_episode_identity")


@dataclass(frozen=True, slots=True)
class ExpectedAsset:
    identity: MediaIdentity
    sha256: str


@dataclass(frozen=True, slots=True)
class AssetObservation:
    path: str
    sha256: str
    size: int
    mtime_ns: int
    status: str
    ownership: str
    identity: MediaIdentity | None
    identity_source: str
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class FilesystemInventory:
    root: str
    started_at: str
    finished_at: str
    complete: bool
    nfo_count: int
    assets: list[AssetObservation]
    issues: list[dict[str, str]]

    def summary(self) -> dict[str, Any]:
        return {
            "mode": "filesystem", "automation_enabled": False,
            "complete": self.complete, "strm_count": len(self.assets),
            "nfo_count": self.nfo_count,
            "identified_count": sum(asset.identity is not None for asset in self.assets),
            "status_counts": dict(Counter(asset.status for asset in self.assets)),
            "issue_count": len(self.issues),
        }

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), **self.summary()}
