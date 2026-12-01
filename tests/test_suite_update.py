"""Fencing, crash checkpoints and recovery are real filesystem/lock boundaries."""
from datetime import datetime, timezone
import importlib
import json
from pathlib import Path
import subprocess
import threading
import time
from uuid import uuid4

import pytest

from app.contracts.system_updates import UpdateRun, UpdateStep


def image(number): return 'sha256:' + str(number) * 64


@pytest.fixture
def suite_modules(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / 'tools'))
    return importlib.import_module('suite_update'), importlib.import_module('system_update_controller'), importlib.import_module('release_catalog')


class Docker:
    def __init__(self):
        self.calls = []
        self.containers = {name: {'Id': name+'-instance', 'Image': image(i), 'State': {'Running': True, 'StartedAt': '2026-10-27T00:00:00Z'},
                                'Config': {'Image': 'old', 'Labels': {}}, 'HostConfig': {}}
                           for i, name in enumerate(['automedia', 'automedia-drivemby-size-relay', 'automedia-update-controller', 'automedia-drivemby-agent', 'pansou-app'], 1)}
    def inspect(self, name):
        if name not in self.containers: raise subprocess.CalledProcessError(1,['docker','inspect'])
        return self.containers[name]
    def call(self,*args,**kwargs): self.calls.append(args); return b''
    def image(self,name):
        role = {image(6): 'normal', image(7): 'hold', image(8): 'relay', image(9): 'updater', image(0): 'hold'}.get(name, 'normal')
        env = ['AUTOMEDIA_DISABLE_WORKER=true', 'AUTOMEDIA_ASSET_DELIVERY_HOLD=true', 'AUTOMEDIA_PLAYER_SUBSCRIPTIONS_HOLD=true'] if role == 'hold' else []
        return {'Id':name, 'Os':'linux', 'Architecture':'amd64', 'Config':{'Env':env, 'Labels':{
            'io.automedia.role':role, 'org.opencontainers.image.revision':('b' if name == image(0) else 'a')*40,
        }}}
    def compose(self,*args,**kwargs): self.calls.append(('compose',*args))


@pytest.fixture
def prepared(tmp_path, suite_modules):
    suite, module, catalog_module = suite_modules
    root, work, media = (tmp_path/name for name in ['root','work','media'])
    for p in [root,media,work/'channel/status',work/'channel/requests']:p.mkdir(parents=True)
    (root/'docker-compose.yml').write_text(json.dumps({'services':{'drivemby-size-relay':{'image':'automedia-relay:current'},'update-controller':{'image':'automedia-updater:current'}}}))
    docker = Docker();owner = module.Controller(root,work,media,docker=docker)
    identifier=uuid4(); owner.status.run=UpdateRun(id=identifier,services=list(catalog_module.SUITE),phase='validating',startedAt=datetime.now(timezone.utc),steps=[UpdateStep(service=x) for x in catalog_module.SUITE])
    runner=suite.SuiteUpdate(owner);runner.batch.mkdir()
    catalog=catalog_module.Catalog.parse(json.dumps({'schema':1,'protocol':2,'revision':'a'*40,'images':{role:catalog_module.REPOSITORY+'@'+image(i) for i,role in enumerate(catalog_module.ROLES,6)}}).encode())
    runner.plan={'schema':2,'id':str(identifier),'token':'b'*32,'catalog':catalog.payload(),
                 'images':dict(zip(catalog_module.ROLES,[image(6),image(7),image(8),image(9)],strict=True)),
                 'previous':{'automedia':image(1),'drivemby-size-relay':image(2),'update-controller':image(3)},
                 'executorName':catalog_module.catalog_name(runner.batch),'executorImage':image(3),
                 'selected':list(catalog_module.SUITE),'official':{},'phase':'prepared','committed':False,'restored':False}
    owner.state['transaction']={'kind':'suite','id':str(identifier),'component':None,'deferred':[]}
    runner.save()
    return runner,owner,docker


@pytest.mark.parametrize('fault',['token','image','path','selection','previous_image','previous_catalog'])
def test_malformed_private_plan_cannot_select_arbitrary_resources(prepared,suite_modules,fault):
    runner,_,_=prepared;suite,_,_=suite_modules
    if fault=='token':runner.plan['token']='bad'
    elif fault=='image':runner.plan['images']['updater']='docker.io/arbitrary:latest'
    elif fault=='path':runner.plan['id']='../other'
    elif fault=='selection':runner.plan['selected']=['unrelated-container']
    elif fault=='previous_image':runner.plan['previousRecovery']={'image':None,'catalog':runner.plan['catalog']}
    else:runner.plan['previousRecovery']={'image':image(0),'catalog':{}}
    with pytest.raises(ValueError):suite.validate_plan(runner.plan,runner.batch)


