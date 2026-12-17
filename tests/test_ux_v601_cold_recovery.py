"""v6.0.1 writes the fixture; the candidate opens it via the NAS migration entry point.

No checked-in DB, historical wheel, provider, player or running production application.
"""

from contextlib import closing
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tarfile
from types import SimpleNamespace

BASELINE = "edc0cea39fb46b435b7f1388ba6669ec89c7d233"
OPERATION = "18000000-0000-4000-8000-000000000001"
PREVIEW = {
    "operationId": OPERATION,
    "version": 0,
    "policy": {"kind": "movie", "tmdbId": 901, "resolution": 2160},
    "assets": [],
}


def client_for(engine):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.routes.resource_management import create_router

    app = FastAPI()
    app.include_router(create_router(SimpleNamespace(api_pipeline=engine)))
    return TestClient(app)


def create_old_fixture(source, data):
    """Run only in the isolated subprocess loading the pinned old application."""
    import asyncio
    import socket

    def offline(event, args):
        if event == "socket.getaddrinfo" or (
            event == "socket.connect" and args[0].family in (socket.AF_INET, socket.AF_INET6)
        ):
            raise AssertionError("network access in offline fixture")

    sys.addaudithook(offline)
    sys.path[:0] = [str(source), str(source / "tests")]
    from app.version import VERSION
    from current_pipeline import engine_for, movie_subscription

    assert VERSION == "6.0.1"
    conn, engine = engine_for(data)
    with closing(conn) as db:
        subscription = dict(movie_subscription(), release_date="2026-01-01")
        engine.subscription_repo.add(subscription)
        task, created = engine.store.create_task(subscription)
        assert created
        context = engine._asset_delivery_context(task)
        transfer = engine.store.find_or_create_transfer(
            task["id"], "https://115.com/s/offline-fixture", "drive", context.transfer_target_dir
        )
        engine.store.update_transfer(
            transfer["id"],
            state="completed",
            receive_phase="completed",
            discovered_files_json='[{"id":"fixture-file"}]',
        )
        task = engine.store.set_fields(
            task["id"],
            state="pending_strm",
            cloud_file_id="fixture-file",
            transferred_cloud_file_id="fixture-file",
            cloud_path="/Media/fixture.mkv",
            pickcode="fixture-pick",
        )
        asyncio.run(engine._generate_strm(task))
        assert engine.store.get_task(task["id"])["state"] == "completed"

        # Durable unresolved directory request and cloud-operation journal: not
        # a second authorization to recreate the directory or re-run a move.
        with db:
            db.execute(
                "INSERT INTO cloud_directory_intent VALUES('drive','/fixture-pending','root',NULL,'2026-01-01',NULL)"
            )
            db.execute(
                "INSERT INTO organize_plan VALUES('old-plan','manual','fixture',1,'uncertain','/fixture-pending','{}','2026-01-01')"
            )
            db.execute(
                "INSERT INTO cloud_operation VALUES('old-op','old-plan','move','uncertain','{}','2026-01-01')"
            )
        with client_for(engine) as client:
            response = client.post("/upgrade-runs", json=PREVIEW)
            assert response.status_code == 200, response.text
            assert isinstance(client.get("/reviews").json(), list)
            # Establish the actual old responses used by the mixed-version UI tests.
            rejected = client.post("/upgrade-runs", json={**PREVIEW, "scopeMode": "all"})
            assert rejected.status_code == 422
            assert any(
                field["loc"] == ["body", "scopeMode"] and field["type"] == "extra_forbidden"
                for field in rejected.json()["detail"]
            )
            assert client.get("/upgrade-runs/page").status_code == 404
            assert isinstance(client.get("/upgrade-runs").json(), list)
        return response.json()


def new_preview(client):
    result = client.post(
        "/upgrade-runs",
        json={**PREVIEW, "scopeMode": "all", "operationId": OPERATION[:-1] + "2"},
    )
    assert result.status_code == 200, result.text
    return result.json()["id"]


def historical_source(tmp, git_dir):
    import pytest

    check = subprocess.run(
        ["git", "cat-file", "-e", BASELINE + "^{commit}"], cwd=git_dir, capture_output=True
    )
    if check.returncode:
        if os.getenv("AUTOMEDIA_REQUIRE_V601_BASELINE") == "1":
            pytest.fail(
                f"historical source {BASELINE} missing; fetch the pinned commit before running"
            )
        pytest.skip(
            "offline v6.0.1 source unavailable in shallow checkout; mandatory in candidate backend CI"
        )
    target = tmp / "legacy-source"
    target.mkdir()
    archive = subprocess.check_output(
        ["git", "archive", BASELINE, "app", "tests/current_pipeline.py"], cwd=git_dir
    )
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(target, filter="data")
    return target


