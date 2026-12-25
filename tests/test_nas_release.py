"""Exercise cutover faults against real temporary files and SQLite facts."""
import importlib.util
import json
from pathlib import Path
import sqlite3
import subprocess

import pytest


SPEC = importlib.util.spec_from_file_location("nas_release", Path(__file__).parents[1] / "tools/nas_release.py")
assert SPEC and SPEC.loader
release = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(release)


@pytest.mark.parametrize('local', [True])
def test_recovery_probe_accepts_local_inventory_creation_hold(local):
    from types import SimpleNamespace
    from app.application.pipeline_delivery_context import DeliveryContextError

    spec = importlib.util.spec_from_file_location('nas_release_probe', Path(__file__).parents[1] / 'tools/nas_release_probe.py')
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)

    def capture(*args):
        if local:
            raise DeliveryContextError('delivery_maintenance_hold')
        return None

    probe.assert_capture_paused(SimpleNamespace(snapshots=SimpleNamespace(local=local),
        _capture_delivery_context=capture))
    with pytest.raises(AssertionError):
        probe.assert_capture_paused(SimpleNamespace(snapshots=SimpleNamespace(local=True),
            _capture_delivery_context=lambda *args: None))


class LocalRelease(release.Release):
    def __init__(self, backup):
        super().__init__(backup)
        self.events = []
        self.image = "base"
        self.fault = None

    def compose(self, *args):
        self.events.append(("compose", args))
        if args == ("stop", "automedia") and self.fault == "stop":
            self.fault = None
            raise OSError("stop failed")

    def inspect(self, name):
        if name != "test-automedia":
            raise subprocess.CalledProcessError(1, ["docker", "inspect", name])
        return {"Image": self.image}

    def run(self, args, **kwargs):
        self.events.append(("run", args))

    def ready(self):
        self.events.append(("ready",))

    def offline(self, image, data, code):
        self.events.append(("migrate", image, data))
        with sqlite3.connect(data / "automedia.sqlite") as conn:
            conn.execute("ALTER TABLE pipeline_task ADD COLUMN extra TEXT")
            if self.fault == "migration":
                conn.execute("UPDATE pipeline_task SET state='cancelled'")

    def probe(self, image, data, media, *, hold):
        self.events.append(("probe", image, hold))
        if hold and self.fault == "hold_probe":
            raise RuntimeError("incompatible image")

    def use_image(self, image):
        self.events.append(("use", image))
        if image == "candidate" and self.fault in {"startup", "recovery"}:
            with sqlite3.connect(self.root / "data/automedia.sqlite") as conn:
                conn.execute("INSERT INTO asset_delivery_receipt VALUES ('new-receipt')")
            raise RuntimeError("candidate startup failed")
        if image == "hold" and self.fault == "recovery":
            raise RuntimeError("hold startup failed")
        self.image = image


@pytest.fixture
def prepared(tmp_path):
    root, staging, backup = (tmp_path / name for name in ("live", "staging", "backups/batch-one"))
    for base, text in ((root, "old"), (staging, "new")):
        (base / "app").mkdir(parents=True)
        (base / "app/main.py").write_text(text)
        (base / "WebFrontend/dist").mkdir(parents=True)
        (base / "WebFrontend/dist/index.html").write_text(text)
        (base / "docker-compose.yml").write_text("same deployment")
        (base / ".env").write_text("same private environment")
    (root / "data").mkdir()
    (root / "data/strm-sign.key").write_bytes(b"unchanged signing key")
    with sqlite3.connect(root / "data/automedia.sqlite") as conn:
        conn.executescript("""
            CREATE TABLE pipeline_task(id TEXT PRIMARY KEY,state TEXT);
            INSERT INTO pipeline_task VALUES ('old-task','completed');
            CREATE TABLE job_run(state TEXT);
            CREATE TABLE asset_delivery_receipt(id TEXT);
        """)
    backup.mkdir(parents=True)
    control = {"root": str(root), "staging": str(staging), "container": "test-automedia",
               "base_image": "base", "candidate_image": "candidate", "recovery_image": "hold",
               "alias": "test-image", "source_hashes": release.source_hashes(staging)}
    release.write_json(backup / "release.json", control)
    release.write_json(backup / "state.json", {"switch_started": False})
    return LocalRelease(backup)


def verified(subject):
    subject.verify(subject.root)
    subject.events.clear()
    return subject


def test_switch_keeps_data_directory_and_older_backups(prepared):
    subject = verified(prepared)
    old_backup = subject.backup.parent / "older"
    old_backup.mkdir()
    (old_backup / "receipt").write_text("old evidence")
    inode = (subject.root / "data").stat().st_ino
    result = subject.switch()
    assert result["ready"] and subject.image == "candidate"
    assert (subject.root / "app/main.py").read_text() == "new"
    assert (subject.backup / "previous-source/app/main.py").read_text() == "old"
    assert (subject.root / "data").stat().st_ino == inode
    assert (subject.root / "data/strm-sign.key").read_bytes() == b"unchanged signing key"
    assert (old_backup / "receipt").read_text() == "old evidence"
    assert (subject.backup / "cutover-data/automedia.sqlite").is_file()
    assert all(event[1] == ("stop", "automedia") for event in subject.events if event[0] == "compose")
    with pytest.raises(RuntimeError, match="已开始切换"):
        subject.switch()


