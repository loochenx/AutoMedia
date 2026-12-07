"""Read-only diagnostics. Raw observations can never authorize missing-file actions."""

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Iterator

from app.services.filesystem_catalog.store import CatalogStore, utcnow
from app.services.filesystem_catalog.provenance import version_provenance


class CatalogQuery:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self.store = CatalogStore(conn)

    @contextmanager
    def snapshot(self) -> Iterator[None]:
        self.conn.execute("SAVEPOINT catalog_read")
        try:
            yield
        finally:
            self.conn.execute("RELEASE SAVEPOINT catalog_read")

    def root(self, root_id: str, *, now: datetime | None = None,
             include_local_changes: bool = True) -> dict:
        """Return live root facts; business checks may omit mutation diagnostics."""
        root = self.store.root(root_id)
        scan = self.store.scan(root["published_scan_id"]) if root["published_scan_id"] else None
        counts = {row["state"]: row["count"] for row in self.conn.execute(
            "SELECT state, COUNT(*) AS count FROM media_asset WHERE root_id = ? GROUP BY state",
            (root_id,),
        )}
        quarantine = self.conn.execute(
            """SELECT COUNT(*) FROM media_asset a
                WHERE a.root_id = ? AND a.state = 'present' AND EXISTS (
                    SELECT 1 FROM asset_version v INDEXED BY asset_version_quarantine
                    WHERE v.id = a.current_version_id AND
                    CASE WHEN json_valid(v.observation_json) THEN
                        (json_extract(v.observation_json, '$.status') != 'verified'
                         OR json_extract(v.observation_json, '$.identity') IS NULL)
                        ELSE 1 END)""", (root_id,),
        ).fetchone()[0]
        issues = self.conn.execute(
            "SELECT COUNT(*) FROM asset_scan_issue WHERE scan_id = ?", (root["published_scan_id"],),
        ).fetchone()[0]
        state = "initializing"
        fresh = False
        if scan:
            age = ((now or utcnow()) - datetime.fromisoformat(scan["finished_at"])).total_seconds()
            fresh = 0 <= age < 1800
            state = "current" if fresh else "stale"
        if (scan and root["health"] != "healthy") or quarantine or issues or counts.get("missing_candidate", 0):
            state = "unknown"
        if not scan and root["health"] not in {"initializing", "healthy"}:
            state = "unknown"
        latest = self.conn.execute(
            "SELECT id, status, reason, started_at, finished_at FROM asset_scan WHERE root_id = ? ORDER BY started_at DESC, id DESC LIMIT 1",
            (root_id,),
        ).fetchone()
        schedule = self.conn.execute(
            "SELECT enabled, interval_seconds, next_scan_at FROM asset_scan_schedule WHERE root_id = ?",
            (root_id,),
        ).fetchone()
        diagnostics = {}
        if include_local_changes:
            from app.services.local_mutations import local_changes

            diagnostics["localChanges"] = local_changes(self.conn, root_id)
        return {
            **diagnostics,
            **{field: root[field] for field in (
                "id", "path", "binding_version", "change_seq", "health", "reason", "published_scan_id",
            )},
            "mode": "filesystem", "automation_enabled": False, "can_assert_missing": False,
            "inventory_state": state, "last_complete_at": scan["finished_at"] if scan else None,
            "is_fresh": fresh,
            "fresh_until": (datetime.fromisoformat(scan["finished_at"]) + timedelta(minutes=30)).isoformat() if scan else None,
            "counts": counts, "quarantined_count": quarantine, "issue_count": issues,
            "latest_scan": dict(latest) if latest else None,
            "schedule": dict(schedule) if schedule else {"enabled": 0, "interval_seconds": 900, "next_scan_at": None},
        }

    def roots(self) -> list[dict]:
        return [self.root(row[0]) for row in self.conn.execute("SELECT id FROM asset_root ORDER BY path")]

    def assets(self, root_id: str, *, limit: int = 100, offset: int = 0,
               kind: str | None = None, tmdb_id: int | None = None,
               season: int | None = None, state: str | None = None,
               quarantined: bool = False) -> dict:
        root = self.root(root_id)
        clauses = ["a.root_id = ?"]
        params: list = [root_id]
        if state is not None:
            clauses.append("a.state = ?")
            params.append(state)
        if quarantined:
            clauses.append("""a.state = 'present' AND (json_extract(v.observation_json, '$.status') != 'verified'
                OR json_extract(v.observation_json, '$.identity') IS NULL)""")
        for field, value in (("kind", kind), ("tmdb_id", tmdb_id), ("season", season)):
            if value is not None:
                clauses.append(f"json_extract(v.observation_json, '$.identity.{field}') = ?")
                params.append(value)
        where = " AND ".join(clauses)
        source = f"""FROM media_asset a JOIN asset_version v ON v.id = a.current_version_id
            LEFT JOIN asset_scan_observation o ON o.scan_id = a.last_seen_scan_id AND o.path = a.path
            WHERE {where}"""
        total = self.conn.execute(f"SELECT COUNT(*) {source}", params).fetchone()[0]
        rows = self.conn.execute(
            f"SELECT a.*, COALESCE(o.observation_json, v.observation_json) AS observation_json {source} ORDER BY a.path LIMIT ? OFFSET ?",
            (*params, max(1, min(limit, 200)), max(0, offset)),
        ).fetchall()
        provenance = version_provenance(self.conn, [row["current_version_id"] for row in rows])
        items = [
            {"id": row["id"], "version_id": row["current_version_id"], "state": row["state"],
             "missing_since": row["missing_since"], "missing_count": row["missing_count"],
             "observation": json.loads(row["observation_json"]),
             "provenance": provenance[row["current_version_id"]]} for row in rows
        ]
        if root["inventory_state"] == "current":
            tv_assets = {
                item["id"]: item for item in items if item["state"] == "present"
                and isinstance(observation := item["observation"], dict) and observation.get("status") == "verified"
                and isinstance(identity := observation.get("identity"), dict) and identity.get("kind") == "tv"
            }
            if tv_assets:
                self._add_episode_outputs(root_id, tv_assets)
        return {"root": root, "total": total, "items": items}

    def _add_episode_outputs(self, root_id: str, assets: dict[str, dict]) -> None:
        from app.services.episode_identity.inventory_projection import inventory_projection
        from app.services.filesystem_catalog.library import library_source

        source = library_source(asset_ids_filter=True) + inventory_projection(request_coordinates=False, filter_tmdb=False)
        for row in self.conn.execute(source + """SELECT id,output_tmdb_id,output_season,output_episode
            FROM inventory JOIN verified USING(id)
            WHERE inventory.episode_id IS NOT NULL AND (inventory.output_tmdb_id != verified.tmdb_id
                OR inventory.output_season != verified.season OR inventory.output_episode != verified.episode)""",
            {"root": root_id, "asset_ids": json.dumps(list(assets))},
        ):
            assets[row["id"]]["episode_output"] = {
                "tmdb_id": row["output_tmdb_id"], "season": row["output_season"], "episode": row["output_episode"],
            }

    def scans(self, root_id: str, *, limit: int = 100, offset: int = 0) -> list[dict]:
        self.store.root(root_id)
        return [dict(row) for row in self.conn.execute(
            "SELECT * FROM asset_scan WHERE root_id = ? ORDER BY started_at DESC, id DESC LIMIT ? OFFSET ?",
            (root_id, max(1, min(limit, 200)), max(0, offset)),
        )]

    def issues(self, scan_id: str, *, limit: int = 100, offset: int = 0) -> dict:
        scan = self.store.scan(scan_id)
        total = self.conn.execute(
            "SELECT COUNT(*) FROM asset_scan_issue WHERE scan_id = ?", (scan_id,),
        ).fetchone()[0]
        return {"scan": scan, "total": total, "items": [dict(row) for row in self.conn.execute(
            "SELECT path, reason FROM asset_scan_issue WHERE scan_id = ? ORDER BY ordinal LIMIT ? OFFSET ?",
            (scan_id, max(1, min(limit, 200)), max(0, offset)),
        )]}

    def versions(self, asset_id: str, *, limit: int = 100, offset: int = 0) -> list[dict]:
        rows = self.conn.execute(
            "SELECT * FROM asset_version WHERE asset_id = ? ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
            (asset_id, max(1, min(limit, 200)), max(0, offset)),
        ).fetchall()
        provenance = version_provenance(self.conn, [row["id"] for row in rows])
        return [
            {"id": row["id"], "scan_id": row["scan_id"], "created_at": row["created_at"],
             "observation": json.loads(row["observation_json"]), "provenance": provenance[row["id"]]}
            for row in rows
        ]