def test_actual_v601_facts_survive_candidate_migration_and_restart(tmp_path, monkeypatch):
    from app.config import AppPaths
    from app.db import Database
    from app.services.strm import parse_signed_redirect_url
    from app.application.message_commands import read_receipt
    from app.services.episode_identity.manual_command import pack_operation_receipt

    ROOT = Path(__file__).resolve().parents[1]  # host-side pytest checkout only
    monkeypatch.syspath_prepend(str(ROOT / "tools"))
    from nas_migration import CHECKPOINT, migrate, preflight
    from nas_release import database_facts, migration_preserves_facts

    source = historical_source(tmp_path, ROOT)
    data = tmp_path / "fixture-data"
    data.mkdir()

    def child(stage, code_path, *extra):
        return json.loads(
            subprocess.check_output(
                [
                    sys.executable,
                    "-I",
                    str(Path(__file__).resolve()),
                    stage,
                    str(code_path),
                    str(data),
                    *extra,
                ],
                env={
                    "AUTOMEDIA_DATA_DIR": str(data),
                    "AUTOMEDIA_DISABLE_WORKER": "true",
                    "PYTHONUTF8": "1",
                },
                cwd=tmp_path,
            )
        )

    from tools.ux_image_rehearsal import evidence

    old = child("seed", source)
    original = evidence(data)
    assert original["previews"] == [old["id"]]
    for key, path in vars(AppPaths).copy().items():
        if isinstance(path, Path):
            monkeypatch.setattr(AppPaths, key, data if key == "ROOT" else data / path.name)

    source_db = AppPaths.DB
    backup = tmp_path / "read-only-evidence.sqlite"
    with closing(sqlite3.connect(source_db)) as db, closing(sqlite3.connect(backup)) as copy:
        db.backup(copy)
        assert db.execute("SELECT id FROM upgrade_run").fetchall() == [(old["id"],)]
        assert db.execute("SELECT subscription_id FROM player_subscription_id").fetchall() == [
            ("movie-sub",)
        ]
        path, digest = db.execute(
            "SELECT path,expected_sha256 FROM asset_delivery_receipt"
        ).fetchone()
        root = db.execute("SELECT id FROM asset_root").fetchone()[0]
    local = data / "media" / path
    signed = local.read_bytes()
    key_bytes = AppPaths.STRM_KEY.read_bytes()
    assert sha256(signed).hexdigest() == digest
    assert parse_signed_redirect_url(signed.decode()) == (
        "/Media/fixture.mkv",
        "fixture-pick",
        "drive",
    )

    revision = "c" * 40  # Synthetic target identity, never a published tag.
    columns, facts = database_facts(backup)
    with closing(sqlite3.connect(source_db)) as db:
        raw_before = tuple(db.iterdump())
    pre = preflight(data, revision, "v6.1.0")
    assert pre.state == "ready" and "v133_upgrade_rule_checks" in pre.pendingMigrations, (
        pre.model_dump()
    )
    with closing(sqlite3.connect(source_db)) as db:
        assert tuple(db.iterdump()) == raw_before
    assert not (data / CHECKPOINT).exists()
    assert migrate(data, revision, "v6.1.0").state == "succeeded"
    assert migration_preserves_facts(backup, source_db, columns, facts)

    def engine(conn):
        return SimpleNamespace(conn=conn, config=SimpleNamespace(inventory={"rootId": root}))

    with closing(Database.connect()) as conn, client_for(engine(conn)) as client:
        assert conn.execute("SELECT COUNT(*) FROM upgrade_rule_check").fetchone()[0] == 0
        # Old client, old operation id + old field omission => old receipt, not a new preview.
        replay = client.post("/upgrade-runs", json=PREVIEW)
        assert replay.status_code == 200 and replay.json() == old
        assert isinstance(client.get("/reviews").json(), list)
        assert read_receipt(conn, OPERATION) is None
        assert pack_operation_receipt(conn, "movie-sub", OPERATION) is None
        # New shape, same operation id is not permission to perform another command.
        assert client.post("/upgrade-runs", json={**PREVIEW, "scopeMode": "all"}).status_code == 409
        new = new_preview(client)
        assert new != old["id"]

    # A second cold process opens the *current* DB, including post-cutover business.
    # The evidence backup is never restored. Same-revision hold-container boots are a separate Docker CI gate.
    assert child("preview", ROOT) == new  # Same-id retry must return the original local preview.
    after = evidence(data)
    assert sorted(after["previews"]) == sorted([new, old["id"]])
    assert after["historical"] == original["historical"]
    restart = child("restart", ROOT, revision)
    assert restart["state"] == "succeeded" and restart["holdImage"].endswith(":hold-" + revision)
    assert not (data / CHECKPOINT).exists()
    assert evidence(data) == after
    with closing(Database.connect()) as conn, closing(sqlite3.connect(backup)) as initial:
        assert {r[0] for r in conn.execute("SELECT id FROM upgrade_run")} == {new, old["id"]}
        for table in (
            "subscription",
            "player_subscription_id",
            "asset_delivery_receipt",
            "transfer_job",
            "pipeline_task",
            "delivery_transfer_submit_guard",
            "cloud_operation",
            "organize_plan",
            "cloud_directory_intent",
            "upgrade_rule",
            "recycle_entry",
        ):
            sql = f"SELECT * FROM {table} ORDER BY rowid"
            assert list(map(tuple, conn.execute(sql))) == list(initial.execute(sql)), table
        assert conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert AppPaths.STRM_KEY.read_bytes() == key_bytes and local.read_bytes() == signed
    assert parse_signed_redirect_url(signed.decode()) == (
        "/Media/fixture.mkv",
        "fixture-pick",
        "drive",
    )


