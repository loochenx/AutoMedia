"""Subscription summaries may show a dated scan but must never authorize work from it."""

from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.application.asset_inventory import catalog_transaction
from app.application.inventory_reconciliation import adopt_local_assets, missing_plan
from app.application.subscription_queries import SubscriptionQueries
from app.config import AppPaths
from app.job_center.read_model import JobReadModel
from app.job_center.store import JobStore
from app.pipeline_store import iso, utcnow
from app.routes.subscriptions import create_router
from app.services.filesystem_catalog.binding import MARKER
from app.services.filesystem_catalog.scanner import FilesystemScanner
from app.services.filesystem_catalog.store import CatalogStore
from app.services.library_inventory import InventoryUnavailable
from test_library_inventory import inventory as inventory


def subscribe(inventory):
    conn, engine, library, _, _ = inventory
    sub = {"id": "season", "title": "Fixture", "kind": "tv", "tmdb_id": 202, "season": 0, "start_episode": 1}
    engine.subscription_repo.add(sub)
    library.replace_tmdb_episodes(202, [{"season": 0, "episode": n, "air_date": "2000-01-01"} for n in range(1, 7)])
    conn.commit()
    return sub, SubscriptionQueries(conn, lambda: engine.config)


def test_http_rescan_shows_verified_counts_until_atomic_publication_without_allowing_writes(inventory):
    conn, engine, library, source, _ = inventory
    sub, queries = subscribe(inventory)
    center = JobReadModel(conn, JobStore(conn))
    app = FastAPI()
    app.include_router(create_router(SimpleNamespace(subscription_queries=lambda: queries, subscription_detail=lambda id:
        queries.detail(id, jobs=center, refresh_state=lambda *_: {}, prewarm_state=lambda *_: {}))))
    store = CatalogStore(conn)
    with TestClient(app) as http:
        def read(state, expected, present, missing):
            rows = [http.get("/subscriptions").json()[0], http.get("/subscriptions/season").json()]
            for row in rows:
                assert row["inventoryState"] == state
                assert (row["expectedCount"], row["presentCount"], row["missingCount"]) == (expected, present, missing)
                if state == "previous":
                    assert row["inventoryBlock"]["reason"] == "scan_in_progress" and row["inventoryBlock"]["lastCompleteAt"]
            return rows[1]

        read("current", 6, 1, 5)
        with catalog_transaction(conn):
            scan = store.begin(library.root_id)
        old_detail = read("previous", 6, 1, 5)
        assert all(e["inventoryState"] == "unknown" and "deliveryReceipt" not in e for e in old_detail["episodes"])
        with conn:
            conn.execute("UPDATE subscription SET start_episode=2 WHERE id='season'")
        read("previous", 5, 0, 5)  # Never cache a total under the old scope.
        with conn:
            conn.execute("UPDATE subscription SET start_episode=1 WHERE id='season'")
        for guard in [lambda: library.require_current(), lambda: library.presence_snapshot({("tv", 202)}),
                      lambda: missing_plan(conn, library, sub), lambda: adopt_local_assets(conn, engine.store, library, sub)]:
            with pytest.raises(InventoryUnavailable):
                guard()
        root = Path(engine.config.localMediaRoot)
        season = next(root.rglob("Season 0"))
        (season / "S00E02.strm").write_bytes(source.read_bytes())
        scanned = FilesystemScanner(root, signing_key=AppPaths.STRM_KEY.read_bytes()).scan()
        with catalog_transaction(conn):
            store.stage(scan, scanned)
        read("previous", 6, 1, 5)  # Even read-only counters cannot see staged/unpublished files.
        with catalog_transaction(conn):
            assert store.publish(scan)
        read("current", 6, 2, 4)


@pytest.mark.parametrize("fault", ["cold", "binding", "sequence", "marker", "bad_scan", "issue", "expired_lease"])
def test_unsafe_or_absent_predecessor_never_returns_old_counts(inventory, fault):
    conn, engine, library, _, _ = inventory
    _, queries = subscribe(inventory)
    store = CatalogStore(conn)
    with catalog_transaction(conn):
        if fault == "bad_scan":
            failed = store.begin(library.root_id)
            store.fail(failed, "mass_disappearance", health="needs_review")
        scan = store.begin(library.root_id)
        if fault == "cold":
            conn.execute("UPDATE asset_root SET published_scan_id=NULL")
        elif fault == "binding":
            conn.execute("UPDATE asset_root SET binding_version=binding_version+1")
        elif fault == "sequence":
            conn.execute("UPDATE asset_root SET change_seq=change_seq+1")
        elif fault == "marker":
            (Path(engine.config.localMediaRoot) / MARKER).unlink()
        elif fault == "issue":
            conn.execute("INSERT INTO asset_scan_issue SELECT published_scan_id,99,'file','identity_conflict' FROM asset_root")
        elif fault == "expired_lease":
            conn.execute("UPDATE asset_scan SET lease_until=? WHERE id=?", (iso(utcnow()-timedelta(seconds=1)), scan))
    item = queries.list()[0]
    assert (item["inventory_state"], item["missing_count"], item["present_count"]) == ("unavailable", None, None)
