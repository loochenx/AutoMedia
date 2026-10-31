"""Caller-owned transactions for durable identities and atomic index publication."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import sqlite3
from typing import Iterator, Sequence
from uuid import NAMESPACE_URL, uuid4, uuid5

from app.contracts.episode_identity import (
    EpisodeIdentityError, IndexEntry, NativeCoordinate, Resolution, ResolutionStatus, canonical_json, digest, resolution_leaf, utc_stamp,
)


def identity_id(kind: str, value: str) -> str:
    return str(uuid5(NAMESPACE_URL, f'mediaauto:episode-identity:{kind}:{value}'))


def coverage_complete(manifest: dict, members: set[int]) -> bool:
    sources = manifest.get('sources')
    if not isinstance(sources, list) or not sources:
        return False
    found = set()
    for source in sources:
        if not isinstance(source, dict):
            return False
        tmdb = source.get('tmdbId')
        expected, received = source.get('expectedSeasons'), source.get('receivedSeasons')
        if (type(tmdb) is not int or tmdb <= 0 or tmdb in found
                or not isinstance(expected, list) or not isinstance(received, list)
                or any(type(s) is not int or s < 1 for s in [*expected, *received])
                or not expected or len(set(expected)) != len(expected)
                or len(set(received)) != len(received) or set(expected) != set(received)
                or source.get('groupsComplete') is not True):
            return False
        expected_counts=source.get('expectedEpisodeCounts')
        received_counts=source.get('receivedEpisodeCounts')
        if (not isinstance(expected_counts,dict) or not isinstance(received_counts,dict)
                or set(expected_counts)!={str(n) for n in expected}
                or expected_counts!=received_counts
                or any(type(n) is not int or n<0 for n in expected_counts.values())):
            return False
        found.add(tmdb)
    return found == members


class EpisodeIdentityStore:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    @contextmanager
    def write(self) -> Iterator[None]:
        if not self.conn.in_transaction:
            raise RuntimeError('episode_identity_requires_caller_transaction')
        name = 'identity_' + uuid4().hex
        self.conn.execute(f'SAVEPOINT {name}')
        try:
            yield
        except BaseException:
            self.conn.execute(f'ROLLBACK TO SAVEPOINT {name}')
            self.conn.execute(f'RELEASE SAVEPOINT {name}')
            raise
        else:
            self.conn.execute(f'RELEASE SAVEPOINT {name}')

    def register_series(self, tmdb_id: int) -> str:
        if type(tmdb_id) is not int or tmdb_id <= 0:
            raise EpisodeIdentityError('primary_tmdb_invalid')
        with self.write():
            prior = self.conn.execute('SELECT series_id FROM episode_external_series WHERE tmdb_id=?', (tmdb_id,)).fetchone()
            if prior:
                return str(prior['series_id'])
            identifier = identity_id('series', str(tmdb_id))
            stamp = utc_stamp()
            self.conn.execute('INSERT INTO episode_series(id,primary_tmdb_id,created_at,updated_at) VALUES(?,?,?,?)',
                              (identifier, tmdb_id, stamp, stamp))
            self.conn.execute("INSERT INTO episode_external_series VALUES(?,?,'native',?)", (tmdb_id, identifier, stamp))
            return identifier

    def register_native(self, coordinate: NativeCoordinate, *, tmdb_episode_id: int | None = None) -> str:
        if (type(coordinate.season) is not int or coordinate.season < 0
                or type(coordinate.episode) is not int or coordinate.episode < 1
                or tmdb_episode_id is not None and (type(tmdb_episode_id) is not int or tmdb_episode_id < 1)):
            raise EpisodeIdentityError('native_coordinate_invalid')
        with self.write():
            series = self.register_series(coordinate.tmdb_id)
            prior = self.conn.execute('SELECT * FROM episode_external_alias WHERE tmdb_id=? AND season=? AND episode=?',
                                      (coordinate.tmdb_id, coordinate.season, coordinate.episode)).fetchone()
            if prior:
                if prior['state'] != 'active' or (tmdb_episode_id and prior['tmdb_episode_id'] not in (None, tmdb_episode_id)):
                    raise EpisodeIdentityError('native_coordinate_conflict')
                if tmdb_episode_id and prior['tmdb_episode_id'] is None:
                    self.conn.execute('UPDATE episode_external_alias SET tmdb_episode_id=?,updated_at=? WHERE tmdb_id=? AND season=? AND episode=?',
                                      (tmdb_episode_id, utc_stamp(), coordinate.tmdb_id, coordinate.season, coordinate.episode))
                return str(prior['episode_id'])
            if tmdb_episode_id is not None and self.conn.execute(
                "SELECT 1 FROM episode_external_alias WHERE tmdb_episode_id=? AND state='active'", (tmdb_episode_id,)
            ).fetchone():
                raise EpisodeIdentityError('provider_episode_requires_explicit_relink')
            identifier = identity_id('native', f'{coordinate.tmdb_id}:{coordinate.season}:{coordinate.episode}')
            stamp = utc_stamp()
            self.conn.execute('INSERT INTO episode_identity VALUES(?,?,?,?)',
                              (identifier, series, 'special' if coordinate.season == 0 else 'main', stamp))
            self.conn.execute("INSERT INTO episode_external_alias VALUES(?,?,?,?,?,'active','native',?)",
                              (coordinate.tmdb_id, coordinate.season, coordinate.episode, tmdb_episode_id, identifier, stamp))
            return identifier

    def publish(self, series_id: str, expected_revision: int, entries: Sequence[IndexEntry],
                *, manifest: dict, fetched_at: str) -> str:
        """A partial index may publish; only its explicitly complete schemes infer."""
        when = datetime.fromisoformat(fetched_at)
        now = datetime.now(timezone.utc)
        if when.tzinfo is None or when > now:
            raise EpisodeIdentityError('metadata_timestamp_invalid')
        if type(expected_revision) is not int or expected_revision < 0 or len(entries) > 100000:
            raise EpisodeIdentityError('index_revision_invalid')
        if not isinstance(manifest,dict):
            raise EpisodeIdentityError('metadata_manifest_invalid')
        raw = canonical_json(manifest)
        if len(raw.encode()) > 1048576:
            raise EpisodeIdentityError('metadata_manifest_oversize')
        with self.write():
            row = self.conn.execute('SELECT * FROM episode_series WHERE id=?', (series_id,)).fetchone()
            if row is None or row['revision'] != expected_revision:
                raise EpisodeIdentityError('index_revision_conflict')
            identities = {r['id']:r['kind'] for r in self.conn.execute('SELECT id,kind FROM episode_identity WHERE series_id=?', (series_id,))}
            for entry in entries:
                if (entry.scheme not in ('continuous', 'seasonal') or type(entry.season) is not int
                        or type(entry.episode) is not int or entry.season < 0 or entry.episode < 1
                        or entry.episode_id not in identities
                        or (entry.season == 0) != (identities[entry.episode_id] == 'special')
                        or entry.scheme == 'continuous' and entry.season not in (0,1)):
                    raise EpisodeIdentityError('index_entry_invalid')
            main_ids={eid for eid,kind in identities.items() if kind=='main'}
            for scheme in ('continuous','seasonal'):
                if manifest.get(scheme+'Complete') is True and {
                    e.episode_id for e in entries if e.scheme==scheme and e.season>0
                }!=main_ids:
                    raise EpisodeIdentityError('index_completeness_mismatch')
            identifier = str(uuid4()); stamp = utc_stamp()
            self.conn.execute("INSERT INTO episode_index_snapshot VALUES(?,?,?,?,?,'published',?)",
                              (identifier, series_id, expected_revision+1, raw, fetched_at, stamp))
            self.conn.executemany('INSERT INTO episode_index_entry VALUES(?,?,?,?,?)',
                                  [(identifier,e.scheme,e.season,e.episode,e.episode_id) for e in entries])
            self.conn.execute('UPDATE episode_series SET revision=revision+1,active_snapshot_id=?,updated_at=? WHERE id=? AND revision=?',
                              (identifier, stamp, series_id, expected_revision))
            return identifier

    def output(self, episode_id: str) -> NativeCoordinate | None:
        from .associations import canonical_episode
        episode_id=canonical_episode(self.conn,episode_id)
        rows = self.conn.execute("""SELECT a.tmdb_id,a.season,a.episode FROM episode_identity e
            JOIN episode_series s ON s.id=e.series_id JOIN episode_external_alias a ON a.episode_id=e.id
            WHERE e.id=? AND a.tmdb_id=s.primary_tmdb_id AND a.state='active'""", (episode_id,)).fetchall()
        return NativeCoordinate(**dict(rows[0])) if len(rows)==1 else None

    def bind_task(self, task_id: str, episode_id: str, snapshot_id: str) -> None:
        with self.write():
            task = self.conn.execute('SELECT * FROM pipeline_task WHERE id=?', (task_id,)).fetchone()
            output = self.output(episode_id)
            snapshot = self.conn.execute('SELECT series_id FROM episode_index_snapshot WHERE id=?', (snapshot_id,)).fetchone()
            alias = self.conn.execute("""SELECT a.episode_id,e.series_id FROM episode_external_alias a
                JOIN episode_identity e ON e.id=a.episode_id WHERE a.tmdb_id=? AND a.season=? AND a.episode=? AND a.state='active'""",
                (task['tmdb_id'],task['season'],task['episode'])).fetchone() if task else None
            if (not task or task['media_kind']!='tv' or output is None or not snapshot or not alias
                    or alias['episode_id']!=episode_id or alias['series_id']!=snapshot['series_id']):
                raise EpisodeIdentityError('task_episode_binding_invalid')
            values=(task_id,episode_id,snapshot_id,output.tmdb_id,output.season,output.episode)
            prior=self.conn.execute('SELECT * FROM episode_task_binding WHERE task_id=?',(task_id,)).fetchone()
            if prior and tuple(prior)[:6]!=values:
                raise EpisodeIdentityError('task_episode_binding_frozen')
            if not prior:
                self.conn.execute('INSERT INTO episode_task_binding VALUES(?,?,?,?,?,?,?)',(*values,utc_stamp()))

    def execution_enabled(self) -> bool:
        row=self.conn.execute('SELECT protocol,execution_enabled FROM episode_identity_runtime WHERE singleton=1').fetchone()
        return bool(row and row['protocol']==1 and row['execution_enabled']==1)

    def record_event(self, series_id: str, kind: str, detail: dict) -> None:
        with self.write():
            self.conn.execute('INSERT INTO episode_identity_event VALUES(?,?,?,?,?)',
                              (str(uuid4()),series_id,kind,canonical_json(detail),utc_stamp()))


    def record_resolution(self, resolution: Resolution, *, confirmed_by: str = 'resolver') -> None:
        if confirmed_by not in ('resolver','user','file') or (resolution.claim.mode!='auto' and confirmed_by=='resolver'):
            raise EpisodeIdentityError('source_mode_confirmation_required')
        if len(resolution.claim.episodes)>1000:
            raise EpisodeIdentityError('episode_resolution_page_limit')
        with self.write():
            for number in resolution.claim.episodes:
                leaf=resolution_leaf(resolution,number)
                raw=canonical_json(leaf.payload())
                if leaf.snapshot_id is None or len(raw.encode())>1048576:
                    raise EpisodeIdentityError('episode_proof_invalid')
                if leaf.claim.declaration_id is not None:
                    from .source_store import EpisodeSourceStore
                    EpisodeSourceStore(self.conn).validate(leaf.claim)
                    self.conn.execute('''INSERT INTO episode_statement_resolution VALUES(?,?,?,?,?,?,?,?)
                        ON CONFLICT(statement_id,claim_episode) DO UPDATE SET snapshot_id=excluded.snapshot_id,state=excluded.state,
                        confirmed_by=excluded.confirmed_by,proof_json=excluded.proof_json,proof_sha256=excluded.proof_sha256,updated_at=excluded.updated_at''',
                        (leaf.claim.declaration_id,number,leaf.snapshot_id,leaf.status.value,confirmed_by,raw,digest(leaf.payload()),utc_stamp()))
                    self.conn.execute('DELETE FROM episode_statement_target WHERE statement_id=? AND claim_episode=?',
                                      (leaf.claim.declaration_id,number))
                    if leaf.status==ResolutionStatus.RESOLVED and len(leaf.targets)==1:
                        self.conn.execute('INSERT INTO episode_statement_target VALUES(?,?,?)',
                                          (leaf.claim.declaration_id,number,leaf.targets[0]))
                    continue
                self.conn.execute("""INSERT INTO episode_source_resolution
                    (origin_id,series_id,claim_season,claim_episode,snapshot_id,source_sha256,confirmed_by,proof_json,proof_sha256,state,updated_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(origin_id,series_id,claim_season,claim_episode) DO UPDATE SET
                    snapshot_id=excluded.snapshot_id,source_sha256=excluded.source_sha256,confirmed_by=excluded.confirmed_by,
                    proof_json=excluded.proof_json,proof_sha256=excluded.proof_sha256,state=excluded.state,updated_at=excluded.updated_at""",
                    (leaf.claim.origin_id,leaf.claim.series_id,leaf.claim.season if leaf.claim.season is not None else -1,
                     number,leaf.snapshot_id,leaf.claim.source_sha256,confirmed_by,raw,digest(leaf.payload()),leaf.status.value,utc_stamp()))