def test_nested_component_journal_does_not_erase_suite_owner(prepared):
    runner,owner,_=prepared;owner.suite_mode=True
    owner.save_transaction({'kind':'agent','switched':True})
    assert owner.current_transaction()['kind']=='agent'
    assert owner.state['transaction']['id']==runner.batch.name
    owner.save_transaction(None)
    assert owner.state['transaction']['kind']=='suite' and owner.current_transaction() is None


def test_new_suite_plan_cannot_select_agent(prepared):
    runner, _, docker = prepared
    with pytest.raises(ValueError, match='unavailable_update_target'):
        runner.prepare(['automedia', 'drivemby-agent'])
    assert not docker.calls


@pytest.mark.parametrize('phase', ['pending', 'running'])
def test_legacy_suite_plan_never_starts_agent_updates(prepared, suite_modules, monkeypatch, phase):
    runner, owner, docker = prepared
    _, _, catalog_module = suite_modules
    runner.plan['selected'].append('drivemby-agent')
    runner.plan['official']['drivemby-agent'] = image(4)
    runner.plan['previousRecovery'] = None
    runner.plan['committed'] = True
    owner.status.run.services.append('drivemby-agent')
    for step in owner.status.run.steps:
        step.state = 'succeeded'
    owner.status.run.steps.append(UpdateStep(service='drivemby-agent', state=phase))
    for role, service in catalog_module.ROLE_SERVICE.items():
        docker.containers[{'automedia':'automedia','drivemby-size-relay':'automedia-drivemby-size-relay',
                           'update-controller':'automedia-update-controller'}[service]]['Image'] = runner.plan['images'][role]
    material = runner.batch / 'recovery'; material.write_text('retain')
    runner.save()
    monkeypatch.setattr(runner, 'remove_executor', lambda: None)
    monkeypatch.setattr(runner, 'clean_deferred', lambda: None)
    monkeypatch.setattr(owner, 'refresh', lambda **_: None)
    owner.suite_mode = True
    runner.finish_remaining()
    agent_step = next(step for step in owner.status.run.steps if step.service == 'drivemby-agent')
    assert agent_step.state == ('skipped' if phase == 'pending' else 'failed')
    assert owner.status.run.phase == ('succeeded' if phase == 'pending' else 'failed')
    assert material.exists() == (phase == 'running')
    assert not docker.calls


def test_component_cleanup_is_deferred_until_suite_commit(prepared):
    runner,owner,docker=prepared;owner.suite_mode=True
    child=runner.batch/'main';child.mkdir();(child/'recovery').write_text('required')
    owner.cleanup(child,[image(1)])
    assert (child/'recovery').exists()
    assert owner.state['transaction']['deferred']==[{'batch':str(child),'images':[image(1)]}]
    assert not docker.calls


def test_successful_cleanup_keeps_frozen_hold_even_when_old_executor_deferred_it(prepared):
    runner, owner, docker = prepared
    child = runner.batch/'main'; child.mkdir(); (child/'backup').write_text('temporary')
    owner.state['transaction']['deferred'] = [{'batch': str(child), 'images': [image(7), image(0)]}]
    runner.clean_deferred()
    assert not child.exists()
    assert ('image', 'rm', image(7)) not in docker.calls
    assert ('image', 'rm', image(0)) in docker.calls
    assert not any('prune' in call or 'down' in call for call in docker.calls)


def test_cleanup_restores_missing_current_hold_from_frozen_digest(prepared, monkeypatch):
    runner, _, docker = prepared
    original = docker.image
    reference = runner.plan['catalog']['images']['hold']
    def metadata(value):
        if value == image(7):
            raise subprocess.CalledProcessError(1, ['docker', 'image', 'inspect'])
        return original(image(7) if value == reference else value)
    monkeypatch.setattr(docker, 'image', metadata)
    runner.clean_deferred()
    assert ('pull', reference) in docker.calls
    assert ('image', 'rm', image(7)) not in docker.calls
    assert not any('latest' in str(call) for call in docker.calls)


