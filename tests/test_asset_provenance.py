"""Evidence is batched, version-specific, and never invents subscription history."""

from types import SimpleNamespace

from app.application.asset_delivery import AssetDelivery
from app.application.asset_inventory import register_root, scan_root
from app.migrations import v76_asset_scan_schedule, v78_asset_delivery, v80_pipeline_delivery_context, v87_local_mutations, v94_inventory_quarantine_index
from app.services.filesystem_catalog.provenance import version_provenance
from app.services.filesystem_catalog.query import CatalogQuery
from app.services.local_media import LocalMediaWrites
from test_asset_delivery import KEY, NOW, REF, add_task, base_schema, connect, content, request


def evidence_database(tmp_path):
    conn = connect(tmp_path / "provenance.sqlite")
    with conn:
        base_schema(conn)
        v76_asset_scan_schedule.apply(conn)
        v78_asset_delivery.apply(conn)
        v80_pipeline_delivery_context.apply(conn)
        v87_local_mutations.apply(conn)
        v94_inventory_quarantine_index.apply(conn)
        conn.execute("CREATE TABLE job_run(id TEXT PRIMARY KEY,kind TEXT)")
    root = tmp_path / "media"
    root.mkdir()
    root_id = register_root(conn, root, initialize_marker=True, mount_confirmed=True)["id"]
    return conn, root, root_id


def test_receipt_is_exact_version_evidence_and_delivery_registration_is_not_scan(tmp_path):
    conn, root, root_id = evidence_database(tmp_path)
    try:
        transfer_id = add_task(conn, "real-task")
        payload = content("pc1")
        delivery = AssetDelivery(conn)
        intent = delivery.prepare(request("real-task", root_id, transfer_id, payload), now=NOW)
        verification = delivery.publish_file(intent.id, payload, signing_key=KEY, drive_ids=frozenset({"drive-a"}), now=NOW)
        delivery.commit(verification, now=NOW)
        receipt = conn.execute("SELECT * FROM asset_delivery_receipt").fetchone()
        result = version_provenance(conn, [receipt["asset_version_id"], "not-a-real-version"])
        assert result[receipt["asset_version_id"]] == [{
            "kind": "subscription_delivery", "record_id": receipt["id"],
            "task_id": "real-task", "observed_at": receipt["committed_at"],
        }]
        assert result["not-a-real-version"] == []
        assert conn.execute("SELECT COUNT(*) FROM pipeline_task").fetchone()[0] == 1
        assert (root / REF).exists()
    finally:
        conn.close()


def test_import_evidence_requires_applied_write_real_job_exact_hash_and_binding(tmp_path):
    conn, root, root_id = evidence_database(tmp_path)
    try:
        with conn:
            conn.execute("INSERT INTO job_run VALUES('import-1','temp_import_apply')")
        config = SimpleNamespace(localMediaRoot=str(root), inventory={"source": "filesystem", "rootId": root_id, "bindingVersion": 1})
        path = root / "Movie {tmdb-1}" / "movie.strm"
        path.parent.mkdir()
        path.with_suffix(".nfo").write_text("<movie><tmdbid>1</tmdbid></movie>")
        LocalMediaWrites(conn, config, owner_id="import-1").write_text(path, content("pc1"))
        scan = scan_root(conn, root_id, signing_key=KEY)
        asset = CatalogQuery(conn).assets(root_id)["items"][0]
        kinds = [item["kind"] for item in asset["provenance"]]
        assert kinds == ["manual_import", "local_scan"]
        assert asset["provenance"][0]["job_id"] == "import-1"
        assert asset["provenance"][1]["record_id"] == scan["id"]
        # A binding mismatch cannot give another generation manual ownership.
        with conn:
            conn.execute("UPDATE local_mutation_intent SET binding_version=2")
        assert [item["kind"] for item in CatalogQuery(conn).assets(root_id)["items"][0]["provenance"]] == ["local_scan"]
        # A changed file with the same path must not inherit the import evidence.
        with conn:
            conn.execute("UPDATE local_mutation_intent SET binding_version=1")
        path.write_text(content("different-pickcode"))
        scan_root(conn, root_id, signing_key=KEY)
        changed = CatalogQuery(conn).assets(root_id)["items"][0]
        assert changed["version_id"] != asset["version_id"]
        assert [item["kind"] for item in changed["provenance"]] == ["local_scan"]
        assert conn.execute("SELECT COUNT(*) FROM pipeline_task").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM asset_delivery_receipt").fetchone()[0] == 0
    finally:
        conn.close()


def test_provenance_query_count_does_not_grow_with_page_size(tmp_path):
    conn, _root, _root_id = evidence_database(tmp_path)
    statements = []
    try:
        conn.set_trace_callback(statements.append)
        version_provenance(conn, ["one"])
        single_count = len(statements)
        statements.clear()
        result = version_provenance(conn, [str(i) for i in range(200)])
        assert len(statements) == single_count == 4
        assert all(not items for items in result.values())
    finally:
        conn.close()
