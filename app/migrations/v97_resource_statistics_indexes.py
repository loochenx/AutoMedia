"""Keep aggregate reads on narrow indexes; preserve every stored resource fact."""
import sqlite3
from datetime import datetime, timezone

VERSION = "v97_resource_statistics_indexes"


def apply(conn: sqlite3.Connection) -> None:
    conn.execute('''CREATE INDEX resource_statistics_cover ON resource_item
        (id,transfer_type,share_url,permanent_state,suspected_state,last_recheck_result)''')
    conn.execute('''CREATE INDEX resource_origin_latest ON resource_origin
        (published_at DESC,resource_id) WHERE NULLIF(published_at,'') IS NOT NULL''')
    conn.execute('INSERT INTO schema_migration VALUES(?,?)',
                 (VERSION,datetime.now(timezone.utc).isoformat()))
