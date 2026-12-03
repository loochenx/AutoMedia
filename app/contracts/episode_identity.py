"""Identity values are independent of runtime configuration and credentials."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from uuid import NAMESPACE_URL, uuid4, uuid5
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from enum import StrEnum
import hashlib
import json
from typing import Literal

Scheme = Literal['continuous', 'seasonal']
NumberingMode = Literal['auto', 'native', 'continuous', 'seasonal']


class ResolutionStatus(StrEnum):
    RESOLVED = 'resolved'
    AMBIGUOUS = 'ambiguous'
    INCOMPLETE = 'metadata_incomplete'
    CONFLICT = 'conflict'
    EXCLUDED = 'excluded'


class EpisodeIdentityError(ValueError):
    pass


def canonical_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def digest(value: object) -> str:
    return hashlib.sha256(canonical_json(value).encode()).hexdigest()


_replay_time: ContextVar[datetime | None] = ContextVar("episode_migration_time", default=None)


@contextmanager
def migration_time(stamp: str):
    """Use the recorded cutover time when the NAS verifies an independent replay."""
    instant = datetime.fromisoformat(stamp)
    if instant.tzinfo is None:
        raise ValueError("episode_migration_time_missing_timezone")
    token = _replay_time.set(instant)
    try:
        yield
    finally:
        _replay_time.reset(token)


def episode_now() -> datetime:
    return _replay_time.get() or datetime.now(timezone.utc)


def publication_id(kind: str, key: tuple) -> str:
    instant = _replay_time.get()
    if instant is None:
        return str(uuid4())
    return str(uuid5(NAMESPACE_URL, canonical_json(["automedia-v117", kind, key, instant.isoformat()])))


def utc_stamp() -> str:
    return episode_now().isoformat()


@dataclass(frozen=True)
class NativeCoordinate:
    tmdb_id: int
    season: int
    episode: int


@dataclass(frozen=True)
class ExpectedEpisodeTarget:
    declared_episode: int
    episode_id: str
    output: NativeCoordinate


@dataclass(frozen=True)
class IndexEntry:
    scheme: Scheme
    season: int
    episode: int
    episode_id: str


@dataclass(frozen=True)
class SourceClaim:
    series_id: str
    origin_id: str
    source_sha256: str
    episodes: tuple[int, ...]
    season: int | None = None
    mode: NumberingMode = 'auto'
    excluded: bool = False
    source_tmdb_id: int | None = None
    variant_id: str | None = None
    declaration_id: str | None = None

    def __post_init__(self) -> None:
        if (not self.series_id or not self.origin_id or len(self.source_sha256) != 64
                or any(c not in '0123456789abcdef' for c in self.source_sha256)
                or self.mode not in ('auto', 'native', 'continuous', 'seasonal')
                or self.variant_id is not None and (not isinstance(self.variant_id,str) or not self.variant_id
                    or len(self.variant_id)>300 or self.mode not in ('continuous','seasonal'))
                or type(self.excluded) is not bool
                or self.declaration_id is not None and (not isinstance(self.declaration_id,str) or len(self.declaration_id)!=36)
                or self.source_tmdb_id is not None and (type(self.source_tmdb_id) is not int or self.source_tmdb_id<1 or self.mode!='native')
                or self.season is not None and (type(self.season) is not int or self.season < 0)
                or not self.episodes or len(self.episodes) > 100000
                or len(set(self.episodes)) != len(self.episodes)
                or any(type(n) is not int or n <= 0 for n in self.episodes)):
            raise EpisodeIdentityError('episode_claim_invalid')


@dataclass(frozen=True)
class CoordinateQuery:
    series_id: str
    episodes: tuple[int,...]
    season: int | None = None
    mode: NumberingMode = 'auto'
    source_tmdb_id: int | None = None
    variant_id: str | None = None

    def __post_init__(self) -> None:
        if (not self.series_id or self.mode not in ('auto','native','continuous','seasonal')
                or self.season is not None and (type(self.season) is not int or self.season<0)
                or not self.episodes or len(self.episodes)>100000 or len(set(self.episodes))!=len(self.episodes)
                or any(type(n) is not int or n<1 for n in self.episodes)
                or self.source_tmdb_id is not None and (type(self.source_tmdb_id) is not int or self.source_tmdb_id<1 or self.mode!='native')
                or self.variant_id is not None and (not isinstance(self.variant_id,str) or not self.variant_id
                    or len(self.variant_id)>300 or self.mode not in ('continuous','seasonal'))):
            raise EpisodeIdentityError('episode_coordinate_query_invalid')


@dataclass(frozen=True)
class EpisodeMatch:
    declared_episode: int
    episode_ids: tuple[str, ...]
    output: NativeCoordinate | None
    reason: str | None = None
    status: ResolutionStatus | None = None


@dataclass(frozen=True)
class CoordinateResolution:
    query: CoordinateQuery
    status: ResolutionStatus
    reason: str
    snapshot_id: str | None
    revision: int
    matches: tuple[EpisodeMatch,...]
    dependency_sha256: str


@dataclass(frozen=True)
class Resolution:
    claim: SourceClaim
    status: ResolutionStatus
    reason: str
    snapshot_id: str | None
    revision: int
    matches: tuple[EpisodeMatch, ...]
    dependency_sha256: str

    @property
    def targets(self) -> tuple[str, ...]:
        return tuple(sorted({m.episode_ids[0] for m in self.matches
                             if len(m.episode_ids) == 1 and m.output is not None and m.reason is None}))

    def payload(self) -> dict:
        return asdict(self)


def resolution_dependency(claim: SourceClaim, status: ResolutionStatus, reason: str,
                          matches: tuple[EpisodeMatch,...]) -> str:
    # Preserve the first protocol's proof for unaffected coordinates.
    projected = [{k:v for k,v in asdict(m).items() if k not in ('reason','status') or v is not None} for m in matches]
    source = {k:v for k,v in asdict(claim).items() if k not in ('variant_id','declaration_id') or v is not None}
    return digest({'claim':source,'status':status.value,'reason':reason,
                   'matches':projected})


def _leaf_status(matches: tuple[EpisodeMatch,...],status: ResolutionStatus,reason: str) -> tuple[ResolutionStatus,str]:
    if len(matches)>1:raise EpisodeIdentityError('episode_number_resolved_twice')
    if matches:
        match=matches[0]
        if match.reason:status,reason=match.status or ResolutionStatus.INCOMPLETE,match.reason
        elif len(match.episode_ids)>1:status,reason=ResolutionStatus.AMBIGUOUS,'multiple_episode_identities'
        elif not match.episode_ids:status,reason=ResolutionStatus.CONFLICT,'episode_not_indexed'
        elif match.output is None:status,reason=ResolutionStatus.CONFLICT,'native_output_coordinate_missing'
        else:status,reason=ResolutionStatus.RESOLVED,'resolved'
    return status,reason


def coordinate_leaf(resolution: CoordinateResolution,number: int) -> CoordinateResolution:
    if number not in resolution.query.episodes:raise EpisodeIdentityError('episode_claim_not_present')
    matches=tuple(m for m in resolution.matches if m.declared_episode==number)
    status,reason=_leaf_status(matches,resolution.status,resolution.reason)
    query=replace(resolution.query,episodes=(number,))
    return CoordinateResolution(query,status,reason,resolution.snapshot_id,resolution.revision,matches,
        digest([asdict(query),status.value,reason,[asdict(m) for m in matches]]))


def resolution_leaf(resolution: Resolution, number: int) -> Resolution:
    if number not in resolution.claim.episodes:
        raise EpisodeIdentityError('episode_claim_not_present')
    matches=tuple(m for m in resolution.matches if m.declared_episode==number)
    status,reason=_leaf_status(matches,resolution.status,resolution.reason)
    claim=replace(resolution.claim,episodes=(number,))
    return Resolution(claim,status,reason,resolution.snapshot_id,resolution.revision,matches,
                      resolution_dependency(claim,status,reason,matches))