def test_startup_failure_recovers_compatible_code_without_rewinding_new_receipt(prepared):
    subject = verified(prepared)
    subject.fault = "startup"
    with pytest.raises(RuntimeError, match="candidate startup failed"):
        subject.switch()
    assert subject.image == "hold"
    with sqlite3.connect(subject.root / "data/automedia.sqlite") as conn:
        assert conn.execute("SELECT id FROM asset_delivery_receipt").fetchall() == [("new-receipt",)]
    assert json.loads(subject.state_path.read_text())["data_rewound"] is False


def test_recovery_failure_is_explicit_and_preserves_data_and_logs(prepared):
    subject = verified(prepared)
    subject.fault = "recovery"
    with pytest.raises(RuntimeError, match="切换及兼容恢复均未完成"):
        subject.switch()
    with sqlite3.connect(subject.root / "data/automedia.sqlite") as conn:
        assert conn.execute("SELECT COUNT(*) FROM asset_delivery_receipt").fetchone()[0] == 1
    assert (subject.backup / "failure-state.json").is_file()


def test_stop_failure_restarts_base_image_before_migration(prepared):
    subject = verified(prepared)
    subject.fault = "stop"
    with pytest.raises(OSError, match="stop failed"):
        subject.switch()
    assert subject.image == "base"
    assert not any(event[0] == "migrate" for event in subject.events)


def test_migration_that_changes_old_fields_never_starts_candidate(prepared):
    subject = verified(prepared)
    subject.fault = "migration"
    with pytest.raises(RuntimeError, match="迁移改动既有字段"):
        subject.switch()
    assert ("use", "candidate") not in subject.events and subject.image == "hold"
    assert (subject.backup / "cutover-facts.json").is_file()


@pytest.mark.parametrize("mutation", ["unverified", "source", "compose", "environment", "image", "busy"])
def test_preconditions_fail_before_stopping_service(prepared, mutation):
    subject = verified(prepared) if mutation != "unverified" else prepared
    if mutation == "source":
        (subject.staging / "app/main.py").write_text("changed after verification")
    elif mutation == "compose":
        (subject.staging / "docker-compose.yml").write_text("other mount")
    elif mutation == "environment":
        (subject.root / ".env").write_text("changed environment")
    elif mutation == "image":
        subject.image = "different"
    elif mutation == "busy":
        with sqlite3.connect(subject.root / "data/automedia.sqlite") as conn:
            conn.execute("INSERT INTO job_run VALUES ('queued')")
    with pytest.raises(RuntimeError):
        subject.switch()
    assert subject.events == []


def test_incompatible_recovery_image_cannot_pass_verification(prepared):
    prepared.fault = "hold_probe"
    with pytest.raises(RuntimeError, match="incompatible image"):
        prepared.verify(prepared.root)
    assert not json.loads(prepared.state_path.read_text()).get("verified")
    assert (prepared.backup / "data/automedia.sqlite").is_file()
    assert ("compose", ("start", "automedia")) in prepared.events
    with pytest.raises(RuntimeError, match="备份已开始"):
        prepared.verify(prepared.root)


def test_manual_recovery_preserves_business_written_after_success(prepared):
    subject = verified(prepared)
    subject.switch()
    with sqlite3.connect(subject.root / "data/automedia.sqlite") as conn:
        conn.execute("INSERT INTO asset_delivery_receipt VALUES ('later-business')")
    result = subject.recover()
    assert result["data_rewound"] is False and subject.image == "hold"
    with sqlite3.connect(subject.root / "data/automedia.sqlite") as conn:
        assert conn.execute("SELECT id FROM asset_delivery_receipt").fetchall() == [("later-business",)]


def test_recovery_refuses_a_batch_that_never_switched(prepared):
    with pytest.raises(RuntimeError, match="尚未开始切换"):
        prepared.recover()
    assert prepared.events == []


def test_database_hashes_allow_added_columns_and_detect_changed_old_values(prepared):
    path = prepared.root / "data/automedia.sqlite"
    columns, before = release.database_facts(path)
    with sqlite3.connect(path) as conn:
        conn.execute("ALTER TABLE pipeline_task ADD COLUMN extra TEXT")
    assert release.database_facts(path, columns)[1] == before
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE pipeline_task SET state='failed'")
    assert release.database_facts(path, columns)[1] != before


