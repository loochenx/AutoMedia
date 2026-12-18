"""Offline end-to-end proof from an approved directory torrent to the original receipt."""
import asyncio
from datetime import datetime, timedelta, timezone
import json

import pytest

from app.application.delivery_reservation import DeliveryReservationService
from app.contracts.delivery_reservation import ReservationRequest
from app.contracts.episode_identity import EpisodeIdentityError
from app.contracts.torrent_manifest import verify_torrent_manifest
from app.domain import resource_share_hash
from app.episode_store import EpisodeCache
from app.services.episode_identity.candidates import candidate_proof
from app.services.episode_identity.execution_files import settle_received_files_async, select_received_file
from app.services.episode_identity.permit import attach_identity_proof
from app.resource_catalog import ResourceCatalog
from test_episode_manual_sources import waiting as waiting, bound as bound, delivery as delivery
from test_torrent_manifest import _args, _info

LEAF = "沧元图.S01E54.avi"
FILES = [(LEAF, 1000), ("Sample/沧元图.S01E54.Sample.avi", 100), ("发行说明.nfo", 25)]


def _magnet():
    info = _info(FILES)
    info[b"name"] = b"directory-release"
    return _args(info)


def manifest(waiting, *, manifest_origin="unknown"):
    conn, engine, task, _, _ = waiting
    url, encoded = _magnet()
    # A display name not even containing coordinates is not the source of truth.
    url += "&dn=directory-release"
    evidence = verify_torrent_manifest(url, encoded)
    task = engine.store.attach_manual_candidate(task["id"], url, "ignored", torrent_evidence=evidence, manifest_origin=manifest_origin)
    candidate = engine.store.selected_candidate(task["id"])
    assert candidate["url"] == url and candidate["title"] == "directory-release/" + LEAF
    assert task["state"] == "pending_transfer" and not conn.execute("SELECT 1 FROM delivery_transfer_submit_guard").fetchone()
    return conn, engine, task, candidate, url


def permit(waiting):
    conn, engine, task, candidate, url = manifest(waiting)
    context = json.loads(task["delivery_context_json"])
    EpisodeCache(conn).replace_tmdb_episodes(229192, [{"season": 1, "episode": 54, "air_date": "2000-01-01"}])
    service = DeliveryReservationService(conn)
    reservation = service.reserve(ReservationRequest(task["id"], context["root_id"], context["binding_version"],
        context["drive_id"], "tv", task["tmdb_id"], 2, 1, resource_share_hash(url))).reservation.id
    transfer = engine.store.find_or_create_transfer(task["id"], url, context["drive_id"], context["transfer_target_dir"])
    service.bind_transfer(reservation, task["id"], transfer["id"])
    conn.execute("BEGIN IMMEDIATE")
    proof = candidate_proof(conn, task, candidate)
    attach_identity_proof(conn, reservation, task["id"], proof)
    conn.commit()
    return conn, engine, task, url, service, reservation, transfer["id"], context


@pytest.mark.parametrize("case", ["original", "root-stripped", "wrong-size", "sample-only", "renamed-extra",
                                  "extra", "subfolder", "truncated"])
def test_directory_magnet_checks_received_full_layout_and_only_delivers_exact_main(waiting, case):
    conn, engine, task, url, service, reservation, transfer, context = permit(waiting)
    service.authorize_submit(reservation,task["id"],"test",lease_until=datetime.now(timezone.utc)+timedelta(minutes=1))
    root = context["transfer_target_dir"]
    items = list(FILES)
    if case == "wrong-size":
        items[0] = (LEAF, 999)
    elif case == "sample-only":
        items.pop(0)
    elif case == "renamed-extra":
        items[-1] = ("other.nfo", 25)
    elif case == "extra":
        items.append(("another.txt", 1))
    elif case == "subfolder":
        items[0] = ("Sample/" + LEAF, 1000)
    prefix = "" if case == "root-stripped" else "directory-release/"
    files = [{"id":str(i+1), "name":name.split("/")[-1], "path":f"{root}/{prefix}{name}", "size":size,
              "pickcode":f"pick-{i}"} for i,(name,size) in enumerate(items)]
    with conn:
        conn.execute("UPDATE pipeline_task SET state='transferring' WHERE id=?", (task['id'],))
        conn.execute("UPDATE transfer_job SET state='completed',receive_phase='completed',discovered_files_json=?,submit_result_json=? WHERE id=?",
            (json.dumps(files), json.dumps({"snapshotTruncated": case == "truncated"}), transfer))
    expected = case in {"original", "root-stripped"}
    preview = select_received_file(conn,engine.store.get_task(task["id"]), files, engine.store.get_transfer(transfer))
    assert (preview["id"] if preview else None) == ("1" if expected else None)
    assert asyncio.run(settle_received_files_async(conn,task["id"],lambda:None)) is expected
    updated = engine.store.get_task(task["id"])
    assert updated["state"] == ("pending_organize" if expected else "failed")
    assert updated["transferred_cloud_file_id"] == ("1" if expected else None)
    if not expected:
        assert updated["failure_code"] == "file_identity_unconfirmed" and not updated["retryable"]
    assert conn.execute("SELECT count(*) FROM delivery_transfer_submit_guard").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM asset_delivery_receipt").fetchone()[0] == 0


