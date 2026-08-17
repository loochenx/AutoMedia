import sqlite3
from typing import Iterable

from app.migrations.v16_subscription_archive import apply as apply_v16
from app.migrations.v17_read_model_indexes import apply as apply_v17
from app.migrations.v18_structured_resource_catalog import apply as apply_v18
from app.migrations.v19_subscription_resource_refresh import apply as apply_v19
from app.migrations.v20_resource_origin_dedupe import apply as apply_v20
from app.migrations.v21_telegram_recent_index import apply as apply_v21
from app.migrations.v22_telegram_index_diagnostics import apply as apply_v22
from app.migrations.v23_job_center_clear import apply as apply_v23
from app.migrations.v24_local_schedule_timezone import apply as apply_v24
from app.migrations.v25_transfer_confirmation import apply as apply_v25
from app.migrations.v26_transfer_provider_result import apply as apply_v26
from app.migrations.v27_transfer_provider_backfill import apply as apply_v27
from app.migrations.v28_pan115_capability_probe import apply as apply_v28
from app.migrations.v29_115_share_aliases import apply as apply_v29
from app.migrations.v30_telegram_origin_aliases import apply as apply_v30
from app.migrations.v31_transfer_target_and_canonical import apply as apply_v31
from app.migrations.v32_telegram_sync_recovery import apply as apply_v32
from app.migrations.v33_resource_origin_coverage import apply as apply_v33
from app.migrations.v34_resource_title_cleanup import apply as apply_v34
from app.migrations.v35_resource_episode_markers import apply as apply_v35
from app.migrations.v36_resource_url_episode_guard import apply as apply_v36
from app.migrations.v37_access_code_review_state import apply as apply_v37
from app.migrations.v38_offline_transfer_type import apply as apply_v38
from app.migrations.v39_unified_resource_types import apply as apply_v39
from app.migrations.v40_transfer_phase_backfill import apply as apply_v40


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
    if "v23_job_center_clear" not in versions:
        apply_v23(conn)
    if "v24_local_schedule_timezone" not in versions:
        apply_v24(conn)
    if "v25_transfer_confirmation" not in versions:
        apply_v25(conn)
    if "v26_transfer_provider_result" not in versions:
        apply_v26(conn)
    if "v27_transfer_provider_backfill" not in versions:
        apply_v27(conn)
    if "v28_pan115_capability_probe" not in versions:
        apply_v28(conn)
    if "v29_115_share_aliases" not in versions:
        apply_v29(conn)
    if "v30_telegram_origin_aliases" not in versions:
        apply_v30(conn)
    if "v31_transfer_target_and_canonical" not in versions:
        apply_v31(conn)
    if "v32_telegram_sync_recovery" not in versions:
        apply_v32(conn)
    if "v33_resource_origin_coverage" not in versions:
        apply_v33(conn)
    if "v34_resource_title_cleanup" not in versions:
        apply_v34(conn)
    if "v35_resource_episode_markers" not in versions:
        apply_v35(conn)
    if "v36_resource_url_episode_guard" not in versions:
        apply_v36(conn)
    if "v37_access_code_review_state" not in versions:
        apply_v37(conn)
    if "v38_offline_transfer_type" not in versions:
        apply_v38(conn)
    if "v39_unified_resource_types" not in versions:
        apply_v39(conn)
    if "v40_transfer_phase_backfill" not in versions:
        apply_v40(conn)