def test_invalid_hold_stops_cleanup_before_deleting_backups(prepared, monkeypatch):
    runner, owner, docker = prepared
    child = runner.batch/'main'; child.mkdir()
    owner.state['transaction']['deferred'] = [{'batch':str(child), 'images':[image(0)]}]
    original = docker.image
    def metadata(value):
        result = original(value)
        result['Config']['Env'] = []
        return result
    monkeypatch.setattr(docker, 'image', metadata)
    with pytest.raises(RuntimeError, match='兼容暂停镜像'):
        runner.clean_deferred()
    assert child.exists()
    assert not any(call[:2] == ('image','rm') for call in docker.calls)


def test_only_matching_installed_release_can_supply_previous_recovery(prepared):
    runner, owner, _ = prepared
    record = {'catalog':{**runner.plan['catalog'], 'revision':'b'*40},
              'images':{**runner.plan['images'], 'normal':image(1), 'hold':image(0)}}
    (owner.private/'installed-release.json').write_text(json.dumps(record))
    previous = runner.previous_recovery(image(1))
    assert previous['image'] == image(0)
    assert runner.previous_recovery(image(6)) is None
    runner.plan['previousRecovery'] = previous
    runner.clean_deferred()
    assert ('image','rm',image(0)) in owner.docker.calls
    assert ('image','rm',image(7)) not in owner.docker.calls


@pytest.mark.parametrize('phase',['main_started','relay_started','recovering'])
def test_interrupted_mutation_restores_instead_of_replaying(prepared,monkeypatch,phase):
    runner,owner,_=prepared;runner.plan['phase']=phase
    calls=[];monkeypatch.setattr(runner,'recover_bundle',lambda:calls.append('restore'))
    monkeypatch.setattr(owner,'update_automedia',lambda *a,**k:pytest.fail('must not migrate twice'))
    runner.run_stages();assert calls==['restore']


def test_stale_or_wrong_instance_ack_is_not_health(prepared,monkeypatch):
    runner,_,docker=prepared
    current=docker.inspect('automedia-update-controller')
    runner.plan.update(nextImage=current['Image'],expectedContainer=current['Id'])
    (runner.batch/'owner-ack.json').write_text(json.dumps({'id':current['Id'],'image':current['Image'],'token':runner.plan['token'],'started':'old-process'}))
    clock=iter([0,0,121]);monkeypatch.setattr('suite_update.time.monotonic',lambda:next(clock))
    monkeypatch.setattr('suite_update.time.sleep',lambda _:None)
    with pytest.raises(RuntimeError,match='ack_timeout'):runner.wait_ack('owner-ack.json')
    assert not runner.plan['committed']


def test_candidate_cannot_write_until_both_owner_and_release_fences_transfer(prepared,suite_modules):
    import fcntl
    runner,owner,docker=prepared;suite,_,_=suite_modules
    current=docker.inspect('automedia-update-controller')
    runner.plan.update(phase='awaiting_owner',nextImage=current['Image'],expectedContainer=current['Id'])
    runner.save()
    controller_lock=(owner.private/'.controller.lock').open('a');fcntl.flock(controller_lock,fcntl.LOCK_EX)
    release_lock=(owner.root/'.release.lock').open('a');fcntl.flock(release_lock,fcntl.LOCK_EX)
    writes=[]
    def heartbeat():
        if not owner.passive.is_set():writes.append('public')
    owner.heartbeat=heartbeat
    result=[];errors=[]
    def candidate():
        try:result.append(suite.SuiteUpdate(owner).candidate_gate(runner.batch.name,runner.plan['token']))
        except BaseException as error:errors.append(error)
    thread=threading.Thread(target=candidate,daemon=True);thread.start()
    try:
        deadline=time.monotonic()+5
        while not (runner.batch/'candidate-ready.json').exists() and time.monotonic()<deadline:time.sleep(.01)
        assert (runner.batch/'candidate-ready.json').exists() and not (runner.batch/'owner-ack.json').exists()
        assert not writes
        controller_lock.close()
        while not (runner.batch/'owner-ack.json').exists() and time.monotonic()<deadline:time.sleep(.01)
        assert (runner.batch/'owner-ack.json').exists() and not result
        runner.plan['committed']=True
        (runner.batch/'plan.json').write_text(json.dumps(runner.plan))
        time.sleep(.6);assert not result and not writes
        release_lock.close();thread.join(3)
        assert not thread.is_alive() and not errors and result
        assert not owner.passive.is_set()
    finally:
        controller_lock.close();release_lock.close()
        for lock in result:lock.close()