@pytest.mark.parametrize("mutation", [None, "existing_id", "existing_year", "new_year", "missing_id", "new_date", "unmarked", "cancelled", "other_table", "reused_id"])
def test_only_v85_missing_player_ids_may_be_added(tmp_path, mutation):
    from app.migrations.v85_player_subscription_visibility import apply

    old_path, new_path = tmp_path / "old.sqlite", tmp_path / "new.sqlite"
    with sqlite3.connect(old_path) as conn:
        conn.executescript("""
            CREATE TABLE schema_migration(version TEXT PRIMARY KEY, applied_at TEXT);
            CREATE TABLE subscription(id TEXT PRIMARY KEY, title TEXT, created_at TEXT);
            INSERT INTO subscription VALUES('rex','existing player','2026-10-01'),('native','native','2026-10-01');
            CREATE TABLE player_subscription_id(id INTEGER PRIMARY KEY AUTOINCREMENT,
                subscription_id TEXT UNIQUE REFERENCES subscription(id), year TEXT, created_at TEXT);
            INSERT INTO player_subscription_id VALUES(27,'rex','2025','2026-10-01T00:00:00+00:00');
            UPDATE sqlite_sequence SET seq=40 WHERE name='player_subscription_id';
        """)
    import shutil
    shutil.copy2(old_path, new_path)
    columns, before = release.database_facts(old_path)
    with sqlite3.connect(new_path) as conn:
        apply(conn)
        statements = {
            "existing_id": "UPDATE player_subscription_id SET id=29 WHERE id=27",
            "existing_year": "UPDATE player_subscription_id SET year='2026' WHERE id=27",
            "new_year": "UPDATE player_subscription_id SET year='2026' WHERE subscription_id='native'",
            "missing_id": "DELETE FROM player_subscription_id WHERE subscription_id='native'",
            "new_date": "UPDATE player_subscription_id SET created_at='unknown' WHERE subscription_id='native'",
            "unmarked": "DELETE FROM schema_migration WHERE version='v85_player_subscription_visibility'",
            "cancelled": "UPDATE subscription SET player_cancelled_at='2026-10-19'",
            "other_table": "UPDATE subscription SET title='changed' WHERE id='native'",
            "reused_id": "UPDATE player_subscription_id SET id=28 WHERE subscription_id='native'",
        }
        if mutation:
            conn.execute(statements[mutation])
    assert release.migration_preserves_facts(old_path, new_path, columns, before) is (mutation is None)


def test_prepare_rejects_overlapping_or_existing_backup_before_docker(tmp_path, monkeypatch):
    def no_docker(*args, **kwargs):
        pytest.fail("invalid paths must fail before Docker")

    monkeypatch.setattr(release.subprocess, "check_output", no_docker)
    for backup in (tmp_path / "live/data/backup", tmp_path / "stage/backup"):
        with pytest.raises(RuntimeError, match="互不包含"):
            release.prepare(tmp_path / "live", tmp_path / "stage", backup, "candidate", "hold")
    backup = tmp_path / "old-batch"
    backup.mkdir()
    with pytest.raises(RuntimeError, match="备份目录已存在"):
        release.prepare(tmp_path / "live", tmp_path / "stage", backup, "candidate", "hold")


@pytest.fixture
def alias_input(tmp_path, monkeypatch):
    import importlib
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / 'tools'))
    guard = importlib.import_module('nas_compose_guard')
    service = {'image': 'automedia:current', 'container_name': 'automedia'}
    calls = []
    monkeypatch.setattr(guard, 'render', lambda *_: {'services': {'automedia': service}})
    def output(command):
        calls.append(command)
        return json.dumps([{'Id': 'sha256:' + 'a'*64}]).encode()
    monkeypatch.setattr(release.subprocess, 'check_output', output)
    current = {'Image': 'sha256:' + 'a'*64, 'Config': {'Image': 'sha256:' + 'a'*64}}
    return tmp_path, service, current, calls


def test_compose_alias_is_used_after_container_was_created_by_immutable_id(alias_input):
    root, _, current, calls = alias_input
    assert release.deployment_alias(root, 'automedia', current) == 'automedia:current'
    assert calls == [['docker', 'image', 'inspect', 'automedia:current']]


@pytest.mark.parametrize('alias', ['sha256:' + 'a'*64, 'registry/app@sha256:' + 'a'*64, '', None, '-invalid', 'app\nsecret'])
def test_digest_or_invalid_compose_alias_is_still_rejected(alias_input, alias):
    root, service, current, calls = alias_input
    service['image'] = alias
    with pytest.raises(RuntimeError, match='可切换的镜像标签'):
        release.deployment_alias(root, 'automedia', current)
    assert not calls


def test_alias_must_resolve_to_the_actual_running_image(alias_input):
    root, _, current, _ = alias_input
    current['Image'] = 'sha256:' + 'b'*64
    with pytest.raises(RuntimeError, match='标签与运行镜像不一致'):
        release.deployment_alias(root, 'automedia', current)


def test_alias_cannot_target_a_different_container(alias_input):
    root, service, current, calls = alias_input
    service['container_name'] = 'unrelated-service'
    with pytest.raises(RuntimeError, match='发布目标不一致'):
        release.deployment_alias(root, 'automedia', current)
    assert not calls


def test_release_lock_rejects_concurrent_operations_and_is_released_after_error(prepared, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / 'tools'))
    other = LocalRelease(prepared.backup)
    with prepared.exclusive():
        with pytest.raises(RuntimeError, match="已有发布或恢复"):
            with other.exclusive():
                pytest.fail("concurrent release entered")
    with pytest.raises(ValueError):
        with prepared.exclusive():
            raise ValueError("interrupted")
    with other.exclusive():
        pass


