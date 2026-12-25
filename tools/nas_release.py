"""Switch only AutoMedia; recover with compatible code and the current data.

Run on the NAS after deploy-nas.sh has backed up and checked both images.
Compose, credentials and the data directory stay at their original paths.
"""
from __future__ import annotations

import argparse
from contextlib import closing, contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sqlite3
import subprocess
import time
import tempfile
from datetime import datetime, timedelta, timezone
from typing import Callable


SOURCE_DIRS = ("app", "WebFrontend", "tools", "docs", "tests", "contracts")
SOURCE_FILES = ("Dockerfile", ".dockerignore", "requirements.txt", "requirements-dev.txt", "README.md", "CLAUDE.md", "pyproject.toml")
READY = (
    "import json,urllib.request;"
    "assert json.load(urllib.request.urlopen('http://127.0.0.1:1158/readyz',timeout=2))['ready']"
)
MIGRATE = "from app.db import Database; Database.initialize()"


def isolated_probe_env() -> dict:
    return {**os.environ, "AUTOMEDIA_ADMIN_USERNAME": "probe-" + secrets.token_hex(8),
            "AUTOMEDIA_ADMIN_PASSWORD": secrets.token_urlsafe(32)}


class ReleaseBusy(RuntimeError):
    """A quiescence check failed before the next release phase could proceed."""

    def __init__(self, message, *, tasks=0, jobs=0, task_ids=(), job_ids=()):
        super().__init__(message)
        self.tasks = tasks
        self.jobs = jobs
        self.task_ids = task_ids
        self.job_ids = job_ids


def write_json(path: Path, value: dict) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
    temporary.replace(path)


def database_facts(path: Path, columns: dict | None = None) -> tuple[dict, dict]:
    """Hash existing columns, allowing additive migrations but no data rewrites."""
    def quote(name):
        return '"' + name.replace('"', '""') + '"'
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
        conn.execute("PRAGMA query_only=ON")
        if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok" or conn.execute("PRAGMA foreign_key_check").fetchall():
            raise RuntimeError("数据库完整性检查未通过")
        if columns is None:
            tables = [row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%' AND name!='schema_migration' ORDER BY name"
            )]
            columns = {table: [row[1] for row in conn.execute(f"PRAGMA table_info({quote(table)})")]
                       for table in tables}
        facts = {}
        for table, names in columns.items():
            fields = ",".join(map(quote, names))
            digest = hashlib.sha256()
            count = 0
            for row in conn.execute(f"SELECT {fields} FROM {quote(table)} ORDER BY {fields}"):
                digest.update(json.dumps(row, ensure_ascii=False, default=lambda value: {"bytes": value.hex()}).encode())
                digest.update(b"\n")
                count += 1
            facts[table] = {"sha256": digest.hexdigest(), "count": count}
    return columns, facts


