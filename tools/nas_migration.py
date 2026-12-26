"""Preflight and resume cold database migrations with the target image's code."""

from collections.abc import Callable
from contextlib import closing
import errno
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile

from app.config import AppPaths
from app.contracts.system_updates import NasMigrationCode, NasMigrationReport, NasMigrationStage, UpdateBlockers
from app.db import Database
from app.migrations import discover
from app.migrations.v117_episode_identity_cutover import VERSION as cutover_version
from app.migrations.v118_retire_size_relay_jobs import RETIRED_JOB_KIND, VERSION as retirement_version
from app.update_channel import NAS_MIGRATION_RECEIPT, read_channel_file
from code_update import sync_dir
from nas_release import ReleaseBusy, database_facts, migration_preserves_facts, require_idle
from release_catalog import REPOSITORY
from update_owner import atomic_json, now

CHECKPOINT = ".automedia-migration"
LEGACY_TELEGRAM = {"v12_telegram_source", "v13_telegram_resource"}
CURRENT_TELEGRAM = {"v12_resource_catalog", "v13_telegram_sources"}


class MigrationError(RuntimeError):
    def __init__(self, code: NasMigrationCode):
        super().__init__(code)
        self.code = code


def _report(revision: str, version: str) -> NasMigrationReport:
    return NasMigrationReport(
        targetRevision=revision, targetVersion=version, holdImage=f"{REPOSITORY}:hold-{revision}",
        state="running", stage="inspect", tasks=0, jobs=0, blockers=UpdateBlockers(), updatedAt=now(),
        nextStep="retry_target",
    )