def test_backup_interruption_can_restart_original_without_migrating_or_copying_data(prepared):
    release.write_json(prepared.state_path, {"backup_started": True, "switch_started": False})
    result = prepared.recover()
    assert result == {"recovered": True, "image": "base", "data_rewound": False}
    assert prepared.events == [("compose", ("start", "automedia")), ("ready",)]


def test_upload_symlinks_fail_before_backup_or_switch(prepared):
    (prepared.staging / "app/link.py").symlink_to(prepared.root / "app/main.py")
    with pytest.raises(RuntimeError, match="符号链接"):
        prepared.verify(prepared.root)
    assert prepared.events == []


def test_probe_start_failure_does_not_remove_a_preexisting_container(prepared, monkeypatch):
    def failed_start(*args, **kwargs):
        raise RuntimeError("name already in use")

    def no_cleanup(*args, **kwargs):
        pytest.fail("failed create must not remove another container")

    subject = release.Release(prepared.backup)
    monkeypatch.setattr(subject, "run", failed_start)
    monkeypatch.setattr(release.subprocess, "run", no_cleanup)
    with pytest.raises(RuntimeError, match="name already in use"):
        data = prepared.backup / "candidate-data"
        data.mkdir()
        subject.probe("candidate", data, prepared.root, hold=False)


def test_safe_search_backoff_survives_release_without_schedule_or_state_rewrite(prepared):
    from datetime import datetime, timedelta, timezone
    path = prepared.root / 'data/automedia.sqlite'
    following = (datetime.now(timezone.utc)+timedelta(hours=4)).isoformat()
    with sqlite3.connect(path) as conn:
        for field in ('next_run_at','lease_until','transfer_job_id','cloud_file_id','cloud_path','pickcode',
                      'delivery_reservation_id','delivery_intent_id','delivery_receipt_id','drivemby_gate_json'):
            conn.execute('ALTER TABLE pipeline_task ADD COLUMN '+field+' TEXT')
        conn.execute("INSERT INTO pipeline_task(id,state,next_run_at) VALUES('waiting','pending_search',?)",(following,))
    subject = verified(prepared)
    subject.switch()
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT state,next_run_at FROM pipeline_task WHERE id='waiting'").fetchone()==('pending_search',following)


@pytest.mark.parametrize('field,value', [
    ('state','pending_transfer'),('lease_until','lease'),('transfer_job_id','shared'),
    ('cloud_file_id','file'),('cloud_path','/Media/a.mkv'),('pickcode','pick'),
    ('delivery_reservation_id','reservation'),('delivery_intent_id','intent'),
    ('delivery_receipt_id','receipt'),('drivemby_gate_json','{}'),
    ('next_run_at',None),('next_run_at','bad'),('next_run_at','2026-10-19T00:00:00'),
    ('next_run_at','2026-10-19T00:04:59+00:00'),
])
def test_search_backoff_with_due_or_external_work_still_blocks_release(field,value):
    from datetime import datetime,timezone
    now=datetime(2026,10,19,tzinfo=timezone.utc)
    task={name:None for name in ('lease_until','transfer_job_id','cloud_file_id','cloud_path','pickcode',
                                 'delivery_reservation_id','delivery_intent_id','delivery_receipt_id','drivemby_gate_json')}
    task.update(state='pending_search',next_run_at='2026-10-19T04:00:00+00:00')
    task[field]=value
    assert not release.safe_search_backoff(task,now=now)


def test_search_backoff_rejects_unknown_old_schema():
    assert not release.safe_search_backoff({'state':'pending_search','next_run_at':'2099-01-01T00:00:00+00:00'})


@pytest.mark.parametrize("lease,hold,receive,blocked", [
    (None, "delivery_binding_changed", "completed", False),
    ("2099-01-01T00:00:00Z", "delivery_binding_changed", "completed", True),
    (None, None, "completed", True),
    (None, "delivery_binding_changed", "submitted", True),
])
def test_application_switch_preserves_only_confirmed_paused_transfers(lease, hold, receive, blocked):
    with sqlite3.connect(":memory:") as conn:
        conn.executescript("""
            CREATE TABLE pipeline_task(id TEXT, state TEXT, lease_until TEXT, delivery_hold_reason TEXT, transfer_job_id TEXT);
            CREATE TABLE transfer_job(id TEXT, state TEXT, receive_phase TEXT);
            CREATE TABLE job_run(id TEXT, state TEXT);
        """)
        conn.execute("INSERT INTO pipeline_task VALUES('paused','transferring',?,?,'original')", (lease, hold))
        conn.execute("INSERT INTO transfer_job VALUES('original','completed',?)", (receive,))
        conn.execute("PRAGMA query_only=ON")
        before = tuple(conn.iterdump())
        with pytest.raises(release.ReleaseBusy):
            release.require_idle(conn)
        if blocked:
            with pytest.raises(release.ReleaseBusy):
                release.require_idle(conn, preserve_paused_transfers=True)
        else:
            release.require_idle(conn, preserve_paused_transfers=True)
        assert tuple(conn.iterdump()) == before


