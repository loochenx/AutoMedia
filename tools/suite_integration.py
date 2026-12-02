"""Real Docker fault acceptance on a disposable CI runner, never the NAS daemon.

Runs on GitHub Actions or an explicitly selected disposable local VM. All identities/data are synthetic.
The daemon restart is intentionally confined to that dedicated runner.
"""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import subprocess
import time
from uuid import uuid4

from release_catalog import Catalog, REPOSITORY

ROOT = Path('/vol1/1000/Docker/automedia')
WORK = Path('/vol1/1000/Docker/automedia-updates')
MEDIA = Path('/vol1/1000/Media')
NAMES = ['automedia', 'automedia-drivemby-size-relay', 'automedia-drivemby-agent', 'automedia-update-controller', 'pansou-app']


def docker(*args, capture=True):
    return subprocess.check_output(['docker', *map(str, args)], stderr=subprocess.STDOUT) if capture else subprocess.run(['docker', *map(str, args)], check=True)


def inspect(name):
    return json.loads(docker('inspect', name))[0]


def wait(predicate, *, seconds=240, progress=None):
    deadline = time.monotonic() + seconds
    next_report = time.monotonic() + 30
    while time.monotonic() < deadline:
        try:
            value = predicate()
            if value:return value
        except (OSError, ValueError, subprocess.CalledProcessError, KeyError):
            pass
        if progress and time.monotonic() >= next_report:
            try:print('suite recovery progress:',json.dumps(progress()),flush=True)
            except (OSError, ValueError, subprocess.CalledProcessError, KeyError):pass
            next_report=time.monotonic()+30
        time.sleep(.1)
    raise RuntimeError('integration_deadline_exceeded')


def state():return json.loads((WORK/'channel/status/current.json').read_bytes())['status']


def request(service='drivemby-size-relay'):
    identifier=str(uuid4())
    path=WORK/'channel/requests/request.json'
    value={'id':identifier,'operation':'update','services':[service],'automatic':None,'createdAt':datetime.now(timezone.utc).isoformat()}
    temporary=path.with_suffix('.new');temporary.write_text(json.dumps(value));os.chown(temporary,1000,1001);temporary.chmod(0o600);temporary.replace(path)
    return identifier


def seed(image, name):
    container='automedia-suite-seed-'+name
    docker('create','--name',container,'--network','none','--tmpfs','/data:size=1m',image)
    try:
        docker('commit','--change','LABEL org.opencontainers.image.revision=integration-seed',container,'automedia-'+name+':seed')
        return 'automedia-'+name+':seed'
    finally:docker('rm',container)


def identify_synthetic_media(media: Path):
    ordinary = media/'电影/Other/other.strm'
    if ordinary.exists():
        ordinary.unlink()
        ordinary.parent.rmdir()
    files = sorted(media.rglob('video.strm'))
    if len(files) != 4:
        raise ValueError('synthetic_media_count_invalid')
    for index, path in enumerate(files):
        (path.parent/'movie.nfo').write_text(
            f'<movie><title>Fixture{index}</title><uniqueid type="tmdb" default="true">{900000001+index}</uniqueid></movie>')


def install_source_payload(root: Path, archive: Path):
    from release_bundle import unpack
    source=root/'source'
    unpack(archive,source)
    for path in source.iterdir():
        destination=root/path.name
        if destination.exists():
            raise RuntimeError('integration_source_target_exists')
        path.rename(destination)
    source.rmdir()