def test_dockerless_fixture_stages_and_image_command_contract(tmp_path):
    # Exercise the gate's fixture, byte/receipt comparisons and invocation contract;
    # the real read-only mount, image roles and supervisor binaries remain Docker CI's job.
    from tools.ux_image_rehearsal import check_recovery

    ROOT = Path(__file__).resolve().parents[1]  # never required by /fixture.py inside images
    legacy = historical_source(tmp_path, ROOT)
    data = tmp_path / "image-fixture"
    data.mkdir()
    revision = "d" * 40
    calls = []

    def local_stage(argv):
        assert argv[:4] == ["docker", "run", "--rm", "--network"] and argv[4] == "none"
        assert "--read-only" in argv and "1000:1001" in argv and "ALL" in argv
        i = argv.index("--entrypoint")
        assert argv[i + 1] == "python" and argv[i + 3] == "-I"
        image, program, *args = argv[i + 2], *argv[i + 4 :]
        calls.append((image, args[0]))
        readonly = args[0] == "--migration-preflight"
        assert f"{data}:/data:{'ro' if readonly else 'rw'}" in argv
        if program == "/fixture.py":
            assert any(arg.endswith(":/fixture.py:ro") for arg in argv)
            source = legacy if args[0] == "seed" else ROOT
            if source == legacy:
                assert f"{legacy}:/legacy:ro" in argv
            cli = [args[0], str(source), str(data)]
        else:
            assert program == "/opt/automedia/supervisor.py"
            cli = ["preflight" if readonly else "restart", str(ROOT), str(data), revision]
        return subprocess.check_output(
            [sys.executable, "-I", str(Path(__file__).resolve()), *cli],
            cwd=tmp_path,
            env={
                "AUTOMEDIA_DATA_DIR": str(data),
                "AUTOMEDIA_DISABLE_WORKER": "true",
                "PYTHONUTF8": "1",
            },
        )

    check_recovery(revision, legacy, local_stage, data)
    assert calls == [
        ("automedia:ci", "seed"),
        ("automedia:ci", "--migration-preflight"),
        ("automedia:ci", "--migrate"),
        ("automedia:ci", "preview"),
        ("automedia-hold:ci", "--migrate"),
        ("automedia:ci", "--migrate"),
    ]


if __name__ == "__main__":
    stage, code_path, data_dir, *params = sys.argv[1:]
    if stage == "seed":
        print(json.dumps(create_old_fixture(Path(code_path), Path(data_dir))))
    elif stage == "preview":
        sys.path.insert(0, code_path)
        from app.db import Database

        with closing(Database.connect()) as conn:
            root = conn.execute("SELECT id FROM asset_root").fetchone()[0]
            engine = SimpleNamespace(conn=conn, config=SimpleNamespace(inventory={"rootId": root}))
            with client_for(engine) as client:
                print(json.dumps(new_preview(client)))
    elif stage in ("restart", "preflight"):
        sys.path[:0] = [code_path, str(Path(code_path) / "tools")]
        from nas_migration import migrate, preflight

        operation = preflight if stage == "preflight" else migrate
        print(operation(Path(data_dir), params[0], "v6.1.0").model_dump_json())
    else:
        raise ValueError(stage)



def test_image_level_fixture_path_does_not_require_a_parent_checkout():
    # In both Docker images the read-only script is /fixture.py, not tests/...
    # Validate import-time behavior at that exact depth without needing Docker.
    path = Path(__file__)
    module = {"__name__": "offline_image_fixture", "__file__": "/fixture.py"}
    exec(compile(path.read_bytes(), "/fixture.py", "exec"), module)
    assert callable(module["create_old_fixture"])
