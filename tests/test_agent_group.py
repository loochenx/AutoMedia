"""Official binaries and local networking are independent deployment contracts."""
import importlib.util
import json
from pathlib import Path
import subprocess

import pytest

SPEC = importlib.util.spec_from_file_location('agent_group', Path(__file__).parents[1]/'tools/agent_group.py')
module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(module)
IDENTITY = {'agentId':'fixture-agent','driveAccountId':'fixture-drive','token':'fixture-token'}
CAPS = b'CapEff:\t0000000000000002\nCapPrm:\t0000000000000002\nCapBnd:\t0000000000000002\nNoNewPrivs:\t1\n'


class FakeDocker:
    def __init__(self):
        self.calls=[]
        self.containers={
            module.AGENT_NAME:{'Image':'official-old','Config':{'Entrypoint':['/usr/local/bin/drivemby-agent']},'HostConfig':{'CapAdd':['DAC_OVERRIDE'],'NetworkMode':'bridge'}},
            module.RELAY_NAME:{'Image':'relay','Config':{'Entrypoint':[module.RELAY_ENTRYPOINT,'python']}} ,
            'mediaauto':{'Image':'helper'},
        }
        self.identity=IDENTITY.copy()
        self.caps=CAPS
    def inspect(self,name):
        if name not in self.containers:raise subprocess.CalledProcessError(1,['docker','inspect'])
        return self.containers[name]
    def image(self,name):
        return {'Config':{'Entrypoint':['/usr/local/bin/drivemby-agent'],'Volumes':{'/data':{}},'Cmd':None},'Architecture':'amd64','Os':'linux'}
    def call(self,*args,**kwargs):
        self.calls.append(tuple(map(str,args)))
        if args[0]=='run' and '-d' in args:
            label=args[args.index('--label')+1].split('=',1)
            self.containers[args[args.index('--name')+1]]={'Config':{'Labels':dict([label])}}
        if args[0]=='rm':self.containers.pop(args[-1],None)
        if args[0]=='exec' and args[-1]=='/data/agent.json':return json.dumps(self.identity).encode()
        if args[0]=='exec' and args[-1]=='/proc/1/status':return self.caps
        return b''
    def compose(self,*args,override=None):
        self.calls.append(('compose',*args))
        if args[0]=='up':
            config=json.loads(override.read_text())
            assert all(v['pull_policy']=='never' for v in config['services'].values())
    def ready(self,name,**kwargs):self.calls.append(('ready',name))


def test_identity_hash_is_stable_only_for_binding_and_token():
    digest=module.identity_digest(json.dumps(IDENTITY).encode())
    assert module.identity_digest(json.dumps({**IDENTITY,'lastScan':'changed'}).encode())==digest
    for key in IDENTITY:
        assert module.identity_digest(json.dumps({**IDENTITY,key:'different'}).encode())!=digest
    with pytest.raises(ValueError):module.identity_digest(b'{}')
    with pytest.raises(ValueError):module.identity_digest(b'x'*65537)


@pytest.mark.parametrize('field,value', [('Entrypoint',['/custom/wrapper']),('Cmd',['unexpected']),('Volumes',{})])
def test_changed_official_startup_contract_is_rejected(field,value):
    metadata=FakeDocker().image('candidate');metadata['Config'][field]=value
    with pytest.raises(RuntimeError,match='contract'):module.validate_official_image(metadata)


def test_legacy_wrapper_cannot_be_automatically_updated_as_stock_agent():
    docker=FakeDocker();assert module.official_layout(docker)
    docker.containers[module.AGENT_NAME]['HostConfig']['CapAdd'].append('NET_ADMIN')
    assert not module.official_layout(docker)
    docker.containers[module.AGENT_NAME]['HostConfig']['CapAdd']=['DAC_OVERRIDE']
    docker.containers[module.RELAY_NAME]['Config']['Entrypoint']=['python']
    assert not module.official_layout(docker)


def test_candidate_probe_uses_cloned_data_and_no_outbound_network(tmp_path):
    docker=FakeDocker();group=module.AgentGroup(docker,lambda *_:None)
    (tmp_path/'agent-data').mkdir();(tmp_path/'agent-data/agent.json').write_text(json.dumps(IDENTITY))
    group.probe('candidate',tmp_path,group.identity())
    call=next(c for c in docker.calls if c[:2]==('run','-d'))
    assert call[call.index('--network')+1]=='none'
    assert call[call.index('-v')+1]==str(tmp_path/'probe-data')+':/data'
    assert not any('/var/run/docker.sock' in value for value in call)
    assert group.probe_name(tmp_path) not in docker.containers


def test_probe_cleanup_cannot_remove_a_different_owner(tmp_path):
    docker=FakeDocker();group=module.AgentGroup(docker,lambda *_:None)
    name=group.probe_name(tmp_path);docker.containers[name]={'Config':{'Labels':{'mediaauto.agent.batch':'other'}}}
    with pytest.raises(RuntimeError,match='owner'):group.cleanup_probe(tmp_path)
    assert name in docker.containers


def test_pair_restarts_in_namespace_order_and_checks_privileges(tmp_path):
    docker=FakeDocker();group=module.AgentGroup(docker,lambda *_:None)
    group.switch('new-agent','same-relay',group.identity(),tmp_path/'override.json')
    operations=[c for c in docker.calls if c[0]=='compose']
    assert operations[0]==('compose','stop','drivemby-size-relay','drivemby-agent')
    assert [c[-1] for c in operations[1:]]==['drivemby-agent','drivemby-size-relay']
    docker.caps=CAPS.replace(b'0000000000000002',b'0000000000001102')
    with pytest.raises(RuntimeError,match='capabilities'):group.ready(group.identity())


def test_capabilities_are_checked_after_relay_initialization():
    docker=FakeDocker();group=module.AgentGroup(docker,lambda *_:None)
    group.ready(group.identity())
    ready=docker.calls.index(('ready',module.RELAY_NAME))
    capabilities=[i for i,call in enumerate(docker.calls) if call[0]=='exec' and call[-1]=='/proc/1/status']
    assert len(capabilities)==2 and all(i>ready for i in capabilities)
