"""Clear poster_path values that point back at our own Emby image proxy.

subscription.poster_path holds a TMDB relative path.  Subscribing from the
library page passed through the display URL instead, so rows created that way
hold ``/api/v1/library/poster/<server>/<item>`` — a reference that resolves to
the Emby item whose poster was missing in the first place, which is why the
card stayed blank.  The route now rejects those values; this clears the ones
already stored.  A null poster_path is the normal "not known yet" state, so
nothing downstream needs to change.
"""

import sqlite3
from datetime import datetime, timezone

VERSION = "v42_clean_proxy_poster_paths"

_PROXY_PREFIX = "/api/v1/library/poster/%"


def apply(conn: sqlite3.Connection) -> None:
    now = datetime.now(timezone.utc).isoformat()
    # Database.run_migrations owns the surrounding transaction; a nested
    # `with conn` would commit it early.
    for table in ("subscription", "catalog_media"):
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table,),
        ).fetchone()
        if not exists:
            continue
        conn.execute(
            f"UPDATE {table} SET poster_path = NULL WHERE poster_path LIKE ?",
            (_PROXY_PREFIX,),
        )
    conn.execute(
        "INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)",
        (VERSION, now),
    )
