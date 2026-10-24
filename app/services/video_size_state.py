"""Small database state for opt-in size maintenance, never media or provider I/O."""

import sqlite3
from datetime import datetime, timedelta

from app.pipeline_store import iso, utcnow
from app.services.filesystem_catalog.store import CatalogStore
from app.services.video_size_publication import SizeGeneration


class VideoSizeState:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def _transaction(self) -> None:
        if not self.conn.in_transaction:
            raise RuntimeError("size_state_transaction_required")

    def policy(self, root_id: str) -> dict:
        CatalogStore(self.conn).root(root_id)
        row = self.conn.execute("SELECT * FROM video_size_schedule WHERE root_id = ?", (root_id,)).fetchone()
        return dict(row) if row else {"root_id": root_id, "enabled": 0, "auto_publish": 0,
                                    "next_check_at": None, "last_checked_at": None,
                                    "verified_generation": None, "last_error": None}

    def configure(self, root_id: str, enabled: bool, auto_publish: bool) -> None:
        self._transaction()
        CatalogStore(self.conn).root(root_id)
        self.conn.execute("""INSERT INTO video_size_schedule
            (root_id, enabled, auto_publish, next_check_at, updated_at) VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(root_id) DO UPDATE SET enabled=excluded.enabled,
            auto_publish=excluded.auto_publish, next_check_at=excluded.next_check_at,
            updated_at=excluded.updated_at""",
                          (root_id, int(enabled), int(auto_publish), iso() if enabled else None, iso()))

    def due(self, now: datetime) -> list[str]:
        return [row[0] for row in self.conn.execute("""SELECT s.root_id FROM video_size_schedule s
            JOIN asset_root r ON r.id=s.root_id WHERE s.enabled=1 AND r.health='healthy'
            AND (s.next_check_at IS NULL OR s.next_check_at <= ?)""", (iso(now),))]

    def scheduled(self, root_id: str, now: datetime) -> None:
        self._transaction()
        self.conn.execute("UPDATE video_size_schedule SET next_check_at=?, updated_at=? WHERE root_id=?",
                          (iso(now + timedelta(minutes=15)), iso(now), root_id))

    def checked(self, root_id: str, *, error: str | None = None,
                generation: str | None = None) -> None:
        self._transaction()
        self.conn.execute("""UPDATE video_size_schedule SET last_checked_at=?, last_error=?,
            verified_generation=COALESCE(?,verified_generation),updated_at=? WHERE root_id=?""",
                          (iso(), error, generation, iso(), root_id))

    def publication(self, *, job_id: str | None = None, generation: str | None = None) -> dict | None:
        if (job_id is None) == (generation is None):
            raise ValueError("size_publication_key_required")
        column, value = ("job_id", job_id) if job_id is not None else ("generation", generation)
        row = self.conn.execute(f"SELECT * FROM video_size_publication WHERE {column}=?", (value,)).fetchone()
        return dict(row) if row else None

    def latest(self, root_id: str) -> dict | None:
        row = self.conn.execute("""SELECT * FROM video_size_publication WHERE root_id=?
            ORDER BY created_at DESC, generation DESC LIMIT 1""", (root_id,)).fetchone()
        return dict(row) if row else None

    def pending(self, root_id: str) -> dict | None:
        row = self.conn.execute("""SELECT * FROM video_size_publication WHERE root_id=?
            AND state IN ('prepared','switched')""", (root_id,)).fetchone()
        return dict(row) if row else None

    def prepared(self, root_id: str, job_id: str, revision: SizeGeneration, report: dict,
                 base_pointer: str | None, *, publish: bool) -> None:
        self._transaction()
        self.conn.execute("""INSERT INTO video_size_publication
            (generation,root_id,job_id,state,bundle_sha256,pointer_sha256,base_pointer_sha256,
             observed_at,expires_at,scope_count,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                          (revision.generation, root_id, job_id, 'prepared' if publish else 'verified',
                           revision.bundle_sha256, revision.pointer_sha256, base_pointer,
                           report['observed_at'], report['expires_at'], len(report['entries']), iso()))

    def mark(self, generation: str, state: str, *, error: str | None = None) -> None:
        self._transaction()
        row = self.publication(generation=generation)
        if row is None:
            raise ValueError("size_publication_missing")
        allowed = {'prepared': {'switched', 'failed'}, 'switched': {'confirmed', 'failed'},
                   'confirmed': {'superseded'}, 'verified': {'failed'},
                   'failed': set(), 'superseded': set()}
        if state != row['state'] and state not in allowed[row['state']]:
            raise ValueError("size_publication_state_conflict")
        if state == 'confirmed':
            self.conn.execute("""UPDATE video_size_publication SET state='superseded'
                WHERE root_id=? AND state='confirmed' AND generation!=?""", (row['root_id'], generation))
        self.conn.execute("""UPDATE video_size_publication SET state=?,last_error=?,
            switched_at=CASE WHEN ?='switched' THEN COALESCE(switched_at,?) ELSE switched_at END,
            confirmed_at=CASE WHEN ?='confirmed' THEN COALESCE(confirmed_at,?) ELSE confirmed_at END
            WHERE generation=?""", (state, error, state, iso(), state, iso(), generation))

    def revision(self, row: dict) -> SizeGeneration:
        return SizeGeneration(row['generation'], row['bundle_sha256'], row['pointer_sha256'])

    def acknowledgements_expired(self, row: dict, *, now: datetime | None = None) -> bool:
        if row['switched_at'] is None:
            return False
        return ((now or utcnow()) - datetime.fromisoformat(row['switched_at'])).total_seconds() > 1800