def test_scope_cannot_move_to_another_url_or_subset_after_confirmation(waiting):
    conn, _, task, url, service, reservation, transfer, _ = permit(waiting)
    with conn:
        conn.execute("UPDATE transfer_job SET selected_file_ids_json='[\"arbitrary\"]' WHERE id=?", (transfer,))
    with pytest.raises(ValueError,match="identity_torrent_scope_changed"):
        service.authorize_submit(reservation,task["id"],"test",lease_until=datetime.now(timezone.utc)+timedelta(minutes=1))
    assert not conn.execute("SELECT 1 FROM delivery_transfer_submit_guard").fetchone()
    with conn:
        conn.execute("UPDATE transfer_job SET selected_file_ids_json=NULL,url=? WHERE id=?", (url+"&dn=changed",transfer))
    with pytest.raises(ValueError):
        service.authorize_submit(reservation,task["id"],"test",lease_until=datetime.now(timezone.utc)+timedelta(minutes=1))
    assert not conn.execute("SELECT 1 FROM delivery_transfer_submit_guard").fetchone()


def test_scope_changed_before_authorization_invalidates_source(waiting):
    conn, _, task, candidate, _ = manifest(waiting)
    with conn:
        conn.execute("""UPDATE resource_origin SET metadata_json=json_set(metadata_json,'$.torrentScope.manifest.main_size',123)
                        WHERE id=?""", (candidate["origin_id"],))
    conn.execute("BEGIN")
    with pytest.raises(EpisodeIdentityError):
        candidate_proof(conn,task,candidate)
    conn.rollback()
    assert not conn.execute("SELECT 1 FROM delivery_transfer_submit_guard").fetchone()


def test_even_video_like_magnet_display_name_cannot_skip_manifest_at_store_boundary(waiting):
    conn, engine, task, _, _ = waiting
    with pytest.raises(ValueError, match="种子文件"):
        engine.store.attach_manual_candidate(task["id"], "magnet:?xt=urn:btih:"+"a"*40+"&dn=沧元图.S01E54.avi", "沧元图")
    assert engine.store.get_task(task["id"])["state"] == "waiting_resource"
    assert not conn.execute("SELECT 1 FROM resource_candidate").fetchone()

def test_historical_catalog_alias_does_not_replace_clean_approved_provider_url(waiting):
    conn = waiting[0]
    url, _ = _magnet()
    old_url = url + "&xs=https%3A%2F%2Fexample.invalid%2Fold.torrent&x.pe=example.invalid%3A1"
    resource, _ = ResourceCatalog(conn).ingest("pansou", "historical alias", old_url)
    conn, engine, task, clean_url, service, reservation, transfer, _ = permit(waiting)
    assert engine.store.selected_candidate(task["id"])["resource_id"] == resource
    assert conn.execute("SELECT share_url FROM resource_item WHERE id=?", (resource,)).fetchone()[0] == old_url
    service.authorize_submit(reservation, task["id"], "test",
                             lease_until=datetime.now(timezone.utc) + timedelta(minutes=1))
    request = service.assert_submit_active(reservation, task["id"])
    assert request is not None and request.url == clean_url and not request.selected_file_ids
    with conn:
        conn.execute("UPDATE transfer_job SET url=? WHERE id=?", (old_url, transfer))
    with pytest.raises(ValueError, match="identity_submit_request_changed"):
        service.assert_submit_active(reservation, task["id"])


@pytest.mark.parametrize("bad_url", ["unknown", "ambiguous"])
def test_historical_catalog_alias_still_requires_one_matching_btih(waiting, bad_url):
    conn, engine, task, _, _ = waiting
    url, encoded = _magnet()
    if bad_url == "unknown":
        resource, _ = ResourceCatalog(conn).ingest("pansou", "historical alias", url)
        # A changed catalog alias cannot silently switch an authorized torrent.
        manifest(waiting)
        with conn:
            conn.execute("UPDATE resource_item SET share_url=? WHERE id=?",
                         ("magnet:?xt=urn:btih:" + "a" * 40, resource))
        candidate = engine.store.selected_candidate(task["id"])
        conn.execute("BEGIN")
        with pytest.raises(EpisodeIdentityError, match="identity_torrent_scope_changed"):
            candidate_proof(conn, engine.store.get_task(task["id"]), candidate)
        conn.rollback()
    else:
        ResourceCatalog(conn).ingest("pansou", "historical alias", url + "&xt=urn:btih:" + "a" * 40)
        with pytest.raises(EpisodeIdentityError, match="identity_torrent_scope_changed"):
            engine.store.attach_manual_candidate(task["id"], url, "ignored",
                                                 torrent_evidence=verify_torrent_manifest(url, encoded))
        assert engine.store.get_task(task["id"])["state"] == "waiting_resource"
