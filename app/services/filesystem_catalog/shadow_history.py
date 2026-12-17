"""Compare trusted delivery journal coverage with already-published full scan evidence.

No scan or job is queued, no media file is opened, and nothing is republished.
The resulting counts are STRM observation counts, not an estimate of all I/O.
"""

from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
import json
from pathlib import Path, PurePosixPath
import re
import sqlite3


_SHA = re.compile(r"[a-f0-9]{64}")


@dataclass(frozen=True, slots=True)
class DeliveryChange:
    path: str
    prepared: int
    committed: int
    sha256: str


def delivery_window(
    start: int, end: int, intents: list[DeliveryChange], *, maintenance_changed: bool,
) -> tuple[dict[str, str], str | None]:
    """Conservatively admit only a fully-accounted sequence of committed STRM writes."""
    if start < 0 or end <= start or end - start > 256 or maintenance_changed:
        return {}, "unsupported_generation_window"
    seqs: set[int] = set()
    latest: dict[str, tuple[int, str]] = {}
    # Only the journal's bounded relative STRM paths may stand for observed changes.
    paths: set[str] = set()
    for intent in intents:
        raw = intent.path
        path = PurePosixPath(raw)
        paths.add(raw)
        if (len(paths) > 128 or path.is_absolute() or str(path) != raw or ".." in path.parts or "\x00" in raw
                or len(path.parts) > 64 or path.suffix.lower() != ".strm"):
            return {}, "unbounded_shadow_scope"
    for i in intents:
        if (not start < i.prepared < i.committed <= end
                or i.prepared in seqs or i.committed in seqs or not _SHA.fullmatch(i.sha256)):
            return {}, "delivery_sequence_unproven"
        seqs.update((i.prepared, i.committed))
        if i.path not in latest or i.committed > latest[i.path][0]:
            latest[i.path] = (i.committed, i.sha256)
    if seqs != set(range(start + 1, end + 1)):
        return {}, "delivery_sequence_unproven"
    return {path: value[1] for path, value in latest.items()}, None


def _duration_ms(start: str, end: str) -> int | None:
    try:
        return max(0, round((datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds() * 1000))
    except (ValueError, TypeError):
        return None


def audit_published_history(
    conn: sqlite3.Connection, root_id: str, *, expected_scan_id: str | None = None,
) -> dict:
    """Requires a dedicated read-only SQLite connection, reads one consistent snapshot."""
    conn.execute("PRAGMA query_only=ON")
    conn.execute("BEGIN")
    try:
        return _history(conn, root_id, expected_scan_id)
    finally:
        conn.rollback()


def audit_catalog_database(
    database: Path, root_id: str, *, expected_scan_id: str | None = None,
) -> dict:
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True, timeout=1.0)) as conn:
        return audit_published_history(conn, root_id, expected_scan_id=expected_scan_id)


def _history(conn: sqlite3.Connection, root_id: str, expected_scan_id: str | None) -> dict:
    def fallback(reason: str) -> dict:
        return {"status": "fallback", "reason": reason}

    root = conn.execute(
        "SELECT binding_version, change_seq, health, published_scan_id FROM asset_root WHERE id=?",
        (root_id,),
    ).fetchone()
    if not root or root[2] != "healthy" or not root[3]:
        return fallback("published_root_unavailable")
    for table in ("local_mutation_intent", "artifact_write_intent"):
        if conn.execute(f"SELECT 1 FROM {table} WHERE root_id=? AND state='prepared' LIMIT 1", (root_id,)).fetchone():
            return fallback("mutation_in_progress")
    version, current_seq, _, scan_id = root
    if expected_scan_id is not None and scan_id != expected_scan_id:
        return fallback("scan_generation_changed")
    current = conn.execute(
        """SELECT id,started_at,finished_at,strm_count FROM asset_scan
           WHERE root_id=? AND id=? AND status='published' AND binding_version=? AND base_change_seq=?""",
        (root_id, scan_id, version, current_seq),
    ).fetchone()
    if not current:
        return fallback("published_root_unavailable")
    baseline = conn.execute(
        """SELECT id,base_change_seq,strm_count FROM asset_scan
           WHERE root_id=? AND status='published' AND binding_version=?
           AND base_change_seq<? AND finished_at<=? ORDER BY finished_at DESC,id DESC LIMIT 1""",
        (root_id, version, current_seq, current[1]),
    ).fetchone()
    if not baseline:
        return fallback("no_adjacent_published_generation")
    old_id, old_seq, old_count = baseline
    if max(old_count, current[3]) > 20_000:
        return fallback("comparison_budget_exceeded")
    maintenance_changed = bool(conn.execute(
        """SELECT 1 FROM local_mutation_intent WHERE root_id=? AND binding_version=?
           AND prepared_change_seq>? AND prepared_change_seq<=? LIMIT 1""",
        (root_id, version, old_seq, current_seq),
    ).fetchone())
    journal = conn.execute(
        """SELECT path,prepared_change_seq,committed_change_seq,expected_sha256
           FROM artifact_write_intent WHERE root_id=? AND binding_version=? AND state='committed'
           AND committed_change_seq>? AND committed_change_seq<=? LIMIT 257""",
        (root_id, version, old_seq, current_seq),
    )
    paths, error = delivery_window(old_seq, current_seq, [DeliveryChange(*row) for row in journal],
                                   maintenance_changed=maintenance_changed)
    if error:
        return fallback(error)

    def observations(sid: str) -> dict:
        return {row[0]: json.loads(row[1]) for row in conn.execute(
            "SELECT path,observation_json FROM asset_scan_observation WHERE scan_id=?", (sid,),
        )}

    try:
        old, new = observations(old_id), observations(scan_id)
    except (ValueError, TypeError):
        return fallback("published_observations_invalid")
    if len(old) != old_count or len(new) != current[3]:
        return fallback("published_observations_pruned")
    observed_differences = {path for path in old.keys() | new.keys() if old.get(path) != new.get(path)}
    bad_journal_proofs = sum(
        not entry or entry.get("ownership") != "managed" or entry.get("status") != "verified"
        or not entry.get("identity") or entry.get("sha256") != sha
        for path, sha in paths.items() for entry in (new.get(path),)
    )
    untracked = len(observed_differences - paths.keys())
    return {
        "status": "different" if untracked or bad_journal_proofs else "equivalent",
        "journalStrmCount": len(paths), "fullStrmCount": len(new),
        "outsideJournalDifferences": untracked, "journalProofMismatches": bad_journal_proofs,
        "fullScanElapsedMs": _duration_ms(current[1], current[2]),
    }
