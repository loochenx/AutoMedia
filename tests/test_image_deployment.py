"""Image-only cleanup proves file ownership and keeps deployment inputs intact."""
import importlib
import json
from pathlib import Path
import shutil
from types import SimpleNamespace

import pytest


@pytest.fixture
def deployment(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / 'tools'))
    return importlib.import_module('image_deployment')


def put(root, name, content='release'):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    return path


def test_cleanup_preserves_edits_unknown_files_mounts_and_private_inputs(tmp_path, deployment):
    root = tmp_path / 'live'
    known = ['app/main.py', 'tools/nas_release.py', 'docs/guide.md', 'deploy/runtime.env.example',
             'WebFrontend/dist/index.html', 'requirements.txt']
    manifest = {name: deployment.digest_file(put(root, name)) for name in known}
    put(root, 'app/main.py', 'local edit')
    protected = put(root, 'deploy/runtime.env.example')
    private = ['.env', 'docker-compose.yml', 'data/automedia.sqlite', 'data/strm-sign.key', 'docs/personal.txt']
    for name in private:
        put(root, name, 'private')
    external = put(tmp_path, 'external/key', 'secret')
    (root / 'tools/key').symlink_to(external)
    (root / 'contracts').symlink_to(external.parent, target_is_directory=True)
    preview = deployment.clean_files(root, [manifest], [protected], apply=False)
    assert (root / 'tools/nas_release.py').exists()
    result = deployment.clean_files(root, [manifest], [protected], apply=True)
    assert result['removed'] == preview['removable']
    assert set(result['retained']) == {'app/main.py', 'deploy/runtime.env.example', 'docs/personal.txt', 'tools/key', 'contracts'}
    for name in private:
        assert (root / name).read_text() == 'private'
    assert (root / 'app/main.py').read_text() == 'local edit'
    assert external.read_text() == 'secret'
    assert not (root / 'WebFrontend').exists()
    assert deployment.clean_files(root, [manifest], [protected], apply=True)['removed'] == []


@pytest.mark.parametrize('name', ['../data/key', '/data/key', 'data/key', '.env', 'docker-compose.yml'])
def test_cleanup_rejects_manifest_paths_outside_release(tmp_path, deployment, name):
    with pytest.raises(ValueError, match='manifest_invalid'):
        deployment.clean_files(tmp_path, [{name: 'a' * 64}], [], apply=True)


def test_cleanup_retains_parent_symlinks_and_unknown_cache(tmp_path, deployment):
    external = put(tmp_path, 'external/main.py')
    root = tmp_path / 'live'
    root.mkdir()
    (root / 'app').symlink_to(external.parent, target_is_directory=True)
    put(root, 'WebFrontend/node_modules/private', 'unknown')
    result = deployment.clean_files(root, [{'app/main.py': deployment.digest_file(external)}], [], apply=True)
    assert set(result['retained']) == {'app', 'WebFrontend/node_modules'}
    assert external.exists()


def test_render_protects_referenced_env_files_and_bind_mounts(tmp_path, deployment):
    config = {'services': {
        'update-controller': {'volumes': [{'type': 'bind', 'source': str(tmp_path)}]},
        'automedia': {'volumes': [{'type': 'bind', 'source': str(tmp_path / 'app/config')}],
                      'env_file': [{'path': str(tmp_path / 'deploy/runtime.env.example')}, 'private.env']},
    }}
    owner = SimpleNamespace(root=tmp_path, docker=SimpleNamespace(call=lambda *args, **kwargs: json.dumps(config)))
    protected = deployment.deployment_inputs(owner)
    assert tmp_path not in protected
    assert tmp_path / 'app/config' in protected
    assert tmp_path / 'deploy/runtime.env.example' in protected
    assert tmp_path / 'private.env' in protected


def test_upgrade_cleans_previous_and_target_release_and_retries_idempotently(tmp_path, deployment):
    from release_bundle import pack
    root = tmp_path / 'live'
    private = tmp_path / 'private'
    private.mkdir()
    images = ['sha256:' + number * 64 for number in ('1', '2')]
    archives = {}
    for index, image in enumerate(images):
        source = tmp_path / ('source' + str(index))
        for name in ('app/main.py', 'tools/nas_release.py', 'WebFrontend/dist/index.html'):
            put(source, name, str(index))
        archive = tmp_path / (str(index) + '.tar.gz')
        pack(source, archive)
        archives[image] = archive
    put(root, 'app/main.py', '0')
    put(root, 'tools/nas_release.py', '1')
    put(root, '.env', 'private')
    calls = []
    containers = {}

    def call(*args, **kwargs):
        calls.append(args)
        if args[0] == 'compose':
            return json.dumps({'services': {}})
        if args[0] == 'create':
            containers[args[2]] = args[-1]
        elif args[0] == 'cp':
            shutil.copyfile(archives[containers[args[1].split(':')[0]]], args[2])

    owner = SimpleNamespace(root=root, private=private, docker=SimpleNamespace(call=call))
    result = deployment.clean_deployment(owner, images, apply=True)
    assert set(result['removed']) == {'app/main.py', 'tools/nas_release.py'}
    assert (root / '.env').read_text() == 'private'
    assert not list(private.iterdir())
    assert len([c for c in calls if c[0] == 'rm']) == 2
    calls.clear()
    assert deployment.clean_deployment(owner, images, apply=True)['removed'] == []
    assert calls == []