def test_committed_restart_only_finishes_remaining_steps(prepared,monkeypatch):
    runner,owner,_=prepared;runner.plan['committed']=True;runner.plan['phase']='committed';runner.save()
    owner.catalog_error='previous network failure'
    owner.state['catalogSnapshot']={'catalog':None,'error':owner.catalog_error}
    calls=[];monkeypatch.setattr(runner,'finish_remaining',lambda:calls.append('continue'))
    monkeypatch.setattr(runner,'recover_bundle',lambda:pytest.fail('committed suite cannot roll back'))
    runner.resume_committed();assert calls==['continue'] and owner.suite_mode
    assert owner.catalog_error is None and owner.state['catalogSnapshot']=={'catalog':runner.plan['catalog'],'error':None}


def test_handover_version_uses_frozen_batch_not_newer_pointer(prepared,monkeypatch):
    runner,owner,docker=prepared
    runner.plan.update(committed=True,phase='committed');runner.save()
    owner.status.run.targetVersion='a'*40
    owner.status.targetVersion='v4.0.2'
    original=docker.image
    def metadata(reference):
        item=original(reference)
        item['Config']['Labels']['org.opencontainers.image.version']='v4.0.1'
        return item
    monkeypatch.setattr(docker,'image',metadata)
    monkeypatch.setattr(runner,'finish_remaining',lambda:None)
    runner.resume_committed()
    assert owner.status.run.targetVersion=='v4.0.1'
    assert owner.status.targetVersion=='v4.0.2'


def test_cleanup_refuses_an_executor_owned_by_another_batch(prepared):
    runner,_,docker=prepared
    docker.containers[runner.plan['executorName']]={'Config':{'Labels':{'automedia.update.executor':'other'}}}
    with pytest.raises(RuntimeError,match='owner_mismatch'):runner.remove_executor()
    assert not docker.calls


def test_docker_capture_is_bounded_and_reaps_oversize_producer(tmp_path,suite_modules,monkeypatch):
    import os
    import sys
    _,module,_=suite_modules
    executable=tmp_path/'docker';executable.write_text('#!'+sys.executable+'\nimport sys\nsys.stdout.buffer.write(b"x"*200000)\n');executable.chmod(0o755)
    monkeypatch.setenv('PATH',str(tmp_path)+os.pathsep+os.environ['PATH'])
    docker=module.Docker(tmp_path,tmp_path/'log')
    with pytest.raises(ValueError,match='oversize'):docker.call('inspect','unused',capture=True,max_bytes=1024,timeout=10)


@pytest.mark.parametrize('same_version', [False, True])
def test_current_suite_version_comes_from_installed_set_not_latest(prepared,suite_modules,monkeypatch,same_version):
    runner,owner,docker=prepared;_,module,catalog_module=suite_modules
    catalog=catalog_module.Catalog.parse(json.dumps(runner.plan['catalog']).encode())
    previous={**runner.plan['catalog'],'revision':'c'*40}
    (owner.private/'installed-release.json').write_text(json.dumps({'catalog':previous,'images':{'normal':image(1),'relay':image(2),'updater':image(3)}}))
    monkeypatch.setattr(module,'load_catalog',lambda *a,**k:catalog)
    monkeypatch.setattr(module,'freeze_images',lambda *a,**k:runner.plan['images'])
    original=docker.image
    def metadata(reference):
        item=original(reference)
        item['Config']['Labels']['org.opencontainers.image.version']='4.0.0' if not same_version and reference in [image(1),image(2),image(3)] else '4.0.1'
        return item
    monkeypatch.setattr(docker,'image',metadata)
    owner.refresh(pull=True)
    assert owner.status.targetVersion=='v4.0.1' and owner.status.suiteVersion==('v4.0.1' if same_version else 'v4.0.0')
    assert all(c.canUpdate and c.updateAvailable for c in owner.status.components if c.id in catalog_module.SUITE)