@pytest.mark.parametrize("hold", ["delivery_hold_reason", "episode_hold_reason"])
@pytest.mark.parametrize("clear_before_switch", [False, True])
def test_held_untouched_search_survives_cutover_unchanged(prepared, hold, clear_before_switch):
    path = prepared.root / "data/automedia.sqlite"
    with sqlite3.connect(path) as conn:
        for field in (*release.SEARCH_EXTERNAL_FIELDS, "next_run_at", "delivery_hold_reason", "episode_hold_reason"):
            conn.execute("ALTER TABLE pipeline_task ADD COLUMN " + field + " TEXT")
        conn.execute(f"INSERT INTO pipeline_task(id,state,next_run_at,{hold}) VALUES(?,?,?,?)",
                     ("held", "pending_search", "2020-01-01T00:00:00+00:00",
                      "delivery_root_binding_invalid" if hold == "delivery_hold_reason" else "scheduled"))
        before = conn.execute("SELECT * FROM pipeline_task WHERE id='held'").fetchone()
    subject = verified(prepared)
    if clear_before_switch:
        with sqlite3.connect(path) as conn:
            conn.execute(f"UPDATE pipeline_task SET {hold}=NULL WHERE id='held'")
        with pytest.raises(release.ReleaseBusy):
            subject.switch()
        assert ("use", "candidate") not in subject.events
        return
    subject.switch()
    with sqlite3.connect(path) as conn:
        # The synthetic migration appends its own column; all old facts persist.
        after = conn.execute("SELECT * FROM pipeline_task WHERE id='held'").fetchone()
        assert after[:len(before)] == before


@pytest.mark.parametrize("field,value", [
    ("state", "pending_transfer"), ("lease_until", "lease"), ("transfer_job_id", "transfer"),
    ("delivery_reservation_id", "reservation"), ("cloud_file_id", "file"),
    ("delivery_intent_id", "intent"), ("delivery_receipt_id", "receipt"),
    ("pickcode", "pick"), ("cloud_path", "/Media/test.mkv"), ("drivemby_gate_json", "{}"),
    ("delivery_hold_reason", None),
])
def test_held_search_with_external_work_or_no_hold_blocks_release(field, value):
    task = dict.fromkeys(release.SEARCH_EXTERNAL_FIELDS)
    task.update(state="pending_search", delivery_hold_reason="delivery_root_binding_invalid")
    task[field] = value
    assert not release.safe_held_search(task)


def test_held_search_requires_complete_external_work_fields():
    assert not release.safe_held_search({"state": "pending_search", "delivery_hold_reason": "invalid"})


def test_retirement_verification_allows_only_exact_upgrade_changes(tmp_path, monkeypatch):
    from test_retirement import v85_database
    from app.migrations.v86_retire_remote_inventory import apply
    source = v85_database(monkeypatch)
    before_path, after_path = tmp_path/'before.sqlite', tmp_path/'after.sqlite'
    for path in (before_path,after_path):
        with sqlite3.connect(path) as target:
            source.backup(target)
    columns, before = release.database_facts(before_path)
    with sqlite3.connect(after_path) as upgraded:
        apply(upgraded)
    assert release.migration_preserves_facts(before_path,after_path,columns,before)
    with sqlite3.connect(after_path) as upgraded:
        upgraded.execute("UPDATE pipeline_task SET title='unexpected rewrite' WHERE id='old'")
    assert not release.migration_preserves_facts(before_path,after_path,columns,before)


def test_candidate_probe_verifies_private_new_delivery_without_provider_or_source_changes(tmp_path, monkeypatch):
    from app.db import Database, SubscriptionRepo
    from app.services.pan115 import Pan115Client

    spec = importlib.util.spec_from_file_location('nas_release_probe_delivery', Path(__file__).parents[1] / 'tools/nas_release_probe.py')
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    class NoBackupConnection(sqlite3.Connection):
        def backup(self, *args, **kwargs):
            raise AssertionError('delivery fixture must not copy a potentially multi-GB source database')

    source = sqlite3.connect(tmp_path / 'source.sqlite', factory=NoBackupConnection)
    source.row_factory = sqlite3.Row
    source.execute('PRAGMA foreign_keys=ON')
    Database.run_migrations(source)
    SubscriptionRepo(source).add({'id': 'original', 'tmdb_id': 500, 'title': '原有记录', 'kind': 'movie'})
    media = tmp_path / 'real-media'
    media.mkdir()
    sentinel = media / 'existing.strm'
    sentinel.write_text('unchanged-original', encoding='utf-8')
    key = tmp_path / 'original.key'
    key.write_bytes(b'private-probe-key-32-bytes-never-replaced')
    key_before = key.read_bytes()
    before = {table: source.execute('SELECT count(*) FROM ' + table).fetchone()[0]
              for table in ('subscription', 'pipeline_task', 'asset_root', 'asset_delivery_receipt', 'job_run')}

    def forbidden_provider(*args, **kwargs):
        raise AssertionError('new delivery probe must not construct a provider client')

    monkeypatch.setattr(Pan115Client, '__init__', forbidden_provider)
    try:
        result = probe.assert_new_delivery(source, signing_key_path=key, work_dir=tmp_path)
        assert result['new_delivery_verified'] is True
        assert result['new_delivery']['database'] == 'fresh_isolated_schema'
        assert result['new_delivery']['receipt_version_preserved'] is True
        assert result['new_delivery']['tracked_nfo'] is True
        assert {table: source.execute('SELECT count(*) FROM ' + table).fetchone()[0] for table in before} == before
        assert sentinel.read_text() == 'unchanged-original'
        assert key.read_bytes() == key_before
        assert not list(tmp_path.glob('refactor-delivery-*'))
    finally:
        source.close()


