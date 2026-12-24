"""Asset catalog persistence. Mutations use the caller's transaction and connection."""

import hashlib
import json
import sqlite3
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import PurePosixPath
from uuid import uuid4

from app.contracts.assets import FilesystemInventory
from app.services.episode_identity.display_evidence import bridge_publication
from app.services.filesystem_catalog.binding import PERSISTENT_BINDING_FIELDS, RootBinding


class CatalogStateError(ValueError):
    pass


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class CatalogStore:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def _delivered_versions(self, root: dict) -> dict:
        """Keep receipt versions when scans merely improve identity provenance.

        Display metadata stays on the scan. Receipt versions remain immutable;
        a real content, identity, ownership or validation change still versions.
        Standalone catalog databases have no delivery tables.
        """
        if not self.conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='asset_delivery_receipt'").fetchone():
            return {}
        versions: dict = {}
        for row in self.conn.execute("""SELECT d.asset_id,d.path,d.expected_sha256,v.id,v.observation_json
            FROM asset_delivery_receipt d JOIN asset_version v ON v.id=d.asset_version_id AND v.asset_id=d.asset_id
            JOIN pipeline_task t ON t.id=d.task_id AND t.delivery_receipt_id=d.id
            WHERE d.root_id=? AND d.binding_version=? AND t.completion_policy='asset_delivery_v1'
              AND t.state='completed' AND t.asset_delivery_status='delivered'
            ORDER BY d.committed_at DESC,d.id""", (root['id'], root['binding_version'])):
            value = json.loads(row['observation_json'])
            if value.get('path') == row['path'] and value.get('sha256') == row['expected_sha256']:
                versions.setdefault(row['asset_id'], []).append((row['id'], value))
        if self.conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='upgrade_receipt'").fetchone():
            for row in self.conn.execute("""SELECT v.asset_id,v.id,v.observation_json FROM upgrade_receipt r
                JOIN asset_version v ON v.id=r.new_version JOIN media_asset a ON a.id=v.asset_id AND a.current_version_id=v.id
                JOIN asset_scan s ON s.id=v.scan_id WHERE a.root_id=? AND s.binding_version=?""",
                (root["id"],root["binding_version"])):
                versions.setdefault(row["asset_id"],[]).insert(0,(row["id"],json.loads(row["observation_json"])))
        return versions

    def _transaction_required(self) -> None:
        if not self.conn.in_transaction:
            raise RuntimeError("catalog_transaction_required")

    def root(self, root_id: str) -> dict:
        row = self.conn.execute("SELECT * FROM asset_root WHERE id = ?", (root_id,)).fetchone()
        if row is None:
            raise CatalogStateError("root_not_registered")
        return dict(row)

    def scan(self, scan_id: str) -> dict:
        row = self.conn.execute("SELECT * FROM asset_scan WHERE id = ?", (scan_id,)).fetchone()
        if row is None:
            raise CatalogStateError("scan_not_found")
        return dict(row)

    def register(self, binding: RootBinding, *, now: datetime | None = None) -> dict:
        self._transaction_required()
        for row in self.conn.execute("SELECT * FROM asset_root"):
            existing = dict(row)
            if existing["id"] == binding.id or existing["path"] == binding.path:
                if any(existing[field] != getattr(binding, field)
                       for field in PERSISTENT_BINDING_FIELDS):
                    raise CatalogStateError("root_rebind_requires_review")
                return existing
            path, other = PurePosixPath(binding.path), PurePosixPath(existing["path"])
            if path.is_relative_to(other) or other.is_relative_to(path):
                raise CatalogStateError("root_overlap")
        stamp = (now or utcnow()).isoformat()
        self.conn.execute(
            """INSERT INTO asset_root
                (id, path, marker_sha256, device, inode, registered_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (binding.id, binding.path, binding.marker_sha256, binding.device, binding.inode,
             stamp, stamp),
        )
        return self.root(binding.id)

    def begin(self, root_id: str, *, now: datetime | None = None, lease_seconds: int = 600) -> str:
        self._transaction_required()
        now = now or utcnow()
        root = self.root(root_id)
        self.conn.execute(
            """UPDATE asset_scan SET status = 'abandoned', reason = 'scan_lease_expired',
                finished_at = ? WHERE root_id = ? AND status IN ('running', 'staged')
                AND lease_until <= ?""", (now.isoformat(), root_id, now.isoformat()),
        )
        if self.conn.execute(
            "SELECT 1 FROM asset_scan WHERE root_id = ? AND status IN ('running', 'staged')",
            (root_id,),
        ).fetchone():
            raise CatalogStateError("scan_already_running")
        scan_id = str(uuid4())
        self.conn.execute(
            """INSERT INTO asset_scan (id, root_id, binding_version, base_change_seq,
                status, started_at, lease_until) VALUES (?, ?, ?, ?, 'running', ?, ?)""",
            (scan_id, root_id, root["binding_version"], root["change_seq"], now.isoformat(),
             (now + timedelta(seconds=lease_seconds)).isoformat()),
        )
        self.conn.execute(
            "UPDATE asset_root SET health = 'incomplete', reason = 'scan_running', updated_at = ? WHERE id = ?",
            (now.isoformat(), root_id),
        )
        return scan_id

    def renew(self, scan_id: str, *, now: datetime | None = None,
              lease_seconds: int = 600) -> bool:
        """Extend only the still-owned, unexpired generation of a running scan."""
        self._transaction_required()
        now = now or utcnow()
        cursor = self.conn.execute(
            """UPDATE asset_scan SET lease_until = ?
                WHERE id = ? AND status = 'running' AND lease_until > ?
                  AND EXISTS (
                    SELECT 1 FROM asset_root r WHERE r.id = asset_scan.root_id
                      AND r.binding_version = asset_scan.binding_version
                      AND r.change_seq = asset_scan.base_change_seq
                  )""",
            ((now + timedelta(seconds=lease_seconds)).isoformat(), scan_id, now.isoformat()),
        )
        return cursor.rowcount == 1

    def fail(self, scan_id: str, reason: str, *, health: str = "incomplete",
             now: datetime | None = None) -> None:
        self._transaction_required()
        scan = self.scan(scan_id)
        if scan["status"] not in {"running", "staged"}:
            return  # An expired worker must not overwrite a newer root's health.
        stamp = (now or utcnow()).isoformat()
        self.conn.execute(
            "UPDATE asset_scan SET status = 'rejected', reason = ?, finished_at = ? WHERE id = ?",
            (reason, stamp, scan_id),
        )
        self.conn.execute(
            """UPDATE asset_root SET health = ?, reason = ?, updated_at = ?
                WHERE id = ? AND binding_version = ? AND change_seq = ?""",
            (health, reason, stamp, scan["root_id"], scan["binding_version"],
             scan["base_change_seq"]),
        )

    def prune_scan_evidence(self, *, limit: int = 2000,
                            recent_scans: int = 3) -> dict[str, int]:
        """Discard redundant snapshot rows while retaining referenced evidence.

        Scan headers are business history and are never removed. Current,
        active and the latest evidence-bearing scans remain complete. Older
        rows survive only when an asset, version or adoption receipt points to
        the same scan and path.
        """
        self._transaction_required()
        limit = max(1, min(int(limit), 10_000))
        recent_scans = max(1, min(int(recent_scans), 20))
        adoption = self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='local_adoption_receipt'"
        ).fetchone()
        adoption_guard = ""
        if adoption:
            adoption_guard = """AND NOT EXISTS (
                SELECT 1 FROM local_adoption_receipt ar
                WHERE ar.scan_id = evidence.scan_id AND ar.path = evidence.path
            )"""

        def delete(table: str, key: str) -> int:
            cursor = self.conn.execute(
                f"""WITH evidence_scans AS (
                        SELECT s.id, s.root_id, s.status,
                            ROW_NUMBER() OVER (
                                PARTITION BY s.root_id
                                ORDER BY s.started_at DESC, s.id DESC
                            ) AS evidence_rank
                        FROM asset_scan s
                        WHERE EXISTS (
                            SELECT 1 FROM asset_scan_observation o WHERE o.scan_id = s.id
                        ) OR EXISTS (
                            SELECT 1 FROM asset_scan_issue i WHERE i.scan_id = s.id
                        )
                    )
                    DELETE FROM {table} WHERE rowid IN (
                        SELECT evidence.rowid FROM {table} evidence
                        JOIN evidence_scans scan ON scan.id = evidence.scan_id
                        WHERE scan.evidence_rank > ?
                          AND scan.status NOT IN ('running', 'staged')
                          AND NOT EXISTS (
                              SELECT 1 FROM asset_root r
                              WHERE r.published_scan_id = evidence.scan_id
                          )
                          AND NOT EXISTS (
                              SELECT 1 FROM media_asset a
                              WHERE a.path = evidence.path AND (
                                  a.first_seen_scan_id = evidence.scan_id OR
                                  a.last_seen_scan_id = evidence.scan_id
                              )
                          )
                          AND NOT EXISTS (
                              SELECT 1 FROM asset_version v
                              WHERE v.scan_id = evidence.scan_id
                                AND json_extract(v.observation_json, '$.path') = evidence.path
                          )
                          {adoption_guard}
                        ORDER BY evidence.scan_id, evidence.{key}
                        LIMIT ?
                    )""",
                (recent_scans, limit),
            )
            del cursor
            return int(self.conn.execute("SELECT changes()").fetchone()[0])

        observations = delete("asset_scan_observation", "path")
        issues = delete("asset_scan_issue", "ordinal")
        return {"observations": observations, "issues": issues}

    def stage(self, scan_id: str, result: FilesystemInventory, *, now: datetime | None = None) -> None:
        self._transaction_required()
        scan = self.scan(scan_id)
        if scan["status"] != "running":
            raise CatalogStateError("scan_not_running")
        root = self.root(scan["root_id"])
        if (root["binding_version"] != scan["binding_version"] or
                root["change_seq"] != scan["base_change_seq"]):
            raise CatalogStateError("scan_generation_changed")
        if result.root != root["path"]:
            raise CatalogStateError("scan_root_mismatch")
        for asset in result.assets:
            path = PurePosixPath(asset.path)
            if path.is_absolute() or ".." in path.parts or str(path) != asset.path or "\x00" in asset.path:
                raise CatalogStateError("observation_path_unsafe")
            self.conn.execute(
                "INSERT INTO asset_scan_observation VALUES (?, ?, ?)",
                (scan_id, asset.path, json.dumps(asdict(asset), sort_keys=True)),
            )
        self.conn.executemany(
            "INSERT INTO asset_scan_issue VALUES (?, ?, ?, ?)",
            [(scan_id, ordinal, issue["path"], issue["reason"])
             for ordinal, issue in enumerate(result.issues)],
        )
        status = "staged" if result.complete else "incomplete"
        stamp = (now or utcnow()).isoformat()
        self.conn.execute(
            """UPDATE asset_scan SET status = ?, finished_at = ?, strm_count = ?,
                nfo_count = ?, reason = ? WHERE id = ?""",
            (status, stamp, len(result.assets), result.nfo_count,
             "" if result.complete else "scan_incomplete", scan_id),
        )
        if not result.complete:
            self.conn.execute(
                "UPDATE asset_root SET health = 'incomplete', reason = 'scan_incomplete', updated_at = ? WHERE id = ?",
                (stamp, scan["root_id"]),
            )

    def invalidate(self, root_id: str, *, now: datetime | None = None) -> int:
        """Reserve a mutation sequence in the transaction performing the local write.

        Reject older scans rather than merging stale reads over local writes.
        """
        self._transaction_required()
        self.root(root_id)
        self.conn.execute(
            """UPDATE asset_root SET change_seq = change_seq + 1, health = 'incomplete',
                reason = 'local_change_pending', updated_at = ? WHERE id = ?""",
            ((now or utcnow()).isoformat(), root_id),
        )
        return int(self.root(root_id)["change_seq"])

    def publish(self, scan_id: str, *, now: datetime | None = None) -> bool:
        self._transaction_required()
        now = now or utcnow()
        scan = self.scan(scan_id)
        if scan["status"] == "published":
            return True
        if scan["status"] != "staged":
            return False
        root = self.root(scan["root_id"])
        reason = ""
        if scan["lease_until"] <= now.isoformat():
            reason = "scan_lease_expired"
        elif root["binding_version"] != scan["binding_version"]:
            reason = "root_binding_changed"
        elif root["change_seq"] != scan["base_change_seq"]:
            reason = "local_change_during_scan"
        else:
            # The sequence alone cannot detect a scan which began after prepare
            # but before a file was published. Never publish through that window.
            for table in ("artifact_write_intent", "local_mutation_intent"):
                if self.conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                    if self.conn.execute(
                            f"SELECT 1 FROM {table} WHERE root_id=? AND state='prepared' LIMIT 1",
                            (root["id"],)).fetchone():
                        reason = "local_mutation_pending"
                        break
        if not reason and self.conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='wash_member'").fetchone():
            # A manual batch may have applied its signed sidecar but not yet
            # atomically committed the corresponding version receipt. Do not
            # let an intervening inventory scan steal that exact CAS version.
            if self.conn.execute("""SELECT 1 FROM wash_member m
                JOIN wash_batch b ON b.id=m.batch_id
                JOIN local_mutation_intent l ON l.owner_id=m.legacy_item_id
                JOIN wash_event e ON e.member_id=m.id AND e.event='local_authorized'
                   AND json_extract(e.detail_json,'$.intentId')=l.id
                WHERE b.root_id=? AND b.binding_version=? AND m.state IN ('running','waiting')
                  AND l.state IN ('prepared','applied') LIMIT 1""",(root["id"],root["binding_version"])).fetchone():
                reason="local_mutation_pending"
        if reason:
            self.fail(scan_id, reason, now=now)
            return False
        observations = self.conn.execute(
            "SELECT path, observation_json FROM asset_scan_observation WHERE scan_id = ? ORDER BY path",
            (scan_id,),
        ).fetchall()
        old = {row["path"]: dict(row) for row in self.conn.execute(
            "SELECT * FROM media_asset WHERE root_id = ?", (root["id"],),
        )}
        observed = {row["path"] for row in observations}
        live = [row for row in old.values() if row["state"] != "missing_confirmed"]
        missing = [row for row in live if row["path"] not in observed]
        if missing and (len(missing) * 10 > len(live) or len(missing) > 100):
            self.fail(scan_id, "mass_disappearance", health="needs_review", now=now)
            return False
        delivered_versions = self._delivered_versions(root)
        for row in observations:
            previous = old.get(row["path"])
            asset_id = previous["id"] if previous else str(uuid4())
            if previous is None:
                self.conn.execute(
                    """INSERT INTO media_asset (id, root_id, path, first_seen_scan_id, last_seen_scan_id)
                        VALUES (?, ?, ?, ?, ?)""",
                    (asset_id, root["id"], row["path"], scan_id, scan_id),
                )
            # Observation versions include validation and identity, not mtime.
            # Metadata-only corrections therefore remain independently auditable.
            observation = json.loads(row["observation_json"])
            # Display metadata belongs to the scan observation, not the STRM
            # identity/version used by delivery and size evidence.
            fingerprint_fields = {k: v for k, v in observation.items() if k not in {"mtime_ns", "size", "metadata"}}
            fingerprint = hashlib.sha256(json.dumps(fingerprint_fields, sort_keys=True).encode()).hexdigest()
            version = self.conn.execute(
                "SELECT id FROM asset_version WHERE asset_id = ? AND fingerprint = ?",
                (asset_id, fingerprint),
            ).fetchone()
            semantic = {k: v for k, v in observation.items()
                        if k not in {'mtime_ns', 'size', 'metadata', 'identity_source'}}
            for delivered_id, delivered in delivered_versions.get(asset_id, ()):
                if semantic == {k: v for k, v in delivered.items()
                                if k not in {'mtime_ns', 'size', 'metadata', 'identity_source'}}:
                    version = (delivered_id,)
                    break
            version_id = version[0] if version else str(uuid4())
            if version is None:
                self.conn.execute(
                    "INSERT INTO asset_version VALUES (?, ?, ?, ?, ?, ?)",
                    (version_id, asset_id, fingerprint, row["observation_json"], scan_id, now.isoformat()),
                )
            self.conn.execute(
                """UPDATE media_asset SET current_version_id = ?, state = 'present',
                    last_seen_scan_id = ?, missing_since = NULL, missing_count = 0 WHERE id = ?""",
                (version_id, scan_id, asset_id),
            )
        for row in missing:
            since = row["missing_since"] or now.isoformat()
            confirmed = row["missing_count"] >= 1 and (
                now - datetime.fromisoformat(since)
            ).total_seconds() >= 1800
            self.conn.execute(
                """UPDATE media_asset SET state = ?, missing_since = ?,
                    missing_count = missing_count + 1 WHERE id = ?""",
                ("missing_confirmed" if confirmed else "missing_candidate", since, row["id"]),
            )
        self.conn.execute("UPDATE asset_scan SET status = 'published' WHERE id = ?", (scan_id,))
        self.conn.execute(
            """UPDATE asset_root SET published_scan_id = ?, health = 'healthy', reason = '',
                updated_at = ? WHERE id = ? AND binding_version = ? AND change_seq = ?""",
            (scan_id, now.isoformat(), root["id"], scan["binding_version"], scan["base_change_seq"]),
        )
        bridge_publication(self.conn, root["id"], root["published_scan_id"], scan_id)
        return True