def test_missing_member_stays_disabled_after_refresh_and_owner_restart(prepared,suite_modules,monkeypatch):
    runner,owner,docker=prepared;_,module,catalog_module=suite_modules
    catalog=catalog_module.Catalog.parse(json.dumps(runner.plan['catalog']).encode())
    monkeypatch.setattr(module,'load_catalog',lambda *a,**k:catalog)
    def unavailable(*args,**kwargs):raise subprocess.CalledProcessError(1,['docker','pull'])
    monkeypatch.setattr(module,'freeze_images',unavailable)
    owner.refresh(pull=True);owner.refresh(pull=False)
    assert all(not c.canUpdate and c.reason for c in owner.status.components if c.id in catalog_module.SUITE)
    restarted=module.Controller(owner.root,owner.work,owner.media,docker=docker)
    restarted.refresh(pull=False)
    assert all(not c.canUpdate for c in restarted.status.components if c.id in catalog_module.SUITE)


@pytest.mark.parametrize('version_fault', [None, 'missing', 'mismatch', 'malformed'])
@pytest.mark.parametrize('missing_roles', [(), ('hold',), ('normal', 'hold', 'relay', 'updater')])
def test_catalog_check_verifies_cached_roles_and_pulls_missing(prepared,suite_modules,monkeypatch,version_fault,missing_roles):
    runner,owner,docker=prepared;_,module,catalog_module=suite_modules
    catalog=catalog_module.Catalog.parse(json.dumps(runner.plan['catalog']).encode())
    monkeypatch.setattr(module,'load_catalog',lambda *a,**k:catalog)
    metadata={}
    for role,reference in catalog.images.items():
        item={'Id':runner.plan['images'][role],'Os':'linux','Architecture':'amd64',
              'Config':{'Labels':{'org.opencontainers.image.revision':catalog.revision,'io.automedia.role':role,'org.opencontainers.image.version':'v4.0.1'},'Env':[]}}
        if role=='hold':
            if version_fault=='missing':del item['Config']['Labels']['org.opencontainers.image.version']
            elif version_fault=='mismatch':item['Config']['Labels']['org.opencontainers.image.version']='v4.0.2'
            elif version_fault=='malformed':item['Config']['Labels']['org.opencontainers.image.version']='latest'
        if role=='hold':item['Config']['Env']=['AUTOMEDIA_DISABLE_WORKER=true','AUTOMEDIA_ASSET_DELIVERY_HOLD=true','AUTOMEDIA_PLAYER_SUBSCRIPTIONS_HOLD=true']
        if role=='relay':item['Config']['Entrypoint']=['/usr/local/sbin/automedia-relay-init.sh','python','-m','app.services.drivemby_size_relay']
        if role=='updater':item['Config']['Entrypoint']=['python','/controller/system_update_controller.py']
        metadata[reference]=metadata[item['Id']]=item
    original=docker.image
    def inspect_image(reference):
        if any(reference == catalog.images[role] and ('pull', reference) not in docker.calls for role in missing_roles):
            raise subprocess.CalledProcessError(1, ['docker', 'image', 'inspect'])
        return metadata.get(reference) or original(reference)
    monkeypatch.setattr(docker,'image',inspect_image)
    owner.refresh(pull=True)
    if version_fault:
        assert owner.catalog_error and all(not c.canUpdate for c in owner.status.components if c.id in catalog_module.SUITE)
        return
    assert owner.status.targetVersion=='v4.0.1'
    assert {reference for reference in catalog.images.values() if ('pull', reference) in docker.calls} == {catalog.images[role] for role in missing_roles}
    assert not any(call[:2]==('manifest','inspect') for call in docker.calls)
    assert all(c.canUpdate for c in owner.status.components if c.id in catalog_module.SUITE)
    checked = owner.status.checkedAt
    monkeypatch.setattr(docker,'image',lambda reference:metadata.get(reference) or original(reference))
    docker.calls.clear()
    owner.refresh(pull=False)
    assert owner.status.checkedAt == checked
    assert not any(call[0] == 'pull' for call in docker.calls)
    del metadata[catalog.images['hold']]
    del metadata[runner.plan['images']['hold']]
    owner.refresh(pull=False)
    assert all(not c.canUpdate for c in owner.status.components if c.id in catalog_module.SUITE)
    assert not any(call[0] == 'pull' for call in docker.calls)