def test_candidate_probe_does_not_claim_verified_when_real_commit_fails(tmp_path, monkeypatch):
    from app.application.asset_delivery import AssetDelivery
    from app.db import Database

    spec = importlib.util.spec_from_file_location('nas_release_probe_delivery_failure', Path(__file__).parents[1] / 'tools/nas_release_probe.py')
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    source = sqlite3.connect(tmp_path / 'source.sqlite')
    source.row_factory = sqlite3.Row
    Database.run_migrations(source)
    key = tmp_path / 'original.key'
    key.write_bytes(b'private-probe-key-32-bytes-never-replaced')

    def fail_commit(*args, **kwargs):
        raise RuntimeError('commit interrupted')

    monkeypatch.setattr(AssetDelivery, 'commit', fail_commit)
    try:
        with pytest.raises(RuntimeError, match='commit interrupted'):
            probe.assert_new_delivery(source, signing_key_path=key, work_dir=tmp_path)
        assert source.execute('SELECT count(*) FROM asset_delivery_receipt').fetchone()[0] == 0
        assert not list(tmp_path.glob('refactor-delivery-*'))
    finally:
        source.close()


def test_probe_names_are_unique_per_full_batch_path(prepared, tmp_path):
    first = prepared.probe_name()
    prepared.backup = tmp_path / "another-parent" / prepared.backup.name
    assert prepared.probe_name() != first


def test_probe_cleanup_requires_matching_batch_ownership(prepared, monkeypatch):
    monkeypatch.setattr(prepared, 'inspect', lambda name: {"Config": {"Labels": {"automedia.release.batch": str(prepared.backup)}}})
    prepared.cleanup_probe()
    assert prepared.events[-1] == ("run", ["docker", "rm", "-f", prepared.probe_name()])
    monkeypatch.setattr(prepared, 'inspect', lambda name: {"Config": {"Labels": {"automedia.release.batch": "unrelated"}}})
    before = list(prepared.events)
    with pytest.raises(RuntimeError, match="拒绝删除"):
        prepared.cleanup_probe()
    assert prepared.events == before


def test_source_install_works_across_separate_bind_mounts(prepared, monkeypatch):
    import errno
    original = Path.rename

    def same_mount_only(path, target):
        if path.is_relative_to(prepared.root) != Path(target).is_relative_to(prepared.root):
            raise OSError(errno.EXDEV, 'Invalid cross-device link')
        return original(path, target)

    monkeypatch.setattr(Path, 'rename', same_mount_only)
    prepared.install_sources()
    assert (prepared.root / 'app/main.py').read_text() == 'new'
    assert (prepared.backup / 'previous-source/app/main.py').read_text() == 'old'
    assert (prepared.staging / 'app/main.py').read_text() == 'new'
    assert (prepared.root / 'data/strm-sign.key').read_bytes() == b'unchanged signing key'
    assert not list(prepared.root.glob('.release-source-*'))


def test_failed_local_promotion_restores_that_source_entry(prepared, monkeypatch):
    original = Path.rename

    def fail_promotion(path, target):
        if path.parent.name == 'incoming' and path.name == 'app':
            raise OSError('injected promotion failure')
        return original(path, target)

    monkeypatch.setattr(Path, 'rename', fail_promotion)
    with pytest.raises(OSError, match='promotion failure'):
        prepared.install_sources()
    assert (prepared.root / 'app/main.py').read_text() == 'old'
    assert (prepared.backup / 'previous-source/app/main.py').read_text() == 'old'
    assert (prepared.staging / 'app/main.py').read_text() == 'new'