def migration_preserves_facts(before_path: Path, after_path: Path, columns: dict, before: dict) -> bool:
    """Compare current facts against the original snapshot or exact replay of supported migrations."""
    retirement = "v86_retire_remote_inventory"
    retired_tables = {"emby_episode_snapshot", "emby_media_snapshot", "media_library_mapping", "media_server_instance"}
    with closing(sqlite3.connect(before_path.as_uri() + "?mode=ro", uri=True)) as old, \
            closing(sqlite3.connect(after_path.as_uri() + "?mode=ro", uri=True)) as new:
        try:
            old_versions = {row[0] for row in old.execute("SELECT version FROM schema_migration")}
            new_versions = {row[0] for row in new.execute("SELECT version FROM schema_migration")}
        except sqlite3.Error:
            old_versions, new_versions = set(), set()
        if retirement not in old_versions and retirement in new_versions:
            # Validate against an exact expected copy, not a table-change allowlist.
            if database_facts(before_path, columns)[1] != before:
                return False
            if old.execute("""SELECT 1 FROM pipeline_task WHERE completion_policy!='asset_delivery_v1'
                AND state NOT IN ('completed','adopted','cancelled') LIMIT 1""").fetchone():
                return False
            tables = {row[0] for row in new.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if tables & retired_tables:
                return False
            with tempfile.TemporaryDirectory(prefix="automedia-retirement-") as temporary:
                expected_path = Path(temporary) / "expected.sqlite"
                with closing(sqlite3.connect(expected_path)) as expected:
                    old.backup(expected)
                    with expected:
                        for table in retired_tables:
                            expected.execute('DROP TABLE IF EXISTS "' + table + '"')
                        expected.execute("DELETE FROM automation_schedule WHERE id='emby.sync'")
                        expected.execute("""UPDATE pipeline_task SET state='pending_delivery' WHERE completion_policy='asset_delivery_v1'
                            AND state IN ('pending_emby','awaiting_emby')""")
                        expected.execute("""UPDATE pipeline_task SET resume_state='pending_delivery' WHERE completion_policy='asset_delivery_v1'
                            AND resume_state IN ('pending_emby','awaiting_emby')""")
                        expected.execute("INSERT INTO schema_migration VALUES(?,?)", (retirement, datetime.now(timezone.utc).isoformat()))
                expected_columns = {table: names for table, names in columns.items() if table not in retired_tables}
                expected_facts = database_facts(expected_path, expected_columns)[1]
                return migration_preserves_facts(expected_path, after_path, expected_columns, expected_facts)
        cutover = "v117_episode_identity_cutover"
        job_retirement = "v118_retire_size_relay_jobs"
        replay_versions = [version for version in (cutover, job_retirement)
                           if version not in old_versions and version in new_versions]
        if replay_versions:
            from app.migrations import discover, run_post_v15_migrations
            if database_facts(before_path, columns)[1] != before:
                return False
            with tempfile.TemporaryDirectory(prefix="automedia-versioned-migration-") as directory:
                expected_path = Path(directory) / "expected.sqlite"
                retired = set()
                extra_tables = ()
                with closing(sqlite3.connect(expected_path)) as expected:
                    old.backup(expected)
                    expected.row_factory = sqlite3.Row
                    expected.execute("PRAGMA foreign_keys=ON")
                    later = {version for number, version, _ in discover() if number >= 117}
                    run_post_v15_migrations(expected, old_versions | later)
                    with expected:
                        expected.execute("BEGIN IMMEDIATE")
                        for version in replay_versions:
                            stamp = new.execute("SELECT applied_at FROM schema_migration WHERE version=?", (version,)).fetchone()[0]
                            if version == cutover:
                                from app.migrations.v117_episode_identity_cutover import replay
                                replay(expected, stamp)
                                retired = {"episode_identity_runtime", "episode_execution_scope"}
                                extra_tables = ("episode_index_source_coordinate", "episode_identity_review", "episode_cutover_request", "episode_cutover_owner",
                                                "episode_task_binding", "episode_external_alias", "episode_external_series",
                                                "episode_identity", "episode_series", "episode_index_snapshot",
                                                "episode_source_statement", "episode_source_statement_head")
                            else:
                                from app.migrations.v118_retire_size_relay_jobs import replay as replay_job_retirement
                                replay_job_retirement(expected, stamp)
                if any(new.execute("SELECT 1 FROM sqlite_master WHERE name=?", (table,)).fetchone() for table in retired):
                    return False
                expected_columns = {table: names for table, names in columns.items() if table not in retired}
                if job_retirement in replay_versions:
                    expected_columns["job_run"] = [*expected_columns["job_run"], "retired_at"]
                generated, _ = database_facts(expected_path)
                for name in extra_tables:
                    expected_columns[name] = generated[name]
                return database_facts(expected_path, expected_columns)[1] == database_facts(after_path, expected_columns)[1]

    after = database_facts(after_path, columns)[1]
    changed = {table for table in before if before[table] != after[table]}
    if changed - {"player_subscription_id"}:
        return False
    if columns.get("player_subscription_id") != [
        "id", "subscription_id", "year", "created_at",
    ]:
        return not changed
    with closing(sqlite3.connect(before_path.as_uri() + "?mode=ro", uri=True)) as old, \
            closing(sqlite3.connect(after_path.as_uri() + "?mode=ro", uri=True)) as new:
        version = ("v85_player_subscription_visibility",)
        try:
            if (old.execute("SELECT 1 FROM schema_migration WHERE version=?", version).fetchone()
                    or not new.execute("SELECT 1 FROM schema_migration WHERE version=?", version).fetchone()):
                return not changed
            existing = {row[0]: row for row in old.execute("SELECT id,subscription_id,year,created_at FROM player_subscription_id")}
            actual = {row[0]: row for row in new.execute("SELECT id,subscription_id,year,created_at FROM player_subscription_id")}
            if any(actual.get(identifier) != row for identifier, row in existing.items()):
                return False
            missing = {row[0] for row in old.execute("SELECT id FROM subscription")} - {row[1] for row in existing.values()}
            added = [row for identifier, row in actual.items() if identifier not in existing]
            if len(added) != len(missing) or {row[1] for row in added} != missing:
                return False
            if new.execute("SELECT 1 FROM subscription WHERE player_cancelled_at IS NOT NULL LIMIT 1").fetchone():
                return False
            sequence = old.execute("SELECT seq FROM sqlite_sequence WHERE name='player_subscription_id'").fetchone()
            issued = max(max(existing, default=0), int(sequence[0]) if sequence else 0)
            for identifier, _, year, created in added:
                if type(identifier) is not int or identifier <= issued or year is not None:
                    return False
                if datetime.fromisoformat(created).tzinfo is None:
                    return False
        except (sqlite3.Error, ValueError, TypeError):
            return False
    return True


def source_hashes(root: Path) -> dict:
    files = [path for folder in SOURCE_DIRS for path in (root / folder).rglob("*")]
    files.extend(root / name for name in SOURCE_FILES)
    if any(
        part.startswith("._") or part == ".DS_Store"
        for path in files for part in path.relative_to(root).parts
    ):
        raise RuntimeError("上传源码不能包含 macOS 辅助文件（AppleDouble/.DS_Store）")
    if any(path.is_symlink() for path in files):
        raise RuntimeError("上传源码不能包含符号链接")
    return {str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(files) if path.is_file() and "__pycache__" not in path.parts}


SEARCH_EXTERNAL_FIELDS = (
    "lease_until", "transfer_job_id", "cloud_file_id", "cloud_path", "pickcode",
    "delivery_reservation_id", "delivery_intent_id", "delivery_receipt_id", "drivemby_gate_json",
)


def untouched_search(task: dict) -> bool:
    return (task.get("state") == "pending_search"
            and all(field in task for field in SEARCH_EXTERNAL_FIELDS)
            and not any(task[field] for field in SEARCH_EXTERNAL_FIELDS))


def safe_held_search(task: dict) -> bool:
    """A held search without a lease or external work cannot run during cutover.

    Preserve its hold, schedule and history. The stopped-database check repeats
    this test before migration, so clearing a hold cannot race into a release.
    """
    return untouched_search(task) and (
        bool(task.get("delivery_hold_reason"))
        or task.get("episode_hold_reason") in {"unknown", "scheduled"}
    )


def safe_search_backoff(task: dict, *, now: datetime | None = None) -> bool:
    """Only untouched search backoff, at least five minutes away, is quiescent.

    Never move its schedule or release a lease. Both pre-stop and post-stop
    checks must pass; all other queued work keeps blocking the release.
    """
    if not untouched_search(task):
        return False
    try:
        following = datetime.fromisoformat(str(task.get("next_run_at") or ""))
        if following.tzinfo is None:
            return False
        return following > (now or datetime.now(timezone.utc)) + timedelta(minutes=5)
    except (TypeError, ValueError):
        return False


def safe_unselected_review(conn: sqlite3.Connection, task: dict) -> bool:
    """Awaiting a human pick is idle only when no write or provider request exists."""
    fields = (*SEARCH_EXTERNAL_FIELDS, "selected_candidate_id", "forced_candidate_id",
              "retry_transfer_id", "transferred_cloud_file_id", "organizer_intent_json",
              "organizer_proof_json", "local_strm_path", "strm_written_at", "strm_expected_sha256",
              "resume_state", "failure_stage", "failure_code", "completed_at", "emby_item_id")
    if (
        task.get("state") != "awaiting_selection"
        or task.get("completion_policy") != "asset_delivery_v1"
        or any(field not in task or task[field] is not None for field in fields)
    ):
        return False
    # Task pointers may be clear even when an older linked operation still
    # owns the task. Require a candidate that has never been selected, and
    # fail closed if the installed database cannot prove absence of effects.
    probes = (
        "SELECT 1 FROM resource_candidate WHERE task_id=:task AND selected IS NOT 0",
        "SELECT 1 FROM transfer_job_task WHERE task_id=:task",
        "SELECT 1 FROM delivery_reservation WHERE owner_task_id=:task",
        "SELECT 1 FROM delivery_reservation_claim WHERE task_id=:task",
        "SELECT 1 FROM episode_transfer_submission WHERE task_id=:task",
        "SELECT 1 FROM local_mutation_intent WHERE owner_id=:task",
        "SELECT 1 FROM artifact_write_claim WHERE task_id=:task",
        "SELECT 1 FROM asset_delivery_receipt WHERE task_id=:task",
        "SELECT 1 FROM completed_transfer_recovery WHERE task_id=:task",
        "SELECT 1 FROM episode_cutover_owner WHERE task_id=:task",
        """SELECT 1 FROM resource_fetch_waiter w JOIN resource_fetch_job j ON j.id=w.job_id
           WHERE w.task_id=:task AND j.state IN ('pending','running')""",
    )
    try:
        params = {"task": task["id"]}
        return bool(conn.execute(
            "SELECT 1 FROM resource_candidate WHERE task_id=:task AND selected=0 LIMIT 1", params,
        ).fetchone()) and not any(conn.execute(query+" LIMIT 1", params).fetchone() for query in probes)
    except (sqlite3.OperationalError, KeyError):
        return False


def safe_scheduled_job(job: dict, *, now: datetime | None = None) -> bool:
    """A future job with no active work can keep its schedule across a release."""
    inventory_wait = (job.get("kind"), job.get("state"), job.get("stage")) == (
        "subscription_reconcile", "waiting_retry", "inventory",
    ) and bool(job.get("failure_code")) and not job.get("cancel_requested")
    if ((job.get("state") != "queued" and not inventory_wait)
            or not {"started_at", "lease_until", "next_run_at"} <= job.keys()
            or job["lease_until"]):
        return False
    # Telegram sync defers with its cursor saved and its worker lease released.
    if job["started_at"] and not inventory_wait and (job.get("kind"), job.get("stage")) != ("telegram_sync", "sync"):
        return False
    try:
        following = datetime.fromisoformat(str(job["next_run_at"] or ""))
        return (following.tzinfo is not None
                and following > (now or datetime.now(timezone.utc)) + timedelta(minutes=5))
    except (TypeError, ValueError):
        return False


def require_idle(conn: sqlite3.Connection, *, migrating_episode_tasks: bool = False,
                 retiring_job_kind: str | None = None, preserve_unleased_transfers: bool = False,
                 preserve_paused_transfers: bool = False):
    conn.row_factory = sqlite3.Row
    def blockers(query, safe):
        count, ids = 0, []
        for row in conn.execute(query):
            item = dict(row)
            if safe(item):
                continue
            count += 1
            key = item.get("id")
            if len(ids) < 5 and isinstance(key, str) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", key):
                ids.append(key)
        return count, ids

    def paused_transfer(row):
        return (preserve_paused_transfers and row.get("state") == "transferring"
                and row.get("delivery_hold_reason") and "lease_until" in row and row["lease_until"] is None
                and row.get("transfer_job_id") and conn.execute(
                    "SELECT 1 FROM transfer_job WHERE id=? AND state='completed' AND receive_phase='completed'",
                    (row["transfer_job_id"],),
                ).fetchone() is not None)

    tasks, task_ids = blockers("SELECT * FROM pipeline_task WHERE state NOT IN "
                               "('completed','adopted','cancelled','failed','waiting_resource')",
                               lambda row: safe_search_backoff(row) or safe_held_search(row) or safe_unselected_review(conn, row) or paused_transfer(row) or (
                                   preserve_unleased_transfers and row.get("state") == "transferring"
                                   and row.get("failure_code") == "file_not_matched"
                                   and "lease_until" in row and row["lease_until"] is None) or (
                                   migrating_episode_tasks and row.get("media_kind") == "tv"
                                   and row.get("completion_policy") == "asset_delivery_v1"
                                   and row.get("state") in (
                                       "pending_search", "searching", "pending_transfer", "transferring", "awaiting_selection",
                                       "pending_organize", "organizing", "pending_strm", "generating_strm",
                                       "pending_delivery", "awaiting_delivery")))
    jobs, job_ids = blockers(
        "SELECT * FROM job_run WHERE state IN ('running','queued','waiting_retry')",
        lambda row: (retiring_job_kind is not None and row.get("kind") == retiring_job_kind)
        or safe_scheduled_job(row),
    )
    # An older runtime cannot understand a durable manual-wash reservation.
    # Do not switch/rollback while a batch still owns any target, even if
    # there is no legacy job or external transfer yet.
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='wash_member'").fetchone():
        wash_jobs, wash_ids = blockers(
            "SELECT DISTINCT batch_id AS id FROM wash_member WHERE state IN ('queued','running','waiting','review') OR reason IN ('original_request_unconfirmed','original_receipt_unconfirmed') ORDER BY id",
            lambda _row: False,
        )
        jobs += wash_jobs
        job_ids = (job_ids + wash_ids)[:5]
    if tasks or jobs:
        raise ReleaseBusy("存在在途任务或排队作业，未开始切换", tasks=tasks, jobs=jobs,
                          task_ids=task_ids, job_ids=job_ids)


class Release:
    def __init__(self, backup: Path, *, progress: Callable[[str, str], None] | None = None):
        self.progress = progress or (lambda _stage, _message: None)
        self.backup = backup.resolve()
        self.control = json.loads((self.backup / "release.json").read_text())
        self.root = Path(self.control["root"])
        self.staging = Path(self.control["staging"])
        self.container = self.control["container"]
        self.state_path = self.backup / "state.json"

    @contextmanager
    def exclusive(self):
        with (self.root / ".release.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError("已有发布或恢复正在执行") from None
            try:
                from compose_file import recover
                recover(self.root)
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def run(self, args: list[str], **kwargs):
        with (self.backup / "release.log").open("a") as output:
            return subprocess.run(args, check=True, stdout=output, stderr=subprocess.STDOUT, **kwargs)

    def inspect(self, name: str) -> dict:
        return json.loads(subprocess.check_output(["docker", "inspect", name]))[0]

    def compose(self, *args: str):
        return self.run(["docker", "compose", "-f", str(self.root / "docker-compose.yml"),
                         "--env-file", str(self.root / ".env"), *args])

    def ready(self):
        for _ in range(45):
            if subprocess.run(["docker", "exec", self.container, "python", "-c", READY],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
                return
            time.sleep(1)
        raise RuntimeError("主服务未就绪，详情保留在本批日志中")

    def require_idle(self, *, migrating_episode_tasks: bool = False, retiring_job_kind: str | None = None,
                     preserve_paused_transfers: bool = False):
        with closing(sqlite3.connect((self.root / "data/automedia.sqlite").as_uri() + "?mode=ro", uri=True)) as conn:
            conn.execute("PRAGMA query_only=ON")
            require_idle(conn, migrating_episode_tasks=migrating_episode_tasks, retiring_job_kind=retiring_job_kind,
                         preserve_paused_transfers=preserve_paused_transfers)

    def use_image(self, image: str):
        self.run(["docker", "image", "tag", image, self.control["alias"]])
        self.compose("up", "-d", "--no-build", "--no-deps", "--force-recreate", "automedia")
        self.ready()
        if self.inspect(self.container)["Image"] != image:
            raise RuntimeError("实际运行镜像与本批固定镜像不一致")

    def probe_name(self) -> str:
        return "automedia-probe-" + hashlib.sha256(str(self.backup).encode()).hexdigest()[:16]

    def cleanup_probe(self) -> None:
        name = self.probe_name()
        try:
            metadata = self.inspect(name)
        except (OSError, subprocess.CalledProcessError):
            return
        labels = metadata.get("Config", {}).get("Labels") or {}
        if labels.get("automedia.release.batch") != str(self.backup):
            raise RuntimeError("隔离探针名称已被其他容器使用，拒绝删除")
        self.run(["docker", "rm", "-f", name])

    def recover(self):
        self.cleanup_probe()
        state = json.loads(self.state_path.read_text())
        if state.get("stop_started") and not state.get("switch_started"):
            if self.inspect(self.container)["Image"] != self.control["base_image"]:
                raise RuntimeError("停机后生产镜像已变化，请核对现状")
            self.compose("start", "automedia")
            self.ready()
            state.update(phase="verified", stop_started=False)
            write_json(self.state_path, state)
            return {"recovered": True, "image": self.control["base_image"], "data_rewound": False}
        if not state.get("switch_started"):
            if not state.get("backup_started") or state.get("verified"):
                raise RuntimeError("本批尚未开始切换，无需恢复")
            if self.inspect(self.container)["Image"] != self.control["base_image"]:
                raise RuntimeError("备份中断后镜像发生变化，请先核对现状")
            self.compose("start", "automedia")
            self.ready()
            return {"recovered": True, "image": self.control["base_image"], "data_rewound": False}
        # Never move, copy or restore data here. It may contain newer receipts.
        self.use_image(self.control["recovery_image"])
        state.update(phase="compatible_recovery", data_rewound=False)
        write_json(self.state_path, state)
        return {"recovered": True, "image": self.control["recovery_image"], "data_rewound": False}

    def offline(self, image: str, data: Path, code: str):
        self.run(["docker", "run", "--rm", "--network", "none", "--read-only",
                  "--tmpfs", "/tmp:rw,nosuid,nodev,size=512m", "-e", "AUTOMEDIA_DATA_DIR=/data", "-e", "AUTOMEDIA_DISABLE_WORKER=true",
                  "-v", f"{data}:/data", "--entrypoint", "python", image, "-c", code])

    def probe(self, image: str, data: Path, media: Path, *, hold: bool):
        role = "recovery-data" if hold else "candidate-data"
        expected = self.backup / role
        if data.resolve() != expected or data != expected or data.is_symlink() or not data.is_dir():
            raise RuntimeError("隔离验收只能使用本批独立的候选或恢复副本")
        # Docker receives dedicated random test credentials by environment, never CLI
        # values or a retained .env. The operational .env credentials are overridden.
        probe_env = isolated_probe_env()
        name = self.probe_name()
        args = ["docker", "run", "-d", "--name", name, "--network", "none", "--read-only",
                "--label", "automedia.release.batch=" + str(self.backup),
                "--tmpfs", "/tmp:rw,nosuid,nodev,size=512m", "--env-file", str(self.root / ".env"), "-e", "AUTOMEDIA_DISABLE_WORKER=true",
                "-e", "AUTOMEDIA_ADMIN_USERNAME", "-e", "AUTOMEDIA_ADMIN_PASSWORD", "-e", "AUTOMEDIA_PROBE_COPY=" + role,
                "-e", "AUTOMEDIA_COOKIE_SECURE=false", "-e", "AUTOMEDIA_DATA_DIR=/data", "-e", "PYTHONPATH=/app", "-v", f"{data}:/data",
                "-v", f"{media}:/media:ro", "-v", f"{self.backup}:/release:ro",
                "--entrypoint", "python", image, "/release/nas_offline_boot.py"]
        created = False
        try:
            self.run(args, env=probe_env)
            created = True
            for _ in range(45):
                if subprocess.run(["docker", "exec", name, "python", "-c", READY],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0:
                    break
                time.sleep(1)
            else:
                raise RuntimeError("隔离容器未就绪")
            self.run(["docker", "exec", name, "python", "/release/nas_release_probe.py",
                      "hold" if hold else "candidate"])
        finally:
            if created:
                self.cleanup_probe()

    def verify(self, media: Path):
        state = json.loads(self.state_path.read_text())
        if state.get("backup_started"):
            raise RuntimeError("本批备份已开始，不能覆盖；请使用新批次")
        if source_hashes(self.staging) != self.control["source_hashes"]:
            raise RuntimeError("上传源码已变化，请准备新批次")
        self.require_idle()
        self.progress('image_backup', '备份恢复镜像')
        self.run(["docker", "image", "save", "-o", str(self.backup / "recovery-images.tar"),
                  self.control["base_image"], self.control["candidate_image"], self.control["recovery_image"]])
        state.update(backup_started=True)
        write_json(self.state_path, state)
        try:
            self.progress('data_backup', '备份数据')
            self.compose("stop", "automedia")
            self.require_idle()
            shutil.copytree(self.root / "data", self.backup / "data", symlinks=True)
            columns, facts = database_facts(self.root / "data/automedia.sqlite")
            if database_facts(self.backup / "data/automedia.sqlite", columns)[1] != facts:
                raise RuntimeError("停机备份与正式数据不一致")
            source = self.backup / "source"
            source.mkdir(mode=0o700)
            names = ("docker-compose.yml", ".env") if self.control.get("deployment_mode") == "image" else (
                *SOURCE_DIRS, *SOURCE_FILES, "docker-compose.yml", ".env", "deploy")
            for name in names:
                path = self.root / name
                if path.is_dir():
                    shutil.copytree(path, source / name, symlinks=True,
                                    ignore=shutil.ignore_patterns("node_modules", "__pycache__"))
                elif path.is_file():
                    shutil.copy2(path, source / name)
        finally:
            self.compose("start", "automedia")
            self.ready()
        write_json(self.backup / "backup-facts.json", {"columns": columns, "facts": facts})
        trial = self.backup / "candidate-data"
        self.progress('candidate_migration', '验证副本迁移')
        shutil.copytree(self.backup / "data", trial, symlinks=True)
        self.offline(self.control["candidate_image"], trial, MIGRATE)
        if not migration_preserves_facts(self.backup / "data/automedia.sqlite", trial / "automedia.sqlite", columns, facts):
            raise RuntimeError("副本迁移改动既有字段，禁止切换")
        recovery_data = self.backup / "recovery-data"
        shutil.copytree(trial, recovery_data, symlinks=True)
        self.progress('normal_probe', '验证正常镜像')
        self.probe(self.control["candidate_image"], trial, media, hold=False)
        self.progress('hold_probe', '验证恢复镜像')
        self.probe(self.control["recovery_image"], recovery_data, media, hold=True)
        if source_hashes(self.staging) != self.control["source_hashes"]:
            raise RuntimeError("验收期间上传源码已变化")
        state.update(phase="verified", verified=True, source_hashes=self.control["source_hashes"])
        write_json(self.state_path, state)
        return {"verified": True, "backup": str(self.backup), "old_table_facts_preserved": len(facts)}

    def install_sources(self):
        previous = self.backup / "previous-source"
        previous.mkdir(mode=0o700, exist_ok=True)
        # The controller mounts work/ and production/ separately. Even on one
        # host filesystem rename() across those bind mounts fails with EXDEV.
        # Copy first, verify the complete payload, then promote only within the
        # production mount. Data, credentials and Compose are never included.
        local = Path(tempfile.mkdtemp(prefix=".release-source-", dir=self.root))
        payload, displaced = local / "incoming", local / "displaced"
        payload.mkdir(mode=0o700)
        displaced.mkdir(mode=0o700)
        write_json(self.backup / "source-install.json", {"working": str(local)})
        for name in (*SOURCE_DIRS, *SOURCE_FILES):
            incoming = self.staging / name
            if not incoming.exists():
                continue
            if incoming.is_symlink():
                raise RuntimeError("源码入口不能是符号链接")
            if incoming.is_dir():
                shutil.copytree(incoming, payload / name, symlinks=True)
            else:
                shutil.copy2(incoming, payload / name)
        if source_hashes(payload) != self.control["source_hashes"]:
            raise RuntimeError("容器内复制后的源码摘要不符，禁止切换")
        for name in (*SOURCE_DIRS, *SOURCE_FILES):
            incoming, destination, saved = payload / name, self.root / name, previous / name
            if not incoming.exists():
                continue
            if destination.is_symlink():
                raise RuntimeError("源码入口不能是符号链接")
            if destination.exists():
                if saved.exists():
                    raise RuntimeError("本批源码已切换，不能重复应用")
                if destination.is_dir():
                    shutil.copytree(destination, saved, symlinks=True)
                else:
                    shutil.copy2(destination, saved)
                destination.rename(displaced / name)
            try:
                incoming.rename(destination)
            except BaseException:
                if (displaced / name).exists():
                    (displaced / name).rename(destination)
                raise
        shutil.rmtree(local)

    def switch(self):
        state = json.loads(self.state_path.read_text())
        if state.get("switch_started"):
            raise RuntimeError("本批已开始切换，请使用 recover 核对恢复")
        if not state.get("verified") or source_hashes(self.staging) != state["source_hashes"]:
            raise RuntimeError("候选尚未验收或上传源码已变化")
        # Deployment configuration changes need their own reviewed release.
        for name in ("docker-compose.yml", ".env"):
            if (self.root / name).read_bytes() != (self.staging / name).read_bytes():
                raise RuntimeError("本工具只发布代码；Compose 或环境变更需单独发布")
        if self.inspect(self.container)["Image"] != self.control["base_image"]:
            raise RuntimeError("生产镜像已变化，需重新准备本批")
        self.require_idle()
        state.update(phase="stopping", stop_started=True)
        write_json(self.state_path, state)
        try:
            self.progress('cutover_backup', '准备切换')
            self.compose("stop", "automedia")
            self.require_idle()
            cutover = self.backup / "cutover-data"
            shutil.copytree(self.root / "data", cutover, symlinks=True)
            columns, before = database_facts(self.root / "data/automedia.sqlite")
            if database_facts(cutover / "automedia.sqlite", columns)[1] != before:
                raise RuntimeError("停机数据副本与正式数据不一致")
            write_json(self.backup / "cutover-facts.json", {"columns": columns, "facts": before})
            state.update(phase="migrating", switch_started=True)
            write_json(self.state_path, state)
            self.progress('migration', '迁移当前数据')
            self.offline(self.control["candidate_image"], self.root / "data", MIGRATE)
            if not migration_preserves_facts(cutover / "automedia.sqlite", self.root / "data/automedia.sqlite", columns, before):
                raise RuntimeError("迁移改动既有字段，已转入兼容恢复")
            if self.control.get("deployment_mode") != "image":
                self.install_sources()
            self.progress('startup', '启动并检查服务')
            self.use_image(self.control["candidate_image"])
            state.update(phase="candidate_ready", data_rewound=False)
            write_json(self.state_path, state)
        except BaseException:
            write_json(self.backup / "failure-state.json", state)
            try:
                self.recover()
            except BaseException as recovery_error:
                raise RuntimeError("切换及兼容恢复均未完成；保留当前数据，请检查本批日志") from recovery_error
            raise
        return {"ready": True, "image": self.control["candidate_image"], "backup": str(self.backup)}


def validate_image_role(metadata: dict, *, hold: bool) -> None:
    """Probe overrides must not hide a recovery image that starts workers."""
    environment = dict(entry.split("=", 1) for entry in metadata.get("Config", {}).get("Env", [])
                       if "=" in entry)
    flags = {
        "AUTOMEDIA_ASSET_DELIVERY_HOLD": {"1", "true"},
        "AUTOMEDIA_PLAYER_SUBSCRIPTIONS_HOLD": {"1", "true", "yes"},
        "AUTOMEDIA_DISABLE_WORKER": {"1", "true", "yes"},
    }
    for name, true_values in flags.items():
        enabled = environment.get(name, "").lower() in true_values
        if hold and not enabled:
            raise RuntimeError("兼容暂停镜像未内置 " + name)
        if not hold and enabled:
            raise RuntimeError("正常候选镜像仍处于暂停状态: " + name)


def deployment_alias(root: Path, container: str, current: dict) -> str:
    """Compose owns the mutable tag; containers may have been pinned by ID."""
    from nas_compose_guard import render
    service = render(root / "docker-compose.yml", root).get("services", {}).get("automedia", {})
    alias = service.get("image")
    if (not isinstance(alias, str) or not alias or len(alias) > 512
            or alias.startswith(("sha256:", "-")) or "@" in alias
            or any(char.isspace() or ord(char) < 32 for char in alias)):
        raise RuntimeError("Compose 需要可切换的镜像标签，不能直接引用摘要")
    if service.get("container_name", container) != container:
        raise RuntimeError("Compose 主服务容器与当前发布目标不一致")
    metadata = json.loads(subprocess.check_output(["docker", "image", "inspect", alias]))[0]
    if metadata["Id"] != current["Image"]:
        raise RuntimeError("Compose 主服务镜像标签与运行镜像不一致，请先核对现状")
    return alias


def prepare(root: Path, staging: Path, backup: Path, candidate: str, recovery: str, container: str = "automedia"):
    """Freeze images before any production stop; backups are never pruned."""
    root, staging, backup = root.resolve(), staging.resolve(), backup.resolve()
    if root == Path("/") or any(a == b or a.is_relative_to(b) or b.is_relative_to(a)
                               for a, b in ((root, staging), (root, backup), (staging, backup))):
        raise RuntimeError("运行、上传和备份目录必须互不包含")
    if backup.exists():
        raise RuntimeError("本批备份目录已存在，不能覆盖")
    current = json.loads(subprocess.check_output(["docker", "inspect", container]))[0]
    if not current["State"]["Running"]:
        raise RuntimeError("主服务未运行，请先核对现状")
    alias = deployment_alias(root, container, current)
    images = {}
    for label, image in (("candidate_image", candidate), ("recovery_image", recovery)):
        metadata = json.loads(subprocess.check_output(["docker", "image", "inspect", image]))[0]
        validate_image_role(metadata, hold=label == "recovery_image")
        images[label] = metadata["Id"]
    backup.mkdir(parents=True, mode=0o700)
    control = {"root": str(root), "staging": str(staging), "container": container,
               "base_image": current["Image"], "alias": alias,
               "source_hashes": source_hashes(staging), "deployment_mode": "image", **images}
    write_json(backup / "release.json", control)
    write_json(backup / "state.json", {"phase": "prepared", "switch_started": False})
    shutil.copy2(Path(__file__), backup / "nas_release.py")
    # Both scripts run inside the candidate and its matching hold image.
    # Their API contract can differ from the installed controller's.
    for name in ("nas_release_probe.py", "nas_offline_boot.py"):
        relative = f"tools/{name}"
        expected = control["source_hashes"].get(relative)
        if expected is None:
            raise RuntimeError(f"候选发布包缺少 {relative}")
        probe = backup / name
        shutil.copy2(staging / relative, probe)
        if hashlib.sha256(probe.read_bytes()).hexdigest() != expected:
            raise RuntimeError(f"候选发布包验收脚本已变化：{relative}")
    shutil.copy2(Path(__file__).with_name("compose_file.py"), backup / "compose_file.py")
    shutil.copy2(Path(__file__).with_name("nas_compose_guard.py"), backup / "nas_compose_guard.py")
    runtime = {str(path.relative_to(staging)): hashlib.sha256(path.read_bytes()).hexdigest()
               for path in sorted((staging / "app").rglob("*.py"))}
    runtime.update({str(path.relative_to(staging)): hashlib.sha256(path.read_bytes()).hexdigest()
                    for path in sorted((staging / "WebFrontend/dist").rglob("*")) if path.is_file()})
    if not (staging / "app/main.py").is_file() or not (staging / "WebFrontend/dist/index.html").is_file():
        raise RuntimeError("上传目录缺少运行源码或前端构建")
    write_json(backup / "runtime-files.json", runtime)
    return control


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("prepare", "verify", "switch", "recover"))
    parser.add_argument("--backup", required=True, type=Path)
    parser.add_argument("--root", type=Path)
    parser.add_argument("--staging", type=Path)
    parser.add_argument("--candidate")
    parser.add_argument("--recovery-image")
    parser.add_argument("--container-name", default="automedia")
    parser.add_argument("--media-root", type=Path)
    args = parser.parse_args()
    if args.phase == "prepare":
        if not all((args.root, args.staging, args.candidate, args.recovery_image)):
            parser.error("prepare 需要 --root、--staging、--candidate 和 --recovery-image")
        result = prepare(args.root, args.staging, args.backup, args.candidate, args.recovery_image, args.container_name)
    else:
        release = Release(args.backup)
        with release.exclusive():
            if args.phase == "verify":
                if not args.media_root or not args.media_root.is_dir():
                    parser.error("verify 需要已有的 --media-root")
                result = release.verify(args.media_root.resolve())
            else:
                result = release.switch() if args.phase == "switch" else release.recover()
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