def setup(catalog, config, *, beta=False):
    if ROOT.exists() or WORK.exists():raise RuntimeError('integration_paths_already_exist')
    for folder in [ROOT,ROOT/'data',WORK/'channel/status',WORK/'channel/requests',WORK/'private',WORK/'registry',MEDIA]:folder.mkdir(parents=True)
    shutil.copy2(config,WORK/'registry/config.json')
    os.environ['DOCKER_CONFIG']=str(WORK/'registry')
    images={role:inspect_ref(reference) for role,reference in catalog.images.items()}
    aliases={role:seed(images[role],role) for role in ['normal','relay','updater']}
    for source,target in [(aliases['normal'],'automedia:current'),(aliases['relay'],'automedia-relay:current'),(aliases['updater'],'automedia-updater:current')]:docker('tag',source,target)
    payload='automedia-suite-source'
    docker('create','--name',payload,'--network','none','--tmpfs','/data:size=1m',images['normal'])
    try:docker('cp',payload+':/opt/automedia/release.tar.gz',ROOT/'payload.tar.gz')
    finally:docker('rm',payload)
    install_source_payload(ROOT,ROOT/'payload.tar.gz')
    (ROOT/'payload.tar.gz').unlink()
    (ROOT/'.env').write_text('AUTOMEDIA_ADMIN_PASSWORD=integration-only-password\nAUTOMEDIA_COOKIE_SECURE=false\n')
    # Everything below is synthetic. No production credentials or cloud cookies.
    (ROOT/'data/strm-sign.key').write_bytes(b'x'*32)
    (ROOT/'data/strm-sign.key').chmod(0o600)
    for path in [ROOT,WORK,MEDIA]:
        subprocess.run(['chown','-R','1000:1001',str(path)],check=True)
    init = """
from app.db import Database, SubscriptionRepo
from app.pipeline_store import PipelineStore
Database.initialize()
conn = Database.connect()
repo = SubscriptionRepo(conn)
sub = {'id':'suite-held-sub','title':'Synthetic held search','tmdb_id':991991,'kind':'tv','enabled':True,'season':1,'start_episode':1}
repo.add(sub)
store = PipelineStore(conn)
for episode in range(1, 5):
    task, _ = store.create_task(sub, 1, episode)
    store.set_fields(task['id'], delivery_hold_reason='delivery_root_binding_invalid',
                     next_run_at='2000-01-01T00:00:00+00:00')
conn.close()
"""
    docker('run','--rm','--network','none','--tmpfs','/tmp:size=8m','-v',str(ROOT/'data')+':/data','-e','AUTOMEDIA_ADMIN_PASSWORD=integration-only-password','--entrypoint','python',images['normal'],'-c',init)
    with closing(sqlite3.connect(ROOT/'data/automedia.sqlite')) as connection:
        connection.execute('CREATE TABLE suite_test_fact(id INTEGER PRIMARY KEY,value TEXT)')
        connection.execute("INSERT INTO suite_test_fact VALUES(1,'before')")
        connection.commit()
    subprocess.run(['chown','-R','1000:1001',str(ROOT/'data')],check=True)
    # Set up a fake Agent identity + evidence using the published fixture only.
    fixture=WORK/'fixture';fixture.mkdir();os.chown(fixture,1000,1001)
    docker('run','--rm','--network','none','--tmpfs','/data:size=1m','--tmpfs','/tmp:size=8m','-v',str(fixture)+':/fixture','--entrypoint','python',images['updater'],'/controller/drivemby_size_relay_fixture.py','prepare','/fixture')
    MEDIA.rmdir()
    (fixture/'media').rename(MEDIA)
    identify_synthetic_media(MEDIA)
    subprocess.run(['chown','-R','1000:1001',str(MEDIA)],check=True)
    shutil.copy2(fixture/'key',ROOT/'data/strm-sign.key')
    os.chown(ROOT/'data/strm-sign.key',1000,1001)
    (ROOT/'data/strm-sign.key').chmod(0o600)
    # Use the real relay ASGI application with a synthetic cloud transport.
    # Namespace firewall rules do not survive its recreation on daemon restart;
    # a live upstream would reject this fake token and erase the fake identity.
    shutil.copy2(ROOT/'tools/drivemby_size_relay_fixture.py',fixture/'fixture.py')
    (fixture/'results').mkdir()
    subprocess.run(['chown','-R','1000:1001',str(fixture)],check=True)
    configure=("from contextlib import closing;from pathlib import Path;"
               "from app.db import Database;from app.config import AppConfig,AppPaths;"
               "from app.application.asset_inventory import register_root,scan_root;from app.services.library_inventory import LibraryInventory;"
               "c=Database.connect();r=register_root(c,Path('/media'),initialize_marker=True,mount_confirmed=True);"
               "v=scan_root(c,r['id'],signing_key=AppPaths.STRM_KEY.read_bytes());assert v['status']=='published';"
               "cfg=AppConfig(localMediaRoot='/media',inventory={'source':'filesystem','rootId':r['id'],'bindingVersion':r['binding_version']});cfg.save();LibraryInventory(c,lambda:cfg).require_current();c.close()")
    docker('run','--rm','--network','none','--tmpfs','/tmp:size=8m','-v',str(ROOT/'data')+':/data','-v',str(MEDIA)+':/media',
           '--entrypoint','python',images['normal'],'-c',configure)
    official='registry.cn-hangzhou.aliyuncs.com/inch-studio/drivemby-agent:latest';docker('pull',official)
    common={'network_mode':'bridge','restart':'unless-stopped'}
    services={
      'automedia':{**common,'container_name':'automedia','image':'automedia:current','volumes':[str(ROOT/'data')+':/data',str(MEDIA)+':/media',str(WORK/'channel/status')+':/run/automedia-updates/status:ro',str(WORK/'channel/requests')+':/run/automedia-updates/requests'],
                   'ports':['172.17.0.1:8097:8098','127.0.0.1:11158:1158'],'environment':{'AUTOMEDIA_ADMIN_PASSWORD':'integration-only-password','AUTOMEDIA_DISABLE_WORKER':'true','AUTOMEDIA_AGENT_PLAYBACK_ENABLED':'true','AUTOMEDIA_AGENT_UPSTREAM_URL':'http://172.17.0.1:18097'}},
      'drivemby-agent':{**common,'container_name':'automedia-drivemby-agent','image':official,'user':'0:0','cap_drop':['ALL'],'cap_add':['DAC_OVERRIDE'],'security_opt':['no-new-privileges:true'],
                        'ports':['172.17.0.1:18097:8097'],'environment':{'DRIVEMBY_URL':'http://127.0.0.1:8099'},'volumes':[str(fixture/'agent-data')+':/data',str(MEDIA)+':/media:ro']},
      'drivemby-size-relay':{'container_name':'automedia-drivemby-size-relay','image':'automedia-relay:current','restart':'unless-stopped','network_mode':'service:drivemby-agent','user':'0:0','cap_drop':['ALL'],'cap_add':['NET_ADMIN','SETPCAP','DAC_OVERRIDE'],'security_opt':['no-new-privileges:true'],'read_only':True,'tmpfs':['/tmp:size=8m','/data:size=1m'],
         'volumes':[str(MEDIA)+':/media:ro',str(fixture)+':/fixture:ro',str(fixture/'status')+':/fixture/status',str(fixture/'results')+':/fixture/results'],
         'entrypoint':['/usr/local/sbin/automedia-relay-init.sh','python','/fixture/fixture.py'],
         'environment':{'PYTHONPATH':'/app'},
         'command':['serve','/fixture','--result-dir','/fixture/results'],
         'healthcheck':{'test':['CMD','python','-c',"import urllib.request;urllib.request.urlopen('http://127.0.0.1:8099/healthz',timeout=10)"],'interval':'2s','timeout':'15s','retries':10}},
      'update-controller':{**common,'container_name':'automedia-update-controller','image':'automedia-updater:current','user':'1000:1001','group_add':[str(Path('/var/run/docker.sock').stat().st_gid)],'read_only':True,'cap_drop':['ALL'],'security_opt':['no-new-privileges:true'],'tmpfs':['/tmp:size=32m','/data:size=1m'],
         'volumes':['/var/run/docker.sock:/var/run/docker.sock',str(ROOT)+':'+str(ROOT),str(WORK)+':'+str(WORK),str(WORK/'registry')+':/registry:ro'],
         'environment':{'AUTOMEDIA_RELEASE_CATALOG':REPOSITORY+(':release-beta-' if beta else ':release-')+catalog.revision}},
      'pansou':{**common,'container_name':'pansou-app','image':images['normal'],
         'entrypoint':['python','-c','import time;time.sleep(3600)'],
         'healthcheck':{'test':['CMD','python','-c','pass'],'interval':'2s','timeout':'5s','retries':3},
         'tmpfs':['/data:size=1m']},
    }
    (ROOT/'docker-compose.yml').write_text(json.dumps({'name':'automedia','services':services}))
    os.chown(ROOT/'docker-compose.yml',1000,1001)
    compose('up','-d','drivemby-agent')
    # Block synthetic Agent/relay Internet access in their own namespace. The
    # synthetic preflight uses MockTransport and its own independent namespace.
    docker('run','--rm','--network','container:automedia-drivemby-agent','--cap-drop','ALL','--cap-add','NET_ADMIN','--user','0:0','--tmpfs','/data:size=1m','--entrypoint','sh',images['relay'],'-c',
           'iptables-nft -A OUTPUT -d 127.0.0.0/8 -j ACCEPT && iptables-nft -A OUTPUT -d 172.17.0.0/16 -j ACCEPT && iptables-nft -A OUTPUT -j REJECT')
    # PanSou is outside these fault cases; use a fixed read-only dummy container
    # for inventory so no unrelated search service/network calls are possible.
    compose('up','-d','--no-deps','pansou')
    (WORK/'private/state.json').write_text(json.dumps({'handled':[],'transaction':None,'status':{'available':True,'automatic':False,'components':[]}}))
    os.chown(WORK/'private/state.json',1000,1001)
    compose('up','-d','drivemby-size-relay','automedia','update-controller')
    wait(lambda:inspect('automedia-drivemby-size-relay')['State'].get('Health',{}).get('Status')=='healthy',seconds=90)
    def managed_inventory_ready():
        current = state()
        components = {item['id']: item for item in current.get('components', [])}
        if (set(components) == {'automedia', 'drivemby-size-relay', 'update-controller', 'pansou'}
                and components['automedia']['canUpdate']):
            return current
        return None
    wait(managed_inventory_ready)
    wait(lambda:docker('exec','automedia','python','-c',"import json,urllib.request;assert json.load(urllib.request.urlopen('http://127.0.0.1:1158/readyz',timeout=3))['ready'];print('ready')"),seconds=90)
    return images