@pytest.mark.parametrize('mutation', [None, 'receipt', 'user_alias', 'auto_alias', 'auto_coverage', 'task'])
def test_v93_is_additive_and_passes_the_deployed_updaters_exact_fact_gate(tmp_path, mutation):
    import shutil
    from app.migrations.v93_episode_evidence_boundaries import apply
    before_path, after_path = tmp_path / 'before.sqlite', tmp_path / 'after.sqlite'
    with sqlite3.connect(before_path) as conn:
        conn.executescript('''
            CREATE TABLE schema_migration(version TEXT PRIMARY KEY, applied_at TEXT);
            CREATE TABLE resource_origin(id TEXT PRIMARY KEY,structured_title TEXT,structured_kind TEXT,
                structured_season INTEGER,enabled INTEGER,transfer_type TEXT);
            INSERT INTO resource_origin(id) VALUES('origin');
            CREATE TABLE pipeline_task(id TEXT PRIMARY KEY,state TEXT);
            INSERT INTO pipeline_task VALUES('task','waiting_resource');
            CREATE TABLE resource_candidate(id TEXT PRIMARY KEY);
            INSERT INTO resource_candidate VALUES('candidate');
            CREATE TABLE resource_media_binding(id TEXT PRIMARY KEY,match_state TEXT);
            INSERT INTO resource_media_binding VALUES('auto','auto'),('human','confirmed');
            CREATE TABLE resource_episode_coverage(binding_id TEXT,episode INTEGER);
            INSERT INTO resource_episode_coverage VALUES('auto',100),('human',51);
            CREATE TABLE season_alias(id TEXT PRIMARY KEY,state TEXT,applied_by TEXT,applied_at TEXT);
            INSERT INTO season_alias VALUES('auto','active','auto','old'),('human','active','user','old');
            CREATE TABLE asset_delivery_receipt(id TEXT PRIMARY KEY,proof TEXT);
            INSERT INTO asset_delivery_receipt VALUES('receipt','real delivery');
        ''')
    shutil.copy2(before_path, after_path)
    columns, facts = release.database_facts(before_path)
    with sqlite3.connect(after_path) as conn:
        apply(conn)
        assert conn.execute('SELECT parser_version FROM resource_origin').fetchall() == [(0,)]
        assert conn.execute('SELECT episode_hold_reason,episode_held_at FROM pipeline_task').fetchall() == [(None, None)]
        assert conn.execute('SELECT origin_evidence_sha256 FROM resource_candidate').fetchall() == [(None,)]
        assert conn.execute('SELECT version,complete FROM resource_parse_state').fetchall() == [(2, 0)]
        statements = {
            'receipt': "UPDATE asset_delivery_receipt SET proof='changed'",
            'user_alias': "UPDATE season_alias SET state='pending' WHERE id='human'",
            'auto_alias': "UPDATE season_alias SET state='pending' WHERE id='auto'",
            'auto_coverage': "DELETE FROM resource_episode_coverage WHERE binding_id='auto'",
            'task': "UPDATE pipeline_task SET state='cancelled'",
        }
        if mutation:
            conn.execute(statements[mutation])
    assert release.migration_preserves_facts(before_path, after_path, columns, facts) is (mutation is None)


@pytest.mark.parametrize('change', [None, 'running', 'waiting_retry', 'started', 'leased', 'due', 'invalid', 'naive', 'missing'])
def test_only_untouched_future_jobs_are_quiescent(change):
    from datetime import datetime, timezone
    now = datetime(2026, 11, 12, tzinfo=timezone.utc)
    job = dict(state='queued', started_at=None, lease_until=None,
               next_run_at='2026-11-12T04:00:00+00:00')
    if change in {'running', 'waiting_retry'}:
        job['state'] = change
    elif change == 'started':
        job['started_at'] = now.isoformat()
    elif change == 'leased':
        job['lease_until'] = now.isoformat()
    elif change == 'due':
        job['next_run_at'] = '2026-11-12T00:05:00+00:00'
    elif change == 'invalid':
        job['next_run_at'] = 'invalid'
    elif change == 'naive':
        job['next_run_at'] = '2026-11-12T04:00:00'
    elif change == 'missing':
        del job['started_at']
    assert release.safe_scheduled_job(job, now=now) is (change is None)


@pytest.mark.parametrize('changes,expected', [
    ({}, True),
    ({'state': 'running'}, False),
    ({'state': 'waiting_retry'}, False),
    ({'stage': 'recovered'}, False),
    ({'kind': 'asset_inventory_scan'}, False),
    ({'lease_until': '2026-11-12T00:10:00+00:00'}, False),
    ({'next_run_at': '2026-11-12T00:05:00+00:00'}, False),
])
def test_telegram_sync_requires_an_explicit_unleased_deferral(changes, expected):
    from datetime import datetime, timezone
    now = datetime(2026, 11, 12, tzinfo=timezone.utc)
    job = dict(kind='telegram_sync', stage='sync', state='queued',
               started_at='2026-11-11T23:30:00+00:00', lease_until=None,
               next_run_at='2026-11-12T01:00:00+00:00')
    job.update(changes)
    assert release.safe_scheduled_job(job, now=now) is expected


def test_inventory_wait_only_allows_cutover_with_a_safe_retry_window():
    from datetime import datetime, timezone

    now = datetime(2026, 11, 12, tzinfo=timezone.utc)
    job = dict(kind="subscription_reconcile", stage="inventory", state="waiting_retry", failure_code="inventory_not_current",
               started_at=now.isoformat(), lease_until=None, next_run_at="2026-11-12T00:09:00+00:00")
    assert release.safe_scheduled_job(job, now=now)
    assert not release.safe_scheduled_job({**job, "next_run_at": "2026-11-12T00:05:00+00:00"}, now=now)
    assert not release.safe_scheduled_job({**job, "lease_until": "2026-11-12T00:01:00+00:00"}, now=now)
    assert not release.safe_scheduled_job({**job, "stage": "reconcile"}, now=now)
    assert not release.safe_scheduled_job({**job, "cancel_requested": 1}, now=now)


