import sqlite3
from typing import Iterable

from app.migrations.v16_subscription_archive import apply as apply_v16
from app.migrations.v17_read_model_indexes import apply as apply_v17
from app.migrations.v18_structured_resource_catalog import apply as apply_v18
from app.migrations.v19_subscription_resource_refresh import apply as apply_v19
from app.migrations.v20_resource_origin_dedupe import apply as apply_v20
from app.migrations.v21_telegram_recent_index import apply as apply_v21
from app.migrations.v22_telegram_index_diagnostics import apply as apply_v22


def run_post_v15_migrations(
    conn: sqlite3.Connection, applied: Iterable[str]
) -> None:
    versions = set(applied)
    if "v16_subscription_archive" not in versions:
        apply_v16(conn)
    if "v17_read_model_indexes" not in versions:
        apply_v17(conn)
    if "v18_structured_resource_catalog" not in versions:
        apply_v18(conn)
    if "v19_subscription_resource_refresh" not in versions:
        apply_v19(conn)
    if "v20_resource_origin_dedupe" not in versions:
        apply_v20(conn)
    if "v21_telegram_recent_index" not in versions:
        apply_v21(conn)
    if "v22_telegram_index_diagnostics" not in versions:
        apply_v22(conn)
