"""Resumable, bounded local projection repair. No provider or media writes."""

import hashlib
import json
import sqlite3
import threading

from app.pipeline_store.common import iso
from app.resource_catalog import ResourceCatalog
from app.services.resource_coverage import ResourceCoverage
from app.services.resource_parsing import PARSER_VERSION, origin_works_json, parse_download_link_structure, parse_resource_structure


def projection_digest(row: dict) -> str:
    return hashlib.sha256(json.dumps([row.get(k) for k in (
        "structured_kind", "structured_title", "structured_year", "structured_season",
        "structured_episodes_json", "structured_works_json", "coverage_kind", "season_guessed")], sort_keys=True).encode()).hexdigest()


def reparse_page(conn: sqlite3.Connection, stop: threading.Event, *, limit: int = 100) -> int:
    rows = conn.execute("SELECT * FROM resource_origin WHERE parser_version<? ORDER BY parser_version,id LIMIT ?",
                        (PARSER_VERSION, min(max(limit, 1), 100))).fetchall()
    count = 0
    catalog = ResourceCatalog(conn)
    coverage = ResourceCoverage(conn)
    for row in rows:
        if stop.is_set():
            break
        before = dict(row)
        caption = "\n".join(str(value) for value in (row["title"], row["work_title"]) if value)
        # A single-file offline URI has stronger numbering evidence than its caption.
        if row["transfer_type"] == "share":
            parsed = parse_resource_structure(caption)
        else:
            link = conn.execute("SELECT share_url FROM resource_item WHERE id=?", (row["resource_id"],)).fetchone()
            parsed = parse_download_link_structure(caption, link["share_url"])
        with conn:
            updated = conn.execute("""UPDATE resource_origin SET structured_kind=?,structured_title=?,
                structured_year=?,structured_season=?,structured_episodes_json=?,structured_works_json=?,
                coverage_kind=?,structure_confidence=?,season_guessed=?,parser_version=?,classified_at=?
                WHERE id=? AND parser_version<? AND title=? AND work_title IS ?""",
                (parsed.kind, parsed.title, parsed.year, parsed.season, json.dumps(parsed.episodes), origin_works_json(parsed),
                 parsed.coverage_kind, parsed.confidence, int(parsed.season_guessed), PARSER_VERSION, iso(), row["id"],
                 PARSER_VERSION, row["title"], row["work_title"]))
            if not updated.rowcount:
                continue
            coverage.replace_origin(row["id"], parsed)
            conn.execute("""DELETE FROM resource_episode_coverage WHERE binding_id IN
                (SELECT id FROM resource_media_binding WHERE resource_id=? AND match_state='auto')""", (row["resource_id"],))
            coverage.apply_observed(row["resource_id"], preserve_confirmed=True)
            catalog._refresh_structured_profile_locked(row["resource_id"])
            after = dict(conn.execute("SELECT * FROM resource_origin WHERE id=?", (row["id"],)).fetchone())
            conn.execute("INSERT OR REPLACE INTO resource_parse_audit VALUES (?,?,?,?,?)",
                         (row["id"], PARSER_VERSION, projection_digest(before), projection_digest(after), iso()))
            count += 1
    return count