def inspect_ref(reference):
    docker('pull',reference)
    return json.loads(docker('image','inspect',reference))[0]['Id']


COMPOSE = ['docker', 'compose', '--project-name', 'automedia', '--project-directory', str(ROOT),
           '--env-file', str(ROOT/'.env'), '-f', str(ROOT/'docker-compose.yml')]


def compose(*args):
    return subprocess.check_output([*COMPOSE, *args], stderr=subprocess.STDOUT)


def crash_executor(snapshot, *, disposable_vm=False):
    """Crash a checked process on the disposable host, not Docker's manual stop.

    Docker kill sets HasBeenManuallyStopped and suppresses the restart monitor.
    Only this guarded CI driver runs as host root; production never sends a
    signal to a host PID.
    """
    if os.getuid() != 0 or (not disposable_vm and os.environ.get('GITHUB_ACTIONS') != 'true'):
        raise RuntimeError('disposable_CI_root_required')
    current = inspect(snapshot['executorName'])
    if (current['Image'] != snapshot['executorImage']
            or (current['Config'].get('Labels') or {}).get('automedia.update.executor') != snapshot['id']
            or not current['State']['Running'] or current['State']['Pid'] <= 1
            or current['HostConfig']['RestartPolicy']['Name'] != 'unless-stopped'):
        raise RuntimeError('fault_executor_identity_invalid')
    os.kill(current['State']['Pid'], signal.SIGKILL)