def test_ci_crash_uses_checked_host_process_without_marking_manual_stop(suite_modules,monkeypatch):
    integration=importlib.import_module('suite_integration')
    import signal
    monkeypatch.setenv('GITHUB_ACTIONS','true')
    monkeypatch.setattr(integration.os,'getuid',lambda:0)
    current={'Image':image(3),'Config':{'Labels':{'automedia.update.executor':'batch'}},
             'State':{'Running':True,'Pid':4321},'HostConfig':{'RestartPolicy':{'Name':'unless-stopped'}}}
    monkeypatch.setattr(integration,'inspect',lambda _:current)
    monkeypatch.setattr(integration,'docker',lambda *a,**k:pytest.fail('Docker kill suppresses automatic restart'))
    killed=[];monkeypatch.setattr(integration.os,'kill',lambda *a:killed.append(a))
    snapshot={'executorName':'checked','executorImage':image(3),'id':'batch'}
    integration.crash_executor(snapshot)
    assert killed==[(4321,signal.SIGKILL)]
    current['Config']['Labels']['automedia.update.executor']='unrelated'
    with pytest.raises(RuntimeError,match='identity_invalid'):integration.crash_executor(snapshot)
    assert len(killed)==1


@pytest.mark.parametrize('matching',[False,True])
def test_handover_checkpoint_does_not_confuse_same_image_with_same_batch(prepared,monkeypatch,matching):
    runner,owner,docker=prepared
    current=docker.inspect('automedia-update-controller')
    image_id=current['Image']
    command=['--root',str(owner.root),'--work',str(owner.work),'--media',str(owner.media),
             '--candidate',runner.batch.name,'--token',runner.plan['token']]
    current['Config']['Cmd']=command if matching else ['--candidate',str(uuid4()),'--token','old']
    runner.plan.update(phase='controller_started',nextImage=image_id)
    monkeypatch.setattr(runner,'wait_ack',lambda _:None)
    runner.handover(image_id)
    calls=[call for call in docker.calls if call[0]=='compose']
    assert bool(calls) is not matching
    if not matching:
        override=json.loads((runner.batch/'controller.json').read_bytes())
        assert override['services']['update-controller']['command']==command
    assert runner.plan['committed']


@pytest.mark.parametrize('changed',['identity','container'])
def test_suite_relay_does_not_adopt_agent_changes_during_main_upgrade(prepared,monkeypatch,changed):
    runner,owner,docker=prepared
    runner.plan.update(agentIdentity='c'*64,agentContainer='d'*64)
    agent=docker.inspect('automedia-drivemby-agent')
    agent['Id']='e'*64 if changed=='container' else 'd'*64
    monkeypatch.setattr('suite_update.AgentGroup.identity',lambda _:('e'*64 if changed=='identity' else 'c'*64))
    with pytest.raises(RuntimeError,match='changed_since_preparation'):
        runner.switch_relay(image(8))
    assert not docker.calls


@pytest.mark.parametrize('running', [False, True])
def test_recovery_recreates_stopped_relay_even_when_image_is_unchanged(prepared,monkeypatch,running):
    runner,owner,docker=prepared
    relay=docker.inspect('automedia-drivemby-size-relay');relay['State']['Running']=running
    monkeypatch.setattr('suite_update.AgentGroup.identity',lambda _:'f'*64)
    original=docker.compose
    def compose(*args,**kwargs):
        original(*args,**kwargs)
        relay['State']['Running']=True
    monkeypatch.setattr(docker,'compose',compose)
    checked=[]
    def ready(_,expected):
        assert relay['State']['Running'] and expected=='f'*64
        checked.append(True)
    monkeypatch.setattr('suite_update.AgentGroup.ready',ready)
    runner.switch_relay(relay['Image'])
    calls=[call for call in docker.calls if call[0]=='compose']
    assert bool(calls) is not running
    if not running:assert '--force-recreate' in calls[0]
    assert checked==[True]


def test_isolated_release_unpack_has_exact_tool_paths_and_preserves_data(tmp_path,suite_modules):
    integration=importlib.import_module('suite_integration')
    bundle=importlib.import_module('release_bundle')
    source=tmp_path/'payload';source.mkdir()
    for name in ['app/main.py','WebFrontend/dist/index.html','tools/nas_release.py','tools/drivemby_size_relay_fixture.py','deploy/automedia-runtime.compose.yml']:
        path=source/name;path.parent.mkdir(parents=True,exist_ok=True);path.write_text('fixture')
    archive=tmp_path/'release.tar.gz';bundle.pack(source,archive)
    root=tmp_path/'root';(root/'data').mkdir(parents=True);(root/'data/identity').write_text('preserved')
    integration.install_source_payload(root,archive)
    assert (root/'tools/drivemby_size_relay_fixture.py').read_text()=='fixture'
    assert (root/'deploy/automedia-runtime.compose.yml').is_file()
    assert not (root/'tools/tools').exists() and not (root/'source').exists()
    assert (root/'data/identity').read_text()=='preserved'


