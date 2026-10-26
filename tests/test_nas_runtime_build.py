"""Offline releases preserve launch behavior while resetting the layer chain."""

import importlib.util
from pathlib import Path

import pytest


SPEC = importlib.util.spec_from_file_location('nas_runtime_build', Path(__file__).parents[1]/'tools/nas_runtime_build.py')
assert SPEC and SPEC.loader
builder = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(builder)


def test_rebased_runtime_preserves_execution_and_health_configuration():
    config = {'Env':['PATH=/opt/venv/bin:/usr/bin','MEDIAAUTO_DATA_DIR=/data'],
        'User':'1000:1001','WorkingDir':'/app','Volumes':{'/data':{}},
        'ExposedPorts':{'1158/tcp':{},'11580/tcp':{}},'Entrypoint':None,
        'Cmd':['python','-m','app.main'],'Labels':{'release':'offline'},'StopSignal':'SIGTERM',
        'Healthcheck':{'Test':['CMD','python','-c','check()'],'Interval':30000000000,
            'Timeout':5000000000,'StartPeriod':20000000000,'Retries':3}}
    result = builder.runtime_dockerfile('mediaauto:fixed',config)
    assert result.startswith('FROM mediaauto:fixed AS runtime_source\nFROM scratch\nCOPY --from=runtime_source / /\n')
    assert 'ENV PATH="/opt/venv/bin:/usr/bin"' in result
    assert 'VOLUME ["/data"]' in result and 'EXPOSE 1158/tcp 11580/tcp' in result
    assert 'WORKDIR "/app"' in result and result.count('USER 1000:1001') == 1
    assert result.index('RUN chown') < result.index('USER 1000:1001')
    assert 'CMD ["python", "-m", "app.main"]' in result
    assert 'HEALTHCHECK --interval=30000000000ns --timeout=5000000000ns --start-period=20000000000ns --retries=3 CMD ["python", "-c", "check()"]' in result
    assert 'STOPSIGNAL SIGTERM' in result


@pytest.mark.parametrize('test,expected', [
    (['NONE'],'HEALTHCHECK NONE'),
    (['CMD-SHELL'],'invalid'),
    (['CMD-SHELL','test -f /ready'],'HEALTHCHECK CMD test -f /ready'),
])
def test_explicit_health_modes_are_preserved_or_rejected(test,expected):
    if expected == 'invalid':
        with pytest.raises(ValueError,match='healthcheck'):
            builder.runtime_dockerfile('base',{'Healthcheck':{'Test':test}})
    else:
        assert expected in builder.runtime_dockerfile('base',{'Healthcheck':{'Test':test}})


@pytest.mark.parametrize('base', ['base\nRUN false','--bad','base image'])
def test_image_reference_cannot_add_build_instructions(base):
    with pytest.raises(ValueError,match='base_image'):
        builder.runtime_dockerfile(base,{})


def test_runtime_onbuild_and_invalid_environment_fail_explicitly():
    with pytest.raises(ValueError,match='onbuild'):
        builder.runtime_dockerfile('base',{'OnBuild':['RUN false']})
    with pytest.raises(ValueError,match='environment'):
        builder.runtime_dockerfile('base',{'Env':['invalid-key=value']})
    result = builder.runtime_dockerfile('base',{'Env':['LITERAL=$HOME'], 'Entrypoint':['/entry']})
    assert r'ENV LITERAL="\$HOME"' in result
    assert 'ENTRYPOINT ["/entry"]' in result


def test_offline_build_has_its_own_ignore_file_for_prebuilt_dist(tmp_path, monkeypatch):
    import json
    import sys
    output = tmp_path / 'Dockerfile.offline'
    (tmp_path / '.dockerignore').write_text('WebFrontend/dist\nWebFrontend/node_modules\n.env\ndata\n')
    monkeypatch.setattr(sys, 'argv', ['builder', '--base-image', 'base:fixed', '--output', str(output)])
    monkeypatch.setattr(builder.subprocess, 'check_output', lambda args: json.dumps([{'Config': {}}]).encode())
    builder.main()
    assert output.exists()
    generated = (tmp_path / 'Dockerfile.offline.dockerignore').read_text()
    assert '\n!WebFrontend/dist\n!WebFrontend/dist/**\n' in generated
    assert generated.endswith('.env\n.env.*\n**/.env\n**/.env.*\ndata\n.git\n.venv\nWebFrontend/node_modules\n')
    assert not (tmp_path / '.dockerignore').read_text().startswith('!')