def append_current_fact(fault):
    # Use the same identity as the application. Writing as host root while a
    # fresh Main is opening SQLite can leave root-owned WAL/SHM files and turn
    # a process-crash test into an unrelated permission failure.
    original_uid,original_gid=os.geteuid(),os.getegid()
    try:
        os.setegid(1001);os.seteuid(1000)
        with closing(sqlite3.connect(ROOT/'data/automedia.sqlite',timeout=15)) as connection:
            connection.execute('INSERT OR IGNORE INTO suite_test_fact VALUES(?,?)',(2 if fault=='kill' else 3,fault))
            connection.commit()
    finally:
        os.seteuid(original_uid);os.setegid(original_gid)


def run_case(images, fault=None, *, disposable_vm=False):
    print('suite case starting:', fault or 'success-and-noop', flush=True)
    agent_before = inspect('automedia-drivemby-agent')
    identifier=request()
    wait(lambda:state().get('run',{}).get('id')==identifier)
    if fault:
        def cutover():
            current=state().get('run') or {}
            if current.get('id')==identifier and current.get('phase')=='failed':raise RuntimeError('suite_failed_before_main_cutover')
            return inspect('automedia')['Image']==images['normal']
        wait(cutover,seconds=300)
        print('main switched; injecting fault:', fault, flush=True)
        append_current_fact(fault)
        plan=WORK/'private'/identifier/'plan.json'
        snapshot=json.loads(plan.read_bytes())
        crash_executor(snapshot, disposable_vm=disposable_vm)
        if fault=='daemon':
            subprocess.run(['systemctl','restart','docker'],check=True,timeout=120)
            wait(lambda:docker('info','--format','{{.ID}}'),seconds=90)
            print('Docker daemon restarted; waiting for the original batch to recover',flush=True)
    def progress():
        snapshot=json.loads((WORK/'private'/identifier/'plan.json').read_bytes())
        helper=inspect(snapshot['executorName'])
        if snapshot['phase']=='recovery_failed':
            failure=WORK/'private'/identifier/'failure.log'
            if failure.exists():print(failure.read_text()[-12000:],flush=True)
            print(docker('logs','--tail','80',snapshot['executorName']).decode(errors='replace'),flush=True)
            raise RuntimeError('suite_recovery_failed:'+identifier)
        return {'run':identifier,'stage':snapshot['phase'],'publicPhase':state()['run']['phase'],
                'running':helper['State']['Running'],'exitCode':helper['State']['ExitCode'],'restarts':helper['RestartCount']}
    final=wait(lambda:state()['run'] if state().get('run',{}).get('id')==identifier and state()['run']['phase'] in ['succeeded','failed'] else None,seconds=600,progress=progress)
    print('suite case finished:', fault or 'success-and-noop', final['phase'], flush=True)
    assert final['phase']==('failed' if fault else 'succeeded'),final
    feedback = json.loads(docker('exec', 'automedia', 'python', '-c',
        "from pathlib import Path;from app.services.system_updates import SystemUpdates;"
        "s=SystemUpdates(Path('/run/automedia-updates')).status();"
        "print(s.runDetails.model_dump_json())"))
    assert feedback['runId'] == identifier and feedback['operation'] == 'update'
    assert feedback['phase'] == final['phase']
    if fault:
        assert feedback['failure']['code'] == 'interrupted'
    else:
        assert feedback['failure'] is None
    with closing(sqlite3.connect(ROOT/'data/automedia.sqlite')) as connection:
        facts=connection.execute('SELECT * FROM suite_test_fact ORDER BY id').fetchall()
        held = connection.execute(
            "SELECT episode,state,delivery_hold_reason,next_run_at,transfer_job_id,lease_until "
            "FROM pipeline_task WHERE subscription_id='suite-held-sub' ORDER BY episode"
        ).fetchall()
    assert held == [(episode, 'pending_search', 'delivery_root_binding_invalid',
                     '2000-01-01T00:00:00+00:00', None, None) for episode in range(1, 5)]
    assert len(facts)==(2 if fault=='kill' else 3)
    if not fault:
        # The next real upgrade and recovery drills must work without a host checkout.
        for name in ('app', 'tools', 'WebFrontend', 'tests', 'docs', 'contracts'):
            assert not (ROOT/name).exists(), name
        assert (ROOT/'.env').is_file() and (ROOT/'docker-compose.yml').is_file()
        for role,name in [('normal','automedia'),('relay','automedia-drivemby-size-relay'),('updater','automedia-update-controller')]:assert inspect(name)['Image']==images[role]
        before=[inspect(name)['Id'] for name in ['automedia','automedia-drivemby-size-relay','automedia-update-controller']]
        noop=request();wait(lambda:state().get('run',{}).get('id')==noop and state()['run']['phase']=='succeeded')
        assert before==[inspect(name)['Id'] for name in ['automedia','automedia-drivemby-size-relay','automedia-update-controller']]
        # Cleanup must leave the current schema-compatible recovery runtime
        # available locally, including after a no-op request and restart drills.
        installed = json.loads((WORK/'private/installed-release.json').read_bytes())
        assert installed['images']['hold'] == images['hold']
        recovery = json.loads(docker('image', 'inspect', images['hold']))[0]
        catalog = Catalog.parse(json.dumps(installed['catalog']).encode())
        catalog.validate_image('hold', recovery)
        from nas_release import validate_image_role
        validate_image_role(recovery, hold=True)
    for name in ['automedia', 'automedia-drivemby-size-relay', 'automedia-update-controller']:
        assert inspect(name)['Config']['Labels']['com.docker.compose.project.config_files'] == str(ROOT/'docker-compose.yml')
    agent_after = inspect('automedia-drivemby-agent')
    assert (agent_after['Id'], agent_after['Image']) == (agent_before['Id'], agent_before['Image'])
    return {'case':fault or 'success-and-noop','run':final,'facts':len(facts),'agentPreserved':True}