def test_executor_error_after_commit_never_rolls_back_accepted_suite(prepared, monkeypatch):
    runner, owner, docker = prepared
    docker.containers[runner.plan['executorName']] = {
        'Id': 'executor-instance', 'Image': runner.plan['executorImage'],
        'Config': {'Labels': {'automedia.update.executor': runner.batch.name}},
        'State': {'StartedAt': '2026-10-27T00:00:00Z'},
    }
    def late_failure():
        runner.plan.update(committed=True, phase='committed')
        runner.save()
        raise RuntimeError('restart-policy acknowledgement interrupted')
    monkeypatch.setattr(runner, 'start_beat', lambda: None)
    monkeypatch.setattr(runner, 'run_stages', late_failure)
    monkeypatch.setattr(runner, 'recover_bundle', lambda: pytest.fail('committed suite cannot be downgraded'))
    runner.execute(runner.plan['token'])
    assert runner.load()['committed']
    assert owner.passive.is_set()
    assert not any(call[0] == 'compose' for call in docker.calls)


def test_source_cleanup_checkpoint_precedes_old_image_removal_and_survives_resume(prepared, monkeypatch):
    runner, owner, docker = prepared
    import image_deployment
    for role, name in [('normal', 'automedia'), ('relay', 'automedia-drivemby-size-relay'), ('updater', 'automedia-update-controller')]:
        docker.containers[name]['Image'] = runner.plan['images'][role]
    calls = []
    monkeypatch.setattr(image_deployment, 'clean_deployment', lambda *args, **kwargs: calls.append('sources') or {'removed': [], 'retained': ['docs/local.txt']})
    runner.clean_deferred()
    assert calls == ['sources']
    assert json.loads((runner.batch / 'plan.json').read_bytes())['sourceCleaned'] is True
    assert owner.state['sourceCleanup']['retained'] == ['docs/local.txt']
    # After old-image cleanup a restart cannot require those images again just
    # because a local edit remains in the deployment directory.
    monkeypatch.setattr(image_deployment, 'clean_deployment', lambda *args, **kwargs: pytest.fail('already committed cleanup'))
    runner.clean_deferred()
    assert ('image', 'rm', image(1)) in docker.calls


def test_prepare_rejects_invalid_relay_alias_before_creating_batch(prepared, suite_modules, monkeypatch):
    runner, owner, _ = prepared
    _, _, catalog_module = suite_modules
    owner.catalog = catalog_module.Catalog.parse(json.dumps(runner.plan['catalog']).encode())
    monkeypatch.setattr('suite_update.freeze_images', lambda *a, **k: runner.plan['images'])
    (owner.root / 'docker-compose.yml').write_text(json.dumps({
        'services': {
            'drivemby-size-relay': {'image': 'automedia:relay-verified'},
            'update-controller': {'image': 'automedia-updater:current'},
        }
    }))
    fresh = suite_modules[0].SuiteUpdate(owner, str(uuid4()))
    with pytest.raises(ValueError, match='suite_local_alias_invalid'):
        fresh.prepare(list(catalog_module.SUITE))
    assert not fresh.batch.exists()


def test_service_alias_renders_parameterized_compose_template(prepared, monkeypatch):
    runner, owner, docker = prepared
    (owner.root / 'docker-compose.yml').write_text(
        'services:\n'
        '  drivemby-size-relay:\n'
        '    image: "${DRIVEMBY_SIZE_RELAY_IMAGE:?Set relay}"\n'
        '  update-controller:\n'
        '    image: "${AUTOMEDIA_UPDATER_IMAGE:-automedia-updater:current}"\n'
    )
    rendered = json.dumps({
        'services': {
            'drivemby-size-relay': {'image': 'automedia-relay:current'},
            'update-controller': {'image': 'automedia-updater:current'},
        }
    }).encode()
    monkeypatch.setattr(docker, 'call', lambda *args, **kwargs: rendered if args[:1] == ('compose',) else b'')
    assert runner.service_alias('drivemby-size-relay') == 'automedia-relay:current'
    assert runner.service_alias('update-controller') == 'automedia-updater:current'
