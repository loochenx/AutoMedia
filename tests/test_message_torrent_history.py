"""Only immutable scoped manifest facts may be reused; history never submits."""
import base64

import pytest

from app.contracts.torrent_manifest import magnet_info_hash, verify_torrent_manifest
from app.services import message_torrent_history as history
from test_episode_manual_sources import waiting as waiting, bound as bound, delivery as delivery
from test_episode_torrent_execution import _magnet, manifest


def test_verified_history_binds_owner_and_hash_but_not_untrusted_display_name(waiting):
    conn, _, task, _, url = manifest(waiting, manifest_origin="user_upload_v1")
    before = conn.total_changes
    encoded_hash = base64.b32encode(magnet_info_hash(url)).decode()
    alias = f"magnet:?xt=urn:btih:{encoded_hash}&dn=different"
    expected = verify_torrent_manifest(url, _magnet()[1])
    assert history.resolve_verified_history(conn, alias + f"&xl={expected.total_bytes}", [task["subscription_id"]]) == expected
    assert history.resolve_verified_history(conn, alias, ["other-subscription"]) is None
    for invalid in ("&xl=1", "&xl=1125&xl=1125", "&xs=https://example.invalid/file", "&so=0"):
        assert history.resolve_verified_history(conn, alias + invalid, [task["subscription_id"]]) is None
    assert history.resolve_verified_history(conn, "magnet:?xt=urn:btih:" + "a"*40, [task["subscription_id"]]) is None
    assert conn.total_changes == before
    assert not conn.execute("SELECT 1 FROM delivery_transfer_submit_guard").fetchone()


@pytest.mark.parametrize("change", [
    "UPDATE resource_origin SET enabled=0",
    "UPDATE resource_origin SET stale_at='2000-01-01T00:00:00+00:00'",
    "UPDATE resource_item SET permanent_state='dead'",
    "UPDATE episode_manual_source_scope SET created_at='2000-01-01T00:00:00+00:00'",
    "UPDATE episode_manual_source_scope SET created_at='2500-01-01T00:00:00+00:00'",
    "DELETE FROM episode_manual_source_scope",
    "UPDATE episode_source_statement_head SET active=0",
    "UPDATE subscription SET enabled=0",
    "UPDATE subscription SET reconcile_token='working'",
    "UPDATE resource_origin SET failure_code='unavailable'",
    "UPDATE resource_media_binding SET match_state='needs_review'",
    "DELETE FROM resource_media_binding",
    "UPDATE resource_origin SET source_key='torrent-scope-v1:derived:0000'",
    "UPDATE resource_origin SET source_key=replace(source_key,'user_upload_v1:','')",
    "UPDATE resource_origin SET metadata_json=json_remove(metadata_json,'$.manifestProvenance')",
    "UPDATE resource_candidate SET origin_evidence_sha256='changed'",
    "UPDATE resource_candidate SET url=url || '&dn=changed'",
    "UPDATE resource_origin SET metadata_json=json_set(metadata_json,'$.torrentScope.manifest.main_size',999)",
    "UPDATE resource_origin SET metadata_json='{}'",
    "UPDATE resource_origin SET metadata_json=json_set(metadata_json,'$.torrentEvidenceDerived',1)",
    "UPDATE pipeline_task SET history_hidden_at='2026-01-01T00:00:00Z'",
    "UPDATE episode_source_statement SET original_json=json_set(original_json,'$.torrentScope.manifest.main_size',123)",
    "UPDATE resource_origin SET metadata_json=printf('%17000s','')",
    "UPDATE resource_origin SET source_key=source_key || 'altered'",
])
def test_stale_revoked_or_changed_history_is_never_a_proof(waiting, change):
    conn, _, task, _, url = manifest(waiting, manifest_origin="user_upload_v1")
    with conn:
        conn.execute(change)
    assert history.resolve_verified_history(conn, url, [task["subscription_id"]]) is None


def test_history_cap_returns_unknown_not_a_partial_match(waiting, monkeypatch):
    conn, _, task, _, url = manifest(waiting, manifest_origin="user_upload_v1")
    monkeypatch.setattr(history, "_MAX_TASKS", 0)
    assert history.resolve_verified_history(conn, url, [task["subscription_id"]]) is None

def test_history_lookup_uses_indexed_tasks_and_operates_on_read_only_connection(waiting):
    conn, _, task, _, url = manifest(waiting, manifest_origin="user_upload_v1")
    query = history._HISTORY.format(marks=":s0")
    plan = [r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + query,
        {"s0": task["subscription_id"], "since": "", "cap": 513, "size": 16384})]
    assert any("SEARCH t USING INDEX subscription_task_history" in line for line in plan)
    assert not any(line.startswith(("SCAN o ", "SCAN i ", "SCAN h ", "SCAN s ")) for line in plan)
    conn.execute("PRAGMA query_only=ON")
    try:
        assert history.resolve_verified_history(conn, url, [task["subscription_id"]]) is not None
    finally:
        conn.execute("PRAGMA query_only=OFF")

def test_derived_record_may_not_mask_genuine_source(waiting):
    conn, _, task, _, url = manifest(waiting, manifest_origin="user_upload_v1")
    args = {"s0": task["subscription_id"], "since": "", "cap": 513, "size": 16384}
    row = dict(conn.execute(history._HISTORY.format(marks=":s0"), args).fetchone())
    derived = {**row, "source_key": "torrent-scope-v1:derived:old", "metadata_json": "{}"}

    class Snapshot:
        def execute(self, *_args):
            return iter([derived, row])
    assert history.resolve_verified_history(Snapshot(), url, [task["subscription_id"]]) == verify_torrent_manifest(url, _magnet()[1])