def code_acceptance(step):
    """Run inside the single disposable controller, with the published package as the update target."""
    from tempfile import TemporaryDirectory
    from unittest.mock import patch
    from code_package import extract, pack, sha
    from code_registry import discover
    from code_update import point
    from release_bundle import unpack
    from system_update_controller import Controller, now

    owner = Controller(ROOT, WORK, MEDIA)
    code = owner.code
    base = code.base
    assert code.deployed()
    folder = code.folder
    old_ui, old_backend = (sha(name)[:40] for name in (b'acceptance-ui', b'acceptance-backend'))

    if step == 'prepare':
        assert code.active() == base
        folder.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=owner.private) as tmp:
            source = Path(tmp) / 'source'
            unpack(Path('/opt/automedia/release.tar.gz'), source)
            (source/'deploy/automedia-runtime.compose.yml').rename(source/'compose.yaml')
            dist = source/'WebFrontend/dist'
            for revision in (old_backend, old_ui):
                if revision == old_backend:
                    (source/'app/acceptance_backend.py').write_text('MARKER = 1')
                else:
                    (source/'app/acceptance_backend.py').unlink()
                    (dist/'index.html').write_text('<button>Open details</button><script type="module" src="/assets/fixture-nav.js"></script>')
                    (dist/'assets/fixture-nav.js').write_text(
                        "document.querySelector('button').onclick = async () => "
                        "{ document.body.textContent = (await import('./fixture-details.js')).default }")
                    (dist/'assets/fixture-details.js').write_text("export default 'Previous release details'")
                version = base['version'].split('-')[0]
                if '-beta.' in base['version']:
                    version += '-beta.' + revision[:12]
                package = Path(tmp) / revision
                pack(source, package, revision, version)
                record = json.loads((package/'code-release.json').read_bytes())
                assert record['runtime'] == base['runtime']
                assert (record['backend'] == base['backend']) == (revision == old_ui)
                tree = (owner.private if revision == old_backend else folder) / revision
                tree.mkdir()
                extract(package/'app-code.zip', tree, record)
        point(folder, 'current', old_ui)
        owner.docker.call('restart', '--time', '60', 'automedia')
        assert code.verify(code.active(), restarted=True) == old_ui
        return

    # Freeze the real published candidate before exercising the ordinary cached one-click request.
    target, layer = discover(owner.release_channel)
    assert target == base
    del os.environ['AUTOMEDIA_RELEASE_CATALOG']
    channel = 'beta' if '-beta.' in base['version'] else 'stable'
    owner.state.update(releaseChannel=channel, codeCandidate=[channel, target, layer])
    owner.status.checkedAt = now()

    def update():
        identifier = request('automedia')
        assert owner.consume() and str(owner.status.run.id) == identifier

    if step == 'exercise':
        with patch.object(code, 'complete', side_effect=SystemExit):
            try:
                update()
            except SystemExit:
                pass
        assert owner.state['transaction']['verified']
        point(folder, 'current', old_ui)
        owner = Controller(ROOT, WORK, MEDIA)
        try:
            owner.recover_interrupted()
        except RuntimeError as exc:
            assert str(exc) == 'code_recovery_target_changed'
        else:
            raise AssertionError('wrong release accepted')
        assert owner.state['transaction']['target'] == base['revision']
        point(folder, 'current', base['revision'])
        owner.recover_interrupted()
        assert owner.status.run.phase == 'succeeded' and owner.consume()
        code = owner.code
        assert code.verify(base, restarted=False) == old_ui

        # Install the backend fixture as the starting state for a failed upgrade.
        # Preserve the open page's assets until the browser navigates after rollback.
        (owner.private/old_backend).rename(folder/old_backend)
        point(folder, 'previous', old_ui)
        point(folder, 'current', old_backend)
        owner.docker.call('restart', '--time', '60', 'automedia')
        assert code.verify(code.active(), restarted=True) == old_backend
        verify = code.verify

        def fail_after_switch(record, *, restarted):
            process = verify(record, restarted=restarted)
            if record == base:
                raise RuntimeError('acceptance_fault_after_restart')
            return process

        with patch.object(code, 'verify', side_effect=fail_after_switch):
            update()
        assert owner.status.run.phase == 'failed' and owner.status.available
        assert code.active()['revision'] == old_backend and (folder/'previous').readlink().name == old_ui
    elif step == 'finish':
        update()
        assert owner.status.run.phase == 'succeeded' and code.verify(base, restarted=True) == base['revision']
        point(folder, 'current', None)
        point(folder, 'previous', None)
        owner.docker.call('restart', '--time', '60', 'automedia')
        code.verify(base, restarted=True)


