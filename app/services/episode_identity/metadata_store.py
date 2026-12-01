"""CAS observation cache; publishing it does not approve or modify an identity."""
from __future__ import annotations

from dataclasses import asdict
from collections import defaultdict
from datetime import datetime, timezone
import sqlite3
from uuid import uuid4

from pydantic import TypeAdapter, ValidationError

from app.contracts.episode_identity import EpisodeIdentityError, canonical_json, digest, utc_stamp
from app.contracts.episode_metadata import ProviderEpisode, ProviderSnapshot
from .store import EpisodeIdentityStore

_ADAPTER = TypeAdapter(ProviderSnapshot)
MAX_OBSERVATION_BYTES = 4 * 1024 * 1024


def decode_observation(raw: str) -> ProviderSnapshot:
    if len(raw.encode()) > MAX_OBSERVATION_BYTES:
        raise EpisodeIdentityError('metadata_observation_oversized')
    try:
        value = _ADAPTER.validate_json(raw,strict=True)
        when = datetime.fromisoformat(value.fetched_at)
        if when.tzinfo is None or when > datetime.now(timezone.utc) or value.tmdb_id < 1:
            raise ValueError
        for season in value.seasons:
            if season.season < 0 or season.expected_count is not None and season.expected_count < 0:
                raise ValueError
        episodes = [e for s in value.seasons for e in s.episodes]
        episodes.extend(e for g in value.groups for s in g.segments for e in s.episodes)
        if (len(episodes)>100000 or len(value.seasons)>300 or len(value.groups)>100
                or any(e.native.tmdb_id!=value.tmdb_id or e.native.season<0 or e.native.episode<1
                       or e.provider_id is not None and e.provider_id<1 for e in episodes)
                or canonical_json(asdict(value)) != raw):
            raise ValueError
        return value
    except (ValidationError,ValueError,TypeError,RecursionError):
        raise EpisodeIdentityError('metadata_observation_invalid') from None


class EpisodeMetadataStore:
    def __init__(self, conn: sqlite3.Connection):
        self.conn=conn

    def save(self, value: ProviderSnapshot, *, expected_revision: int) -> str:
        raw=canonical_json(asdict(value))
        value=decode_observation(raw)
        with EpisodeIdentityStore(self.conn).write():
            head=self.conn.execute('SELECT revision FROM episode_provider_head WHERE tmdb_id=?',(value.tmdb_id,)).fetchone()
            current=head['revision'] if head else 0
            if type(expected_revision) is not int or expected_revision!=current:
                raise EpisodeIdentityError('metadata_observation_revision_conflict')
            identifier=str(uuid4())
            self.conn.execute('INSERT INTO episode_provider_snapshot VALUES(?,?,?,?,?,?,?,?)',
                              (identifier,value.tmdb_id,current+1,raw,digest(asdict(value)),int(value.complete),value.fetched_at,utc_stamp()))
            self.conn.execute('''INSERT INTO episode_provider_head VALUES(?,?,?) ON CONFLICT(tmdb_id)
                DO UPDATE SET revision=excluded.revision,snapshot_id=excluded.snapshot_id''',
                              (value.tmdb_id,current+1,identifier))
            observed: dict[tuple[int,int],list[ProviderEpisode]] = defaultdict(list)
            for season in value.seasons:
                for episode in season.episodes:
                    if episode.native.season == season.season:
                        observed[season.season,episode.native.episode].append(episode)
            facts = []
            for (season_number,number),episodes in observed.items():
                episode = episodes[0]
                unique = len(episodes) == 1
                facts.append((identifier,value.tmdb_id,season_number,number,episode.provider_id if unique else None,
                              episode.title if unique else None,episode.air_date if unique else None,
                              'observed' if unique else 'conflict'))
            self.conn.executemany('INSERT INTO episode_provider_episode VALUES(?,?,?,?,?,?,?,?)',facts)
            return identifier

    def current(self, tmdb_id: int) -> tuple[int, ProviderSnapshot] | None:
        if not self.conn.in_transaction:
            raise RuntimeError('metadata_observation_requires_read_snapshot')
        row=self.conn.execute('''SELECT s.* FROM episode_provider_head h JOIN episode_provider_snapshot s
            ON s.id=h.snapshot_id AND s.tmdb_id=h.tmdb_id AND s.revision=h.revision WHERE h.tmdb_id=?''',(tmdb_id,)).fetchone()
        if row is None:
            return None
        value=decode_observation(row['observation_json'])
        if value.tmdb_id!=tmdb_id or digest(asdict(value))!=row['observation_sha256'] or int(value.complete)!=row['complete']:
            raise EpisodeIdentityError('metadata_observation_integrity_conflict')
        return row['revision'],value