def test_bad_image_payload_preserves_deployment_and_removes_extraction_container(tmp_path, deployment):
    root = tmp_path / 'live'
    private = tmp_path / 'private'
    private.mkdir()
    put(root, 'app/main.py')
    calls = []

    def call(*args, **kwargs):
        calls.append(args)
        if args[0] == 'compose':
            return json.dumps({'services': {}})
        if args[0] == 'cp':
            Path(args[2]).write_bytes(b'corrupt archive')

    owner = SimpleNamespace(root=root, private=private, docker=SimpleNamespace(call=call))
    import tarfile
    with pytest.raises(tarfile.ReadError):
        deployment.clean_deployment(owner, ['sha256:' + '1' * 64], apply=True)
    assert (root / 'app/main.py').read_text() == 'release'
    assert len([call for call in calls if call[0] == 'rm']) == 1
    assert not list(private.iterdir())


def test_cleanup_resumes_after_partial_file_removal(tmp_path, deployment, monkeypatch):
    manifest = {name: deployment.digest_file(put(tmp_path, name)) for name in ('app/one.py', 'app/two.py')}
    unlink = Path.unlink

    def interrupt(path, *args, **kwargs):
        if path.name == 'two.py':
            raise OSError('interrupted')
        return unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, 'unlink', interrupt)
        with pytest.raises(OSError, match='interrupted'):
            deployment.clean_files(tmp_path, [manifest], [], apply=True)
    assert not (tmp_path / 'app/one.py').exists()
    assert deployment.clean_files(tmp_path, [manifest], [], apply=True)['removed'] == ['app/two.py']
    assert not (tmp_path / 'app').exists()


@pytest.mark.parametrize('active,mismatch', [(True, False), (False, True), (False, False)])
def test_manual_cleanup_checks_transaction_and_installed_container_identities(tmp_path, deployment, monkeypatch, capsys, active, mismatch):
    import release_catalog
    import system_update_controller
    root, work = tmp_path / 'live', tmp_path / 'updates'
    root.mkdir()
    private = work / 'private'
    private.mkdir(parents=True)
    (private / 'state.json').write_text(json.dumps({'transaction': {'kind': 'suite'} if active else None}))
    images = {role: 'sha256:' + str(index) * 64 for index, role in enumerate(('normal', 'hold', 'relay', 'updater'), 1)}
    (private / 'installed-release.json').write_text(json.dumps({'catalog': {}, 'images': images}))
    inspected = []

    def inspect(name):
        inspected.append(name)
        image = {'automedia': images['normal'], 'automedia-drivemby-size-relay': images['relay'],
                 'automedia-update-controller': images['updater']}[name]
        return {'Image': 'unexpected' if mismatch else image}

    monkeypatch.setattr(system_update_controller, 'Docker', lambda *args: SimpleNamespace(
        image=lambda value: {'Id': value}, inspect=inspect))
    monkeypatch.setattr(release_catalog.Catalog, 'parse', lambda *args: SimpleNamespace(validate_image=lambda *args: None))
    cleaned = []
    monkeypatch.setattr(deployment, 'clean_deployment', lambda *args, **kwargs: cleaned.append(kwargs) or {'applied': kwargs['apply']})
    monkeypatch.setattr('sys.argv', ['image_deployment', '--root', str(root), '--work', str(work)])
    if active or mismatch:
        with pytest.raises(RuntimeError, match='transaction_active' if active else 'suite_changed'):
            deployment.main()
        assert not cleaned
    else:
        deployment.main()
        assert cleaned == [{'apply': False}]
        assert set(inspected) == {'automedia', 'automedia-drivemby-size-relay', 'automedia-update-controller'}
        assert json.loads(capsys.readouterr().out) == {'applied': False}


def test_local_source_permissions_do_not_block_accepted_suite(tmp_path, deployment, monkeypatch):
    manifest = {'app/main.py': deployment.digest_file(put(tmp_path, 'app/main.py'))}
    monkeypatch.setattr(Path, 'unlink', lambda *args, **kwargs: (_ for _ in ()).throw(PermissionError('local owner')))
    result = deployment.clean_files(tmp_path, [manifest], [], apply=True)
    assert result == {'applied': True, 'removed': [], 'retained': ['app/main.py']}
    assert (tmp_path / 'app/main.py').exists()


def test_cleanup_does_not_enumerate_protected_mount_contents(tmp_path, deployment, monkeypatch):
    mount = tmp_path / 'app/private-mount'
    put(tmp_path, 'app/private-mount/secret')
    known = put(tmp_path, 'app/main.py')
    manifest = {'app/main.py': deployment.digest_file(known)}
    iterdir = Path.iterdir

    def guarded(path):
        if path == mount:
            pytest.fail('must not enumerate private mount')
        return iterdir(path)

    monkeypatch.setattr(Path, 'iterdir', guarded)
    result = deployment.clean_files(tmp_path, [manifest], [mount], apply=True)
    assert result['retained'] == ['app/private-mount']
    assert result['removed'] == ['app/main.py']