def verify_code_release(browser):
    runner = [*COMPOSE, 'run', '--rm', '-T', '--no-deps', '--entrypoint', 'python', 'update-controller', '-c']
    driver = 'from suite_integration import code_acceptance; code_acceptance'
    # Keep one owner of the request journal while injecting failures.
    before = {name: inspect(name)['Id'] for name in NAMES}
    compose('stop', 'update-controller')
    try:
        subprocess.run([*runner, driver + "('prepare')"], check=True)
        script = """
const { chromium } = require('playwright');
const { execFileSync } = require('node:child_process');
(async () => {
    const [executablePath, command, ...args] = process.argv.slice(1);
    const browser = await chromium.launch({ executablePath });
    try {
        const page = await browser.newPage();
        await page.goto('http://127.0.0.1:11158/');
        const details = page.getByRole('button', {name: 'Open details'});
        await details.waitFor();
        execFileSync(command, args, {stdio: 'inherit'});
        await details.click();
        await page.getByText('Previous release details', {exact: true}).waitFor();
    } finally {
        await browser.close();
    }
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        subprocess.run([browser[0], '-e', script, browser[1], *runner, driver + "('exercise')"],
                       cwd=Path(__file__).resolve().parents[1]/'WebFrontend', check=True)
        subprocess.run([*runner, driver + "('finish')"], check=True)
    finally:
        compose('start', 'update-controller')
    assert before == {name: inspect(name)['Id'] for name in NAMES}
    return {'case': 'code-package-one-click-recovery-and-browser-rollback', 'containersPreserved': True}


def repair_registration():
    # Reproduce the old multi-file label, including a subsequently removed file.
    legacy = WORK/'private/legacy-compose.json'
    legacy.write_text(json.dumps({'services': {'pansou': {'image': inspect('pansou-app')['Image']}}}))
    docker('compose', '--project-name', 'automedia', '--project-directory', ROOT,
        '--env-file', ROOT/'.env', '-f', ROOT/'docker-compose.yml', '-f', legacy,
        'up', '-d', '--no-build', '--no-deps', '--force-recreate', '--pull', 'never', 'pansou')
    legacy.unlink()
    assert ',' in inspect('pansou-app')['Config']['Labels']['com.docker.compose.project.config_files']
    before = {name: inspect(name)['Image'] for name in NAMES}
    facts_before = docker('exec', 'automedia', 'python', '-c',
        "import sqlite3;print(sqlite3.connect('/data/automedia.sqlite').execute('SELECT * FROM suite_test_fact ORDER BY id').fetchall())")
    value = json.loads(docker('exec', 'automedia-update-controller', 'python', '/controller/nas_compose_repair.py', 'launch'))
    plan = WORK/'private'/('compose-repair-'+value['id'])/'repair.json'
    def repaired():
        if plan.exists() and json.loads(plan.read_bytes())['phase']=='verified':
            return True
        failure = plan.parent/'failure.json'
        if failure.exists():
            raise RuntimeError('compose_repair_contract_failure:' + failure.read_text())
        return False
    def repair_progress():
        snapshot = json.loads(plan.read_bytes()) if plan.exists() else {}
        return {'phase': snapshot.get('phase'), 'done': snapshot.get('done'),
                'restarts': inspect(value['helper'])['RestartCount']}
    wait(repaired, seconds=300, progress=repair_progress)
    wait(lambda:not inspect(value['helper'])['State']['Running'], seconds=30)
    helper = inspect(value['helper'])
    assert helper['State']['ExitCode'] == 0 and helper['HostConfig']['RestartPolicy']['Name'] == 'no'
    for name in NAMES:
        current = inspect(name)
        assert current['Image'] == before[name]
        assert current['Config']['Labels']['com.docker.compose.project.config_files'] == str(ROOT/'docker-compose.yml')
    assert (ROOT/'docker-compose.yml').read_text().startswith('# AutoMedia managed runtime Compose\n')
    facts_after = docker('exec', 'automedia', 'python', '-c',
        "import sqlite3;print(sqlite3.connect('/data/automedia.sqlite').execute('SELECT * FROM suite_test_fact ORDER BY id').fetchall())")
    assert facts_before == facts_after
    containers_before = {name: inspect(name)['Id'] for name in NAMES}
    identifier = request()
    wait(lambda: state().get('run', {}).get('id') == identifier and state()['run']['phase'] == 'succeeded')
    assert containers_before == {name: inspect(name)['Id'] for name in NAMES}
    result = {'case':'canonical-compose-repair','phase':'verified','imagesPreserved':True,'factsPreserved':True}
    docker('rm', value['helper'])
    shutil.rmtree(plan.parent)
    return result


def upgrade_after_digest_registration(images):
    """A repaired container has Config.Image=ID and must still upgrade again."""
    seeded = seed(images['normal'], 'normal-after-repair')
    previous = json.loads(docker('image', 'inspect', seeded))[0]['Id']
    override = WORK/'private/after-repair.json'
    override.write_text(json.dumps({'services': {'automedia': {'image': previous, 'pull_policy': 'never'}}}))
    os.chown(override, 1000, 1001)
    override.chmod(0o600)
    code = '''from pathlib import Path
from system_update_controller import Controller
owner=Controller(Path('/vol1/1000/Docker/automedia'),Path('/vol1/1000/Docker/automedia-updates'),Path('/vol1/1000/Media'))
with owner.exclusive():
 owner.docker.call('tag',%r,'automedia:current')
 owner.docker.compose('up','-d','--no-build','--no-deps','--force-recreate','--pull','never','automedia',override=Path(%r))
''' % (previous, str(override))
    docker('exec', 'automedia-update-controller', 'python', '-c', code)
    current = inspect('automedia')
    assert current['Image'] == previous and current['Config']['Image'] == previous
    wait(lambda: inspect('automedia')['State'].get('Health', {}).get('Status') == 'healthy', seconds=90)
    override.unlink()
    result = run_case(images)
    assert inspect('automedia')['Config']['Image'] == 'automedia:current'
    result['case'] = 'upgrade-after-digest-registration'
    return result


def cleanup():
    # Dedicated runner only. Remove just this scenario's named/labelled objects.
    ids=docker('ps','-aq','--filter','label=automedia.update.executor').decode().split()
    ids+=docker('ps','-aq','--filter','label=automedia.suite.probe').decode().split()
    for name in [*ids,*NAMES,'automedia-compose-repair']:subprocess.run(['docker','rm','-f',name],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    shutil.rmtree(ROOT,ignore_errors=True);shutil.rmtree(WORK,ignore_errors=True);shutil.rmtree(MEDIA,ignore_errors=True)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--disposable-ci', action='store_true')
    mode.add_argument('--disposable-beta-vm', action='store_true')
    parser.add_argument('--catalog',type=Path,required=True);parser.add_argument('--registry-config',type=Path,required=True);parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--browser', nargs=2, required=True, metavar=('NODE', 'CHROMIUM'))
    args=parser.parse_args()
    if os.getuid() != 0:
        raise RuntimeError('disposable_runner_root_required')
    if args.disposable_beta_vm:
        if subprocess.run(['systemd-detect-virt', '--container', '--quiet']).returncode == 0:
            raise RuntimeError('disposable_vm_required')
        subprocess.run(['systemd-detect-virt', '--vm', '--quiet'], check=True)
        if os.environ.get('DOCKER_HOST') or os.environ.get('DOCKER_CONTEXT', 'default') != 'default':
            raise RuntimeError('local_docker_daemon_required')
        os.environ['DOCKER_CONTEXT'] = 'default'
        endpoint = docker('context', 'inspect', 'default', '--format', '{{.Endpoints.docker.Host}}').decode().strip()
        if endpoint != 'unix:///var/run/docker.sock' or docker('ps', '-aq').strip():
            raise RuntimeError('empty_local_docker_daemon_required')
    elif os.environ.get('GITHUB_ACTIONS') != 'true':
        raise RuntimeError('disposable_CI_root_required')
    catalog=Catalog.parse(args.catalog.read_bytes())
    if any(path.exists() for path in (ROOT, WORK, MEDIA)):
        raise RuntimeError('integration_refuses_existing_directories')
    try:
        images=setup(catalog,args.registry_config,beta=args.disposable_beta_vm)
        print('synthetic inventory and initial services ready', flush=True)
        results=[run_case(images,'kill',disposable_vm=args.disposable_beta_vm),run_case(images,'daemon',disposable_vm=args.disposable_beta_vm),run_case(images)]
        results.append(verify_code_release(args.browser))
        results.append(repair_registration())
        results.append(upgrade_after_digest_registration(images))
        args.output.write_text(json.dumps({'passed':True,'results':results},indent=2))
        print('real Docker suite handover, process kill, daemon restart and no-op passed')
    except BaseException:
        # Logs contain synthetic test data; registry credential files are never copied.
        args.output.parent.mkdir(exist_ok=True,parents=True)
        log=WORK/'private/controller.log'
        if log.exists():shutil.copy2(log,args.output.with_suffix('.controller.log'))
        for batch in (WORK/'private').glob('*/failure.log'):
            shutil.copy2(batch,args.output.with_name(args.output.stem+'.failure-'+batch.parent.name+'.log'))
        for index,logfile in enumerate((WORK/'private').glob('*/main/backup/release.log')):
            shutil.copy2(logfile,args.output.with_name(args.output.stem+f'.release-{index}.log'))
        if (WORK/'private/state.json').exists():shutil.copy2(WORK/'private/state.json',args.output.with_name(args.output.stem+'.state.json'))
        for name in [*NAMES, 'automedia-compose-repair']:
            try:args.output.with_name(args.output.stem+'.'+name+'.log').write_bytes(docker('logs','--tail','60',name))
            except subprocess.CalledProcessError:pass
        for plan_path in (WORK/'private').glob('*/plan.json'):
            snapshot=json.loads(plan_path.read_bytes())
            name=snapshot['executorName']
            try:
                metadata=inspect(name)
                args.output.with_name(args.output.stem+'.executor-'+plan_path.parent.name+'.json').write_text(json.dumps({
                    'phase':snapshot['phase'],'committed':snapshot['committed'],
                    'State':metadata['State'],'RestartCount':metadata['RestartCount'],
                    'RestartPolicy':metadata['HostConfig']['RestartPolicy']}))
                args.output.with_name(args.output.stem+'.executor-'+plan_path.parent.name+'.log').write_bytes(docker('logs','--tail','100',name))
            except subprocess.CalledProcessError:pass
        raise
    finally:
        for artifact in args.output.parent.glob(args.output.stem+'*'):
            if artifact.is_file():artifact.chmod(0o644)
        cleanup()


if __name__=='__main__':main()
