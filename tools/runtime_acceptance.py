"""Verify the published NAS runtime on isolated data with real child processes."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile

FIXTURE = Path("/fixture")
RECORD = Path("/opt/automedia/code-release.json")
PUBLIC = Path("/run/automedia-updates/status")


def inside(mode):
    sys.path[:0] = ["/opt/automedia", "/app"]
    import code_registry
    import supervisor
    from code_package import extract, sha
    from code_update import point
    base = json.loads(RECORD.read_bytes())
    package = Path("/opt/automedia/app-code.zip")
    if mode == "seed":
        from app.db import Database
        from app import migrations
        from unittest.mock import patch
        previous_schema = [entry for entry in migrations.discover() if entry[0] < 115]
        with patch.object(migrations, "discover", return_value=previous_schema):
            Database.initialize()
        with closing(Database.connect()) as conn, conn:
            assert not conn.execute("SELECT 1 FROM schema_migration WHERE version LIKE 'v115_%'").fetchone()
            conn.execute("INSERT INTO subscription(id,tmdb_id,kind,title,created_at) VALUES('sample',12000,'movie','Fixture','2026-01-01')")
            conn.execute("INSERT INTO player_subscription_id VALUES(27,'sample','2026','2026-01-01')")
            conn.executemany("INSERT INTO schema_migration VALUES (?, '2025-01-01')",
                             [("v12_telegram_source",), ("v13_telegram_resource",)])
            conn.execute("CREATE TABLE acceptance_fact(id TEXT PRIMARY KEY)")
            conn.execute("INSERT INTO acceptance_fact VALUES('before-cutover')")
        with ZipFile(package) as archive:
            original = {name: archive.read(name) for name in archive.namelist()}
        for kind in ("web", "bad", "backend"):
            files = original.copy()
            if kind == "web":
                files["WebFrontend/dist/index.html"] = b'<button>load</button><script type="module" src="/assets/old-page.js"></script>'
                files["WebFrontend/dist/assets/old-page.js"] = (b"const b=document.querySelector('button');"
                    b"b.onclick=async()=>{b.textContent=(await import('./old-chunk.js')).default}")
                files["WebFrontend/dist/assets/old-chunk.js"] = b'export default "retained"'
            else:
                files["app/main.py"] = (b'raise RuntimeError("synthetic candidate failure")' if kind == "bad"
                                        else b'# acceptance backend\n' + files["app/main.py"])
            revision = sha((kind + base["revision"]).encode())[:40]
            buf = io.BytesIO()
            with ZipFile(buf, "w", compression=ZIP_DEFLATED) as archive:
                for name, body in files.items():
                    archive.writestr(name, body)
            payload = FIXTURE / (kind + ".zip")
            payload.write_bytes(buf.getvalue())
            version = base["version"].split("-")[0] + ("-beta." + revision[:12] if "-beta." in base["version"] else "")
            record = dict(base, revision=revision, version=version, index=sha(files["WebFrontend/dist/index.html"]),
                          package=sha(payload.read_bytes()), backend=base["backend"] if kind == "web" else sha(files["app/main.py"]))
            (FIXTURE / (kind + ".json")).write_text(json.dumps(record))
            if kind == "web":
                directory = PUBLIC / "code" / base["revision"] / revision
                directory.mkdir(parents=True)
                extract(payload, directory, record)
                point(directory.parent, "current", revision)
        return
    if mode != "serve":
        raise ValueError("unknown_acceptance_mode")
    from release_catalog import release_repository

    discover, download = code_registry.discover, code_registry.download
    def candidate(channel):
        kind = (FIXTURE / "target").read_text()
        if kind != "base":
            return json.loads((FIXTURE / (kind + ".json")).read_bytes()), {"fixture": kind}
        if (FIXTURE / "offline").exists():
            return base, {"fixture": kind}
        code_registry.catalog_source = lambda _: f"{release_repository(channel)}:release-" + (
            "beta-" if "-beta." in base["version"] else "") + base["revision"]
        record, layer = discover(channel)
        assert record == base
        return record, layer
    def payload(layer, path, *, channel):
        if "fixture" in layer:
            source = package if layer["fixture"] == "base" else FIXTURE / (layer["fixture"] + ".zip")
            shutil.copyfile(source, path)
        else:
            download(layer, path, channel=channel)
    def checkpoint(phase):
        marker = FIXTURE / "fault"
        if marker.exists() and marker.read_text() == phase:
            (Path("/data") / ("checkpoint-" + phase)).touch()
            while marker.exists():
                time.sleep(.1)

    verify, save = supervisor.ProcessCode.verify, supervisor.Supervisor.save_transaction
    def verify_candidate(code, record, *, restarted, probe=None):
        journal = code.owner.state.get("transaction") or {}
        if journal.get("target") == record["revision"] and not journal.get("verified"):
            checkpoint("pending")
        return verify(code, record, restarted=restarted, probe=probe)
    def save_verified(owner, transaction):
        save(owner, transaction)
        if transaction and transaction.get("verified"):
            checkpoint("verified")
    supervisor.ProcessCode.verify = verify_candidate
    supervisor.Supervisor.save_transaction = save_verified
    code_registry.discover, code_registry.download = candidate, payload
    sys.argv = [sys.argv[0]]
    supervisor.main()


def docker(*args, **kwargs):
    return subprocess.check_output(["docker", *map(str, args)], **kwargs)


def wait(read, *, seconds=150):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            result = read()
            if result:
                return result
        except (FileNotFoundError, ValueError, ConnectionError):
            pass
        time.sleep(.3)
    raise TimeoutError("runtime_acceptance_timeout")


def recovered_update_ready(status):
    run = status.get("run") or {}
    # Boot persists the finished recovery before publishing the refreshed component list.
    return (run.get("phase") in {"failed", "succeeded"}
            and any(item["id"] == "automedia" and item["canUpdate"] for item in status["components"]))


def exercise(root, normal, hold, registry, browser, *, restart_daemon=False, offline=False):
    name = "automedia-accept-" + uuid4().hex[:16]
    store = root / "store"
    status = store / "channel/status"
    fixture = root / "fixture"
    data = root / "data"
    for directory in (data, fixture, status, store / "channel/requests", store / "private", store / "registry"):
        directory.mkdir(parents=True)
        if os.getuid() == 0:
            os.chown(directory, 1000, 1001)
    if registry:
        shutil.copyfile(registry, store / "registry/config.json")
        (store / "registry/config.json").chmod(0o600)
    if offline:
        (fixture / "offline").touch()
    driver = Path(__file__).resolve()
    volumes = ["-v", f"{data}:/data", "-v", f"{fixture}:/fixture", "-v", f"{driver}:/accept.py:ro"]
    docker("run", "--rm", "--network", "none", "--user", "1000:1001", *volumes, "-v", f"{status}:{PUBLIC}",
           "--entrypoint", "python", normal, "-I", "/accept.py", "seed")
    base = json.loads(docker("run", "--rm", "--network", "none", "--tmpfs", "/data",
                             "--entrypoint", "cat", normal, str(RECORD)))
    database = data / "automedia.sqlite"
    with closing(sqlite3.connect(database)) as conn:
        # Model a consistent SQLite backup on an offline, read-only mount.
        assert conn.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete"
    before = database.read_bytes()
    inspection = ["--rm", "--network", "none", "--read-only", "--tmpfs", "/tmp:mode=1777", "--user", "1000:1001",
                  "-v", f"{data}:/data:ro", "--entrypoint", "python", normal, "-I", "/opt/automedia/supervisor.py"]
    preflight = json.loads(docker("run", *inspection, "--migration-preflight"))
    assert preflight["state"] == "ready" and preflight["targetRevision"] == base["revision"]
    assert preflight["targetVersion"] == base["version"] and len(preflight["pendingMigrations"]) >= 2
    if "@sha256:" in normal:
        assert preflight["holdImage"].split(":", 1)[0] == normal.split("@", 1)[0]
    assert database.read_bytes() == before and not (data / ".automedia-migration-receipt.json").exists()
    channel = "beta" if "-beta." in base["version"] else "stable"
    retained = str(uuid4())
    old_request = str(uuid4())
    old_base, old_target = (uuid4().hex + "0" * 8 for _ in range(2))
    old_folder = status / "code" / old_base
    old_folder.mkdir()
    (old_folder / "current").symlink_to(old_target)
    (store / "private/state.json").write_text(json.dumps(dict(
        releaseChannel=channel, handled=[retained],
        transaction=dict(kind="code", base=old_base, target=old_target, previous=None, restart=True, verified=True, official={}),
        status=dict(available=True, components=[], run=dict(id=old_request, phase="validating", services=["automedia"],
                                                             startedAt=datetime.now(timezone.utc).isoformat())))))
    (fixture / "target").write_text("base")
    volumes[3] += ":ro"
    args = ["--init", "--name", name, "--restart", "unless-stopped", "--read-only", "--tmpfs", "/tmp:mode=1777",
            "--user", "0:0", "--cap-drop", "ALL", "--security-opt", "no-new-privileges:true",
            "-p", "127.0.0.1::1158", *volumes, "-v", f"{store}:/opt/automedia/private/store",
            "-v", f"{store}/registry:/opt/automedia/private/store/registry:ro", "-v", f"{status}:{PUBLIC}:ro", "-v", f"{store}/channel/requests:/run/automedia-updates/requests",
            "-e", "AUTOMEDIA_DISABLE_WORKER=true", "-e", "AUTOMEDIA_ADMIN_PASSWORD=" + secrets.token_urlsafe(24)]
    for cap in ["KILL", "SETUID", "SETGID", "DAC_OVERRIDE"]:
        args.extend(["--cap-add", cap])

    def view():
        return json.loads((status / "current.json").read_bytes())["status"]
    def terminal():
        run = view().get("run")
        return run if run and run["phase"] in ("failed", "succeeded") else None
    def begin(operation, *, check_first=False):
        program = ("from app.services.system_updates import SystemUpdates;from pathlib import Path;"
                   "print(SystemUpdates(Path('/run/automedia-updates')).submit(" + repr(operation)
                   + (", ['automedia']" if operation == "update" else "")
                   + (", check_first=True" if check_first else "") + ").requestId)")
        return docker("exec", "-u", "1000:1001", name, "python", "-c", program).decode().strip()
    def finish(accepted, expected):
        run = wait(lambda: (run if (run := terminal()) and run["id"] == accepted else None))
        if run["phase"] != expected:
            raise AssertionError(f"Request ended in {run['phase']}: {run['message']}")
    def submit(operation, expected="succeeded", *, check_first=False):
        finish(begin(operation, check_first=check_first), expected)
    def child():
        return docker("exec", name, "python", "-c",
            "from pathlib import Path;ps=[p for p in Path('/proc').glob('[0-9]*') "
            "if (p/'cmdline').read_bytes().strip(b'\\0').split(b'\\0')[-2:]==[b'-m',b'app.main']];"
            "assert len(ps)==1;print(ps[0].name)").strip()
    def facts():
        with closing(sqlite3.connect(data / "automedia.sqlite")) as db:
            assert db.execute("SELECT id,subscription_id FROM player_subscription_id WHERE subscription_id='sample'").fetchone() == (27, "sample")
            return {row[0] for row in db.execute("SELECT id FROM acceptance_fact")}
    docker("run", "-d", *args, "--entrypoint", "python", normal, "-I", "/accept.py", "serve")
    browser_process = None
    try:
        wait(lambda: recovered_update_ready(view()))
        migration = json.loads(docker("run", *inspection, "--migration-receipt"))
        assert migration["state"] == "succeeded" and migration["targetRevision"] == base["revision"]
        assert migration["pendingMigrations"] == preflight["pendingMigrations"]
        assert json.loads((status / "install-context.json").read_bytes())["planToken"]
        assert facts() == {"before-cutover"}
        history = json.loads((status / "request-history.json").read_bytes())
        assert any(entry["run"]["id"] == old_request and entry["run"]["phase"] == "succeeded" for entry in history)
        assert os.readlink(old_folder / "current") == old_target
        with closing(sqlite3.connect(data / "automedia.sqlite")) as db, db:
            assert db.execute("SELECT 1 FROM schema_migration WHERE version='v115_episode_inventory_projection'").fetchone()
            assert db.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name='episode_rematch_pending_subscription'").fetchone()
            assert db.execute("SELECT COUNT(*) FROM schema_migration WHERE version IN "
                              "('v12_telegram_source','v13_telegram_resource')").fetchone() == (2,)
            db.execute("INSERT INTO acceptance_fact VALUES('after-cutover')")
        docker("exec", "-u", "1000:1001", name, "python", "-c",
               "import os;assert not os.access('/opt/automedia/private/store/private/state.json',os.R_OK);"
               "assert not os.access('/opt/automedia/private/store/registry/config.json',os.R_OK);"
               "assert not os.access('/run/automedia-updates/status',os.W_OK);assert not os.path.exists('/var/run/docker.sock')")
        original = child()
        if browser:
            program = """const {chromium}=require('playwright'); (async()=>{
              const b=await chromium.launch({executablePath:process.argv[1]});
              try {const p=await b.newPage();await p.goto(process.argv[2]);
                await p.getByRole('button',{name:'load'}).waitFor();console.log('opened');
                await new Promise(resolve=>process.stdin.once('data', resolve));
                await p.getByRole('button',{name:'load'}).click();await p.getByText('retained').waitFor();
                await p.reload();await p.locator('#root').waitFor({state:'attached'});
              } finally {await b.close()} })().catch(e=>{console.error(e);process.exit(1)})"""
            port = docker("port", name, "1158/tcp").decode().strip()
            browser_process = subprocess.Popen([*browser[:1], "-e", program, browser[1], "http://" + port],
                            cwd=Path(__file__).resolve().parents[1] / "WebFrontend", stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            if browser_process.stdout.readline().strip() != b"opened":
                raise RuntimeError("previous_page_not_loaded")
        submit("update")
        assert child() == original
        if browser_process:
            browser_process.stdin.write(b"verified\n")
            browser_process.stdin.close()
            assert browser_process.wait(timeout=65) == 0
        (fixture / "target").write_text("backend")
        submit("check")
        with closing(sqlite3.connect(data / "automedia.sqlite")) as db, db:
            db.execute("""INSERT INTO job_run(id,module,kind,title,source,dedupe_key,state,created_at,updated_at)
                        VALUES('test-drain','system','acceptance','acceptance','test','test','queued',
                               CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)""")
        cancelled = begin("update")
        wait(lambda: json.loads((status / "automatic-policy.json").read_bytes()).get("drain") == {"tasks": 0, "jobs": 1})
        assert json.loads((status / "install-context.json").read_bytes())["blockers"] == {"taskIds": [], "jobIds": ["test-drain"]}
        docker("exec", "-u", "1000:1001", name, "python", "-c",
               "from app.services.system_updates import SystemUpdates;from pathlib import Path;from uuid import UUID;"
               "SystemUpdates(Path('/run/automedia-updates')).cancel(UUID(" + repr(cancelled) + "))")
        finish(cancelled, "failed")
        wait(lambda: not (status / "draining").exists())
        assert terminal()["message"] == "更新已取消" and child() == original
        with closing(sqlite3.connect(data / "automedia.sqlite")) as db, db:
            assert db.execute("SELECT state FROM job_run WHERE id='test-drain'").fetchone() == ("queued",)
            db.execute("DELETE FROM job_run WHERE id='test-drain'")
        rollback_request = None
        for target, expected in (("bad", "failed"), ("backend", "succeeded")):
            (fixture / "target").write_text(target)
            submit("update", expected, check_first=True)
            if target == "bad":
                rollback = terminal()
                rollback_request = rollback["id"]
                step = next(step for step in rollback["steps"] if step["service"] == "automedia")
                assert step["state"] == "recovered" and base["version"] in step["message"]
            link = (status / "code" / base["revision"] / "current").readlink().name
            assert link == (base["revision"] if target == "bad" else json.loads((fixture/"backend.json").read_bytes())["revision"])
        assert child() != original and facts() == {"before-cutover", "after-cutover"}
        (fixture / "target").write_text("base")
        submit("check")
        for phase, outcome in (("pending", "failed"), ("verified", "succeeded")):
            fault = fixture / "fault"
            fault.write_text(phase)
            accepted = begin("update")
            wait((data / ("checkpoint-" + phase)).exists)
            if phase == "verified" and restart_daemon:
                subprocess.run(["systemctl", "restart", "docker"], check=True)
                wait(lambda: subprocess.run(["docker", "info"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0)
            else:
                # Kill only the fixed acceptance supervisor in this container.
                result = subprocess.run(["docker", "exec", name, "python", "-c",
                       "from pathlib import Path;import os,signal;ps=[p for p in Path('/proc').glob('[0-9]*') "
                       "if p.name!='1' and (p/'cmdline').read_bytes().strip(b'\\0').split(b'\\0')[-2:]==[b'/accept.py',b'serve']];"
                       "assert len(ps)==1;os.kill(int(ps[0].name),signal.SIGKILL)"])
                if result.returncode not in (0, 137):
                    result.check_returncode()
            fault.unlink()
            finish(accepted, outcome)
            wait(lambda: docker("inspect", "-f", "{{.State.Health.Status}}", name).strip() == b"healthy")
        assert (status / "code" / base["revision"] / "current").readlink().name == base["revision"]
        submit("check")
        assert rollback_request
        receipt = json.loads(docker("exec", "-u", "1000:1001", name, "python", "-c",
            "import sys;from pathlib import Path;from uuid import UUID;from app.services.system_updates import SystemUpdates;"
            "print(SystemUpdates(Path('/run/automedia-updates')).request_status(UUID(sys.argv[1])).model_dump_json())",
            rollback_request))
        assert receipt["state"] == "finished" and receipt["run"]["phase"] == "failed"
        assert any(step["state"] == "recovered" and base["version"] in step["message"] for step in receipt["run"]["steps"])
        assert retained in json.loads(docker("exec", name, "cat", "/opt/automedia/private/store/private/state.json"))["handled"]
        docker("stop", "-t", "65", name)
        if hold:
            pause_args = args.copy()
            pause_args[pause_args.index(name)] = name + "-hold"
            pause = docker("run", "-d", *pause_args, hold, "python", "-I", "/opt/automedia/supervisor.py").decode().strip()
            try:
                wait(lambda: docker("inspect", "-f", "{{.State.Health.Status}}", pause).strip() == b"healthy")
                docker("exec", pause, "python", "-c", "import os;assert all(os.getenv('AUTOMEDIA_'+v)=='true' for v in ('DISABLE_WORKER','PLAYER_SUBSCRIPTIONS_HOLD','ASSET_DELIVERY_HOLD'))")
            finally:
                docker("rm", "-f", pause)
        assert facts() == {"before-cutover", "after-cutover"}
        return {"webProcessPreserved": True, "badBackendRolledBack": True, "retrySucceeded": True, "drainCancelled": True,
                "dataPreserved": True, "registry": not offline, "daemonRestart": restart_daemon,
                "browser": bool(browser), "hold": bool(hold), "journalRecovery": ["pending", "verified"],
                "imagePreflight": True, "migrationReceipt": True}
    finally:
        if browser_process and browser_process.poll() is None:
            browser_process.kill()
            browser_process.wait()
        docker("rm", "-f", name)


def main():
    from release_catalog import Catalog
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--disposable-ci", action="store_true")
    mode.add_argument("--disposable-beta-vm", action="store_true")
    parser.add_argument("--catalog", type=Path, required=True)
    parser.add_argument("--registry-config", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--browser", nargs=2, required=True)
    args = parser.parse_args()
    if os.getuid() or os.environ.get("DOCKER_HOST") or os.environ.get("DOCKER_CONTEXT", "default") != "default":
        raise RuntimeError("disposable_local_runner_required")
    if args.disposable_ci and os.environ.get("GITHUB_ACTIONS") != "true":
        raise RuntimeError("disposable_ci_required")
    if args.disposable_beta_vm:
        subprocess.run(["systemd-detect-virt", "--vm", "--quiet"], check=True)
    if docker("ps", "-aq").strip():
        # BuildKit's buildx_buildkit container may be present on hosted runners.
        existing = docker("ps", "-a", "--format", "{{.Names}}").decode().splitlines()
        if any(not name.startswith("buildx_buildkit_") for name in existing):
            raise RuntimeError("disposable_daemon_required")
    catalog = Catalog.parse(args.catalog.read_bytes())
    with tempfile.TemporaryDirectory(prefix="automedia-runtime-accept-") as folder:
        result = exercise(Path(folder), catalog.images["normal"], catalog.images["hold"], args.registry_config,
                          args.browser, restart_daemon=True)
    args.output.write_text(json.dumps(result))


if __name__ == "__main__":
    if sys.argv[1:] in (["serve"], ["seed"]):
        inside(sys.argv[1])
    else:
        main()