def _failure(report: NasMigrationReport, error: Exception) -> None:
    report.state = "failed"
    if isinstance(error, ReleaseBusy):
        report.state, report.code, report.nextStep = "blocked", "busy", "retry_target"
        report.tasks, report.jobs = error.tasks, error.jobs
        report.blockers = UpdateBlockers(taskIds=list(error.task_ids), jobIds=list(error.job_ids))
    elif isinstance(error, MigrationError):
        report.code, report.nextStep = error.code, "review_required"
    elif (isinstance(error, OSError) and error.errno == errno.ENOSPC) or (
        getattr(error, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL
    ):
        report.code = "storage_full"
    elif isinstance(error, PermissionError):
        report.code = "permission_denied"
    else:
        report.code = "database_unreadable" if report.stage == "inspect" else "migration_failed"
        report.nextStep = "review_required"


def _versions(conn: sqlite3.Connection) -> set[str]:
    return {row[0] for row in conn.execute("SELECT version FROM schema_migration")}


def _target(applied: set[str]) -> set[str]:
    with closing(sqlite3.connect(":memory:")) as schema:
        schema.row_factory = sqlite3.Row
        Database.run_migrations(schema)
        expected = _versions(schema)
    aliases = {getattr(module, "LEGACY_VERSION", None) for _, _, module in discover()}
    if CURRENT_TELEGRAM <= applied:
        aliases.update(LEGACY_TELEGRAM)
    if applied - expected - aliases:
        raise MigrationError("database_requires_newer_image")
    return expected | applied


def _database(data: Path) -> Path:
    path = data / "automedia.sqlite"
    if not path.exists() and (data / "mediaauto.sqlite").exists():
        raise MigrationError("legacy_database")
    return path


def _readonly(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)


def _manifest(pending: Path, revision: str) -> tuple[Path, dict]:
    original = pending / "before.sqlite"
    try:
        manifest = json.loads(read_channel_file(pending, "target.json", 65536))
        with original.open("rb") as stream:
            if manifest["revision"] != revision or manifest["before"] != hashlib.file_digest(stream, "sha256").hexdigest():
                raise MigrationError("migration_checkpoint_mismatch")
        if not isinstance(manifest["versions"], list) or any(not isinstance(v, str) for v in manifest["versions"]):
            raise MigrationError("migration_checkpoint_mismatch")
    except (FileNotFoundError, KeyError, TypeError, ValueError) as error:
        raise MigrationError("migration_checkpoint_mismatch") from error
    return original, manifest


def _candidate(
    live: sqlite3.Connection, original: Path, candidate: Path, target: set[str],
    phase: Callable[[NasMigrationStage], None],
) -> None:
    phase("snapshot")
    with closing(sqlite3.connect(original)) as before, closing(sqlite3.connect(candidate)) as after:
        live.backup(before)
        before.backup(after)
        phase("candidate")
        after.row_factory = sqlite3.Row
        after.execute("PRAGMA foreign_keys=ON")
        Database.run_migrations(after)
        if _versions(after) != target:
            raise MigrationError("candidate_schema_mismatch")
    columns, facts = database_facts(original)
    if not migration_preserves_facts(original, candidate, columns, facts):
        raise MigrationError("candidate_migration_changed_facts")


def _plan(live: sqlite3.Connection, report: NasMigrationReport) -> set[str]:
    live.execute("PRAGMA query_only=ON")
    live.execute("BEGIN")
    applied = _versions(live)
    target = _target(applied)
    report.pendingMigrations = sorted(target - applied)
    return target


def _check_idle(live: sqlite3.Connection, report: NasMigrationReport) -> None:
    report.stage = "idle"
    additive = bool(report.pendingMigrations) and set(report.pendingMigrations) <= {
        retirement_version, "v119_external_sources", "v120_telegram_history", "v121_episode_gap_search",
        "v122_transfer_file_review_outcome", "v123_subscription_source_preference", "v124_source_numbering_review", "v125_resource_management", "v126_prior_download_reuse", "v127_upgrade_preview_options", "v128_upgrade_acquisition", "v129_media_specs_evidence", "v130_automatic_upgrade_budget", "v131_upgrade_acquisition_members", "v132_cloud_directory_intent", "v133_upgrade_rule_checks", "v134_external_atom_manifest", "v135_external_enclosure_manifest", "v136_inventory_display_evidence", "v137_manual_wash_batches", "v138_manual_wash_execution", "v139_manual_wash_acquisition", "v140_manual_wash_followups", "v141_console_account", "v142_transfer_request_evidence", "v143_transfer_observations",
    }
    require_idle(
        live, migrating_episode_tasks=cutover_version in report.pendingMigrations,
        retiring_job_kind=RETIRED_JOB_KIND if retirement_version in report.pendingMigrations else None,
        # Relay retirement preserves the pipeline tables and requires no transfer recovery.
        preserve_unleased_transfers=additive, preserve_paused_transfers=additive,
    )


def preflight(data: Path, revision: str, version: str) -> NasMigrationReport:
    report = _report(revision, version)

    def phase(value: NasMigrationStage) -> None:
        report.stage = value

    try:
        path = _database(data)
        if not path.is_file():
            raise MigrationError("database_missing")
        pending = data / CHECKPOINT
        if pending.exists():
            phase("checkpoint")
            original, manifest = _manifest(pending, revision)
            with closing(_readonly(original)) as before:
                report.pendingMigrations = sorted(set(manifest["versions"]) - _versions(before))
            report.state, report.code, report.nextStep = "blocked", "migration_pending", "resume_target"
            report.resumed = True
        else:
            with closing(_readonly(path)) as live:
                target = _plan(live, report)
                _check_idle(live, report)
                if report.pendingMigrations:
                    with tempfile.TemporaryDirectory(dir="/tmp", prefix="automedia-image-preflight-") as folder:
                        original, candidate = Path(folder) / "before.sqlite", Path(folder) / "candidate.sqlite"
                        _candidate(live, original, candidate, target, phase)
            report.stage, report.state, report.nextStep = "complete", "ready", None
    except Exception as error:
        _failure(report, error)
    report.updatedAt = now()
    return report


def read_receipt(data: Path) -> NasMigrationReport | None:
    try:
        return NasMigrationReport.model_validate_json(read_channel_file(data, NAS_MIGRATION_RECEIPT, 65536))
    except (OSError, ValueError):
        return None


def migrate(data: Path, revision: str, version: str) -> NasMigrationReport:
    """Persist progress before touching live data and keep the checkpoint on failure."""
    report = _report(revision, version)
    last = read_receipt(data)
    pending = data / CHECKPOINT

    def phase(value: NasMigrationStage) -> None:
        report.stage, report.updatedAt = value, now()
        try:
            atomic_json(data / NAS_MIGRATION_RECEIPT, report.model_dump(mode="json"))
        except OSError:
            # A full or inaccessible volume can also prevent saving its receipt.
            print(report.model_dump_json(), flush=True)

    phase("inspect")
    try:
        path = _database(data)
        if AppPaths.DB.resolve() != path.resolve():
            raise MigrationError("database_missing")
        if pending.exists() and not path.is_file():
            raise MigrationError("database_missing")
        if not pending.exists():
            if not path.exists():
                Database.initialize()
            else:
                with closing(_readonly(path)) as live:
                    empty = not live.execute("SELECT 1 FROM sqlite_master WHERE type='table' LIMIT 1").fetchone()
                    if not empty:
                        target = _plan(live, report)
                        if report.pendingMigrations:
                            _check_idle(live, report)
                            with tempfile.TemporaryDirectory(dir=data, prefix=".migration-") as folder:
                                snapshot = Path(folder) / "snapshot"
                                snapshot.mkdir(mode=0o700)
                                original = snapshot / "before.sqlite"
                                _candidate(live, original, Path(folder) / "candidate.sqlite", target, phase)
                                with original.open("rb") as stream:
                                    digest = hashlib.file_digest(stream, "sha256").hexdigest()
                                    os.fsync(stream.fileno())
                                atomic_json(snapshot / "target.json", {
                                    "revision": revision, "before": digest, "versions": sorted(target),
                                })
                                snapshot.rename(pending)
                                sync_dir(data)
                if empty:
                    Database.initialize()
        else:
            report.resumed = True
        if pending.exists():
            report.nextStep = "resume_target"
            phase("checkpoint")
            original, manifest = _manifest(pending, revision)
            with closing(_readonly(original)) as before:
                report.pendingMigrations = sorted(set(manifest["versions"]) - _versions(before))
            columns, facts = database_facts(original)
            phase("apply")
            Database.initialize()
            phase("verify")
            with closing(_readonly(path)) as live:
                if _versions(live) != set(manifest["versions"]) or not migration_preserves_facts(original, path, columns, facts):
                    raise MigrationError("live_migration_changed_facts")
            with tempfile.TemporaryDirectory(dir=data, prefix=".migration-verified-") as completed:
                pending.rename(Path(completed) / "snapshot")
                sync_dir(data)
        elif last and last.targetRevision == revision and last.state == "succeeded":
            report = last
        report.state, report.nextStep = "succeeded", None
        phase("complete")
    except Exception as error:
        _failure(report, error)
        phase(report.stage)
    return report
