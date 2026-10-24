"""Minimal enqueue capabilities exposed to pipeline services."""

from dataclasses import dataclass
from typing import Callable


@dataclass(frozen=True)
class PipelineJobs:
    enqueue_metadata_scrape: Callable[..., dict]
    enqueue_share_scan: Callable[[str, str, str], dict]
    enqueue_season_alias_probe: Callable[[str, str], dict]