@pytest.mark.parametrize('deferred', [False, True])
def test_future_job_survives_backup_and_cutover_unchanged(prepared, deferred):
    from datetime import datetime, timedelta, timezone
    path = prepared.root / 'data/automedia.sqlite'
    following = (datetime.now(timezone.utc) + timedelta(hours=4)).isoformat()
    kind, stage, started = (
        ('telegram_sync', 'sync', datetime.now(timezone.utc).isoformat())
        if deferred else ('asset_inventory_scan', 'queued', None)
    )
    with sqlite3.connect(path) as conn:
        for field in ('started_at', 'lease_until', 'next_run_at', 'kind', 'stage'):
            conn.execute('ALTER TABLE job_run ADD COLUMN ' + field + ' TEXT')
        conn.execute(
            "INSERT INTO job_run(state,next_run_at,kind,stage,started_at) VALUES('queued',?,?,?,?)",
            (following, kind, stage, started),
        )
    subject = verified(prepared)
    subject.switch()
    with sqlite3.connect(path) as conn:
        assert conn.execute('SELECT state,next_run_at,started_at,lease_until,kind,stage FROM job_run').fetchall() == [
            ('queued', following, started, None, kind, stage)]


def test_future_job_becoming_due_blocks_cutover(prepared):
    from datetime import datetime, timedelta, timezone
    path = prepared.root / 'data/automedia.sqlite'
    following = (datetime.now(timezone.utc) + timedelta(hours=4)).isoformat()
    with sqlite3.connect(path) as conn:
        for field in ('started_at', 'lease_until', 'next_run_at'):
            conn.execute('ALTER TABLE job_run ADD COLUMN ' + field + ' TEXT')
        conn.execute("INSERT INTO job_run(state,next_run_at) VALUES('queued',?)", (following,))
    subject = verified(prepared)
    with sqlite3.connect(path) as conn:
        conn.execute('UPDATE job_run SET next_run_at=?', (datetime.now(timezone.utc).isoformat(),))
    with pytest.raises(release.ReleaseBusy):
        subject.switch()
    assert not json.loads(subject.state_path.read_text()).get('switch_started')
    assert subject.image == 'base'


@pytest.mark.parametrize('fault', [None, 'startup', 'recovery'])
def test_image_only_release_works_without_host_sources_and_keeps_recovery(prepared, fault):
    prepared.control['deployment_mode'] = 'image'
    release.write_json(prepared.backup / 'release.json', prepared.control)
    import shutil
    shutil.rmtree(prepared.root / 'app')
    shutil.rmtree(prepared.root / 'WebFrontend')
    subject = verified(prepared)
    assert not (subject.backup / 'source/app').exists()
    subject.fault = fault
    if fault:
        with pytest.raises(RuntimeError):
            subject.switch()
        assert subject.image == ('base' if fault == 'recovery' else 'hold')
    else:
        subject.switch()
        assert subject.image == 'candidate'
    assert not (subject.root / 'app').exists()
    assert not (subject.root / 'WebFrontend').exists()
    assert not (subject.backup / 'previous-source').exists()
    assert (subject.root / 'data/strm-sign.key').read_bytes() == b'unchanged signing key'
    if fault:
        with sqlite3.connect(subject.root / 'data/automedia.sqlite') as conn:
            assert conn.execute('SELECT id FROM asset_delivery_receipt').fetchall() == [('new-receipt',)]


def test_new_preparation_records_image_deployment_without_host_checkout(prepared, monkeypatch):
    import shutil
    shutil.rmtree(prepared.root / 'app')
    shutil.rmtree(prepared.root / 'WebFrontend')
    images = {
        'test-automedia': {'Image': 'base', 'State': {'Running': True}},
        'candidate': {'Id': 'candidate', 'Config': {'Env': []}},
        'hold': {'Id': 'hold', 'Config': {'Env': [
            'AUTOMEDIA_DISABLE_WORKER=true', 'AUTOMEDIA_ASSET_DELIVERY_HOLD=true',
            'AUTOMEDIA_PLAYER_SUBSCRIPTIONS_HOLD=true']}},
    }
    monkeypatch.setattr(release.subprocess, 'check_output', lambda args: json.dumps([images[args[-1]]]).encode())
    monkeypatch.setattr(release, 'deployment_alias', lambda *args: 'test-image')
    probes = {'nas_release_probe.py': b'# candidate login contract', 'nas_offline_boot.py': b'# candidate boot'}
    (prepared.staging / 'tools').mkdir()
    for name, content in probes.items():
        (prepared.staging / 'tools' / name).write_bytes(content)
    backup = prepared.backup.parent / 'image-only'
    control = release.prepare(prepared.root, prepared.staging, backup, 'candidate', 'hold', 'test-automedia')
    for name, content in probes.items():
        assert (backup / name).read_bytes() == content
    assert control['deployment_mode'] == 'image'
    assert json.loads((backup / 'release.json').read_text())['deployment_mode'] == 'image'
    assert json.loads((backup / 'runtime-files.json').read_text()) == {
        'app/main.py': release.hashlib.sha256(b'new').hexdigest(),
        'WebFrontend/dist/index.html': release.hashlib.sha256(b'new').hexdigest(),
    }
