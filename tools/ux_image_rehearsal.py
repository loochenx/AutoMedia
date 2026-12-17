"""CI-only: exercise the two real image migration CLIs on one disposable v6.0.1 DB.

Never accepts a database path to rehearse against. No runtime worker or provider.
The application historical fixture driver must not be shipped in either image.
"""

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile


def evidence(data):
    """Read only, between stopped processes. Compare facts rather than volatile DB bytes."""
    db_file = data / "automedia.sqlite"
    # Don't create journals as root in the container UID's data directory.
    wal = data / "automedia.sqlite-wal"
    assert not wal.exists() or wal.stat().st_size == 0, "database is not quiescent"
    with closing(sqlite3.connect(db_file.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        assert db.execute("PRAGMA quick_check").fetchone() == ("ok",)
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        facts = {}
        for table in (
            "subscription",
            "player_subscription_id",
            "pipeline_task",
            "transfer_job",
            "asset_delivery_receipt",
            "organize_plan",
            "cloud_operation",
            "cloud_directory_intent",
        ):
            rows = db.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
            assert rows, table
            facts[table] = hashlib.sha256(repr(rows).encode()).hexdigest()
        receipt = db.execute("SELECT path,expected_sha256 FROM asset_delivery_receipt").fetchone()
        signed = (data / "media" / receipt[0]).read_bytes()
        assert hashlib.sha256(signed).hexdigest() == receipt[1]
        facts["strm"] = receipt[1]
        facts["key"] = hashlib.sha256((data / "strm-sign.key").read_bytes()).hexdigest()
        previews = [row[0] for row in db.execute("SELECT id FROM upgrade_run ORDER BY id")]
        commands = dict(
            db.execute("SELECT id,digest||':'||response FROM resource_command ORDER BY id")
        )
        assert commands and previews
        return {"historical": facts, "previews": previews, "commands": commands}


def check_recovery(revision, legacy, invoke, data):
    normal, hold = "automedia:ci", "automedia-hold:ci"
    driver = Path(__file__).resolve().parents[1] / "tests" / "test_ux_v601_cold_recovery.py"

    def run(image, program, *args, readonly=False, fixture=False):
        options = [
            "--rm",
            "--network",
            "none",
            "--read-only",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges:true",
            "--tmpfs",
            "/tmp:mode=1777",
            "--user",
            "1000:1001",
            "-v",
            f"{data}:/data:{'ro' if readonly else 'rw'}",
        ]
        if fixture:
            options += ["-v", f"{driver}:/fixture.py:ro"]
            if args[0] == "seed":
                options += ["-v", f"{legacy}:/legacy:ro"]
        return json.loads(
            invoke(
                ["docker", "run", *options, "--entrypoint", "python", image, "-I", program, *args]
            )
        )

    cli = "/opt/automedia/supervisor.py"

    def validated(report, expected):
        assert report["state"] == expected and report["targetRevision"] == revision, report
        assert report["holdImage"].endswith(":hold-" + revision), report
        return report

    old = run(normal, "/fixture.py", "seed", "/legacy", "/data", fixture=True)["id"]
    db = data / "automedia.sqlite"
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",)
    initial = evidence(data)
    assert initial["previews"] == [old] and len(initial["commands"]) == 1
    before = db.read_bytes()
    pre = validated(run(normal, cli, "--migration-preflight", readonly=True), "ready")
    assert "v133_upgrade_rule_checks" in pre["pendingMigrations"]
    assert db.read_bytes() == before and not (data / ".automedia-migration-receipt.json").exists()
    validated(run(normal, cli, "--migrate"), "succeeded")
    assert evidence(data) == initial

    new = run(normal, "/fixture.py", "preview", "/app", "/data", fixture=True)
    after = evidence(data)
    assert new != old and after["previews"] == sorted([old, new]) and len(after["commands"]) == 2
    assert after["historical"] == initial["historical"]
    assert initial["commands"].items() <= after["commands"].items()
    for image in (hold, normal):
        validated(run(image, cli, "--migrate"), "succeeded")
        assert not (data / ".automedia-migration").exists()
        assert evidence(data) == after
    print(
        f"v6.0.1 -> {revision[:12]} -> compatible hold -> normal: retained both previews, historical evidence and command receipts"
    )


def main(legacy, revision):
    if (
        not re.fullmatch("[a-f0-9]{40}", revision)
        or not (legacy / "tests/current_pipeline.py").is_file()
    ):
        raise ValueError("expected verified historical source and candidate SHA")
    with tempfile.TemporaryDirectory(prefix="automedia-ux-images-") as folder:
        data = Path(folder) / "data"
        data.mkdir(mode=0o700)
        # CI runs this wrapper with sudo. The only writable mount is disposable.
        os.chown(data, 1000, 1001)
        check_recovery(revision, legacy.resolve(), subprocess.check_output, data)


if __name__ == "__main__":
    main(Path(sys.argv[1]), sys.argv[2])
