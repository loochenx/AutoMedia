"""Exercise the NAS code path through the same request and recovery entry points."""
import hashlib
import io
import json
import shutil
import tarfile
from pathlib import Path
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4
from unittest.mock import Mock, patch
from zipfile import ZipFile

import httpx
import pytest

from app.contracts.system_updates import UpdateRequest


def request(operation, services=()):
    return UpdateRequest(id=uuid4(), operation=operation, services=list(services), createdAt=datetime.now(timezone.utc))


@pytest.fixture
def releases(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / "tools"))
    import runtime_supervisor as module
    import code_package as pkg
    import code_update as updates
    import code_registry as registry

    source = tmp_path / "source"
    for name in pkg.BASE_FILES | {"app/main.py", "WebFrontend/dist/index.html"}:
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('VERSION = "1.0.0"' if name == "app/version.py" else name)
    records = {}

    def build(number, *, backend=False):
        revision = str(number) * 40
        (source / "WebFrontend/dist/index.html").write_text(f"<p>{number}</p>")
        (source / "app/version.py").write_text(f'VERSION = "1.0.{number}"')
        if backend:
            (source / "app/main.py").write_text(f"print({number})")
        directory = tmp_path / revision
        with patch.object(pkg.subprocess, "check_output", return_value=b"fixture-system-package\t1.0\n"):
            pkg.pack(source, directory, revision, f"v1.0.{number}")
        record = json.loads((directory / "code-release.json").read_bytes())
        records[revision] = directory / "app-code.zip"
        return record

    base = build(1)
    monkeypatch.setattr(updates, "BASE_RECORD", tmp_path / base["revision"] / "code-release.json")
    work = tmp_path / "update-state"
    for folder in ("status", "requests"):
        (work / "channel" / folder).mkdir(parents=True)
    owner = module.Supervisor(work)
    owner.state["runtimeBase"] = base["revision"]
    mounted_db = tmp_path / "automedia.sqlite"
    mounted_db.touch()
    monkeypatch.setattr(module, "Path", lambda path: mounted_db if path == "/data/automedia.sqlite" else Path(path))
    monkeypatch.setattr(registry, "download", lambda layer, path, **_: shutil.copyfile(records[layer], path))
    state = {"process": base, "target": base, "fail": None}
    monkeypatch.setattr(registry, "discover", lambda channel: (state["target"], state["target"]["revision"]))
    monkeypatch.setattr(registry, "discover_compatible", Mock(side_effect=lambda *_: state.get("compatible")))
    process_calls = []

    def start(code):
        process_calls.append("start")
        state["process"] = code.active()

    def stop(_code):
        process_calls.append("stop")

    def probe(code, *, local=False):
        active = code.active()
        if active == state["fail"]:
            raise ValueError("simulated_unhealthy_release")
        return state["process"]["backend"], active["index"], state["process"]["revision"]

    monkeypatch.setattr(module.ProcessCode, "start", start)
    monkeypatch.setattr(module.ProcessCode, "stop", stop)
    monkeypatch.setattr(module.ProcessCode, "probe", probe)
    monkeypatch.setattr(module.ProcessCode, "require_idle", lambda self: None)
    return SimpleNamespace(owner=owner, state=state, build=build, base=base, process_calls=process_calls, source=source, module=module)


def test_ui_then_backend_then_failed_backend_and_restart_recovery(releases, monkeypatch):
    ctx = releases
    owner = ctx.owner
    ui = ctx.build(2)
    assert ui["backend"] == ctx.base["backend"]
    ctx.state["target"] = ui
    owner.execute(request("check"))
    owner.execute(request("update", ["automedia"]))
    assert owner.status.run.phase == "succeeded" and owner.status.suiteVersion == "v1.0.2"
    assert owner.code.active() == ui and ctx.state["process"] == ctx.base
    assert ctx.process_calls == []

    backend = ctx.build(3, backend=True)
    ctx.state["target"] = backend
    owner.execute(request("check"))
    owner.execute(request("update", ["automedia"]))
    assert owner.status.run.phase == "succeeded" and ctx.state["process"] == backend
    assert owner.code.active() == backend
    assert ctx.process_calls == ["stop", "start"]

    failed = ctx.build(4, backend=True)
    ctx.state.update(target=failed, fail=failed)
    owner.execute(request("check"))
    with monkeypatch.context() as scope:
        scope.setattr(owner.code, "verify", Mock(side_effect=RuntimeError("simulated_unhealthy_release")))
        scope.setattr(owner.code, "verify_recovery", Mock(return_value=backend["revision"]))
        owner.execute(request("update", ["automedia"]))
    assert owner.status.run.phase == "failed" and owner.status.available
    assert owner.run_details().failure.service == "automedia"
    assert owner.code.app_step().state == "recovered"
    assert "v1.0.3" in owner.code.app_step().message
    assert owner.code.active() == backend and ctx.state["process"] == backend
    assert (owner.code.folder / "previous").readlink().name == ui["revision"]
    assert owner.state["transaction"] is None

    import code_update
    owner.begin_request(request("update", ["automedia"]))
    owner.save_transaction(dict(kind="code", previous=backend["revision"], base=ctx.base["revision"], restart=True))
    code_update.point(owner.code.folder, "current", failed["revision"])
    restarted = ctx.module.Supervisor(owner.work)
    restarted.boot()
    assert restarted.code.active() == backend and restarted.state["transaction"] is None
    assert restarted.code.app_step().state == "recovered"


def test_http_contract_changes_keep_the_baked_runtime_compatible(releases):
    ctx = releases
    response_models = ctx.source / "app/contracts/api_responses.py"
    response_models.parent.mkdir()
    response_models.write_text("class SubscriptionEpisode: pass")
    application = ctx.build(2)
    assert application["runtime"] == ctx.base["runtime"]
    assert application["backend"] != ctx.base["backend"]

    (response_models.parent / "system_updates.py").write_text("class UpdateRequest: pass")
    assert ctx.build(3)["runtime"] != application["runtime"]


def test_unverified_rollback_keeps_journal_and_locks_updates(releases, monkeypatch):
    ctx = releases
    monkeypatch.setattr(ctx.owner.code, "verify", Mock(side_effect=RuntimeError("unhealthy")))
    broken = ctx.build(2, backend=True)
    ctx.state.update(target=broken, fail=broken)
    monkeypatch.setattr(ctx.owner.code, "verify_recovery", Mock(side_effect=RuntimeError("unhealthy")))
    ctx.owner.execute(request("update", ["automedia"]))
    assert ctx.owner.state["transaction"] and not ctx.owner.status.available
    step = ctx.owner.code.app_step()
    assert step.state == "failed" and "待核实" in step.message
    assert ctx.owner.run_details().failure.phase == "validating"


def test_resume_verifies_journal_target_before_cleanup(releases):
    from code_update import point
    ctx = releases
    owner = ctx.owner
    ui = ctx.build(2)
    ctx.state["target"] = ui
    with patch.object(owner.code, "complete", side_effect=SystemExit), pytest.raises(SystemExit):
        owner.execute(request("update", ["automedia"]))
    journal = owner.state["transaction"]
    assert journal["verified"] and journal["target"] == ui["revision"]
    point(owner.code.folder, "current", None)
    restarted = ctx.module.Supervisor(owner.work)
    with pytest.raises(RuntimeError, match="code_recovery_target_changed"):
        restarted.boot()
    assert restarted.state["transaction"] == journal and restarted.status.run.phase != "succeeded"
    point(owner.code.folder, "current", ui["revision"])
    restarted.boot()
    assert restarted.status.run.phase == "succeeded" and restarted.state["transaction"] is None
    assert ctx.state["process"] == ui


def test_restarted_backend_requires_target_process_even_with_matching_digests(releases, monkeypatch):
    import code_update
    ctx = releases
    backend = ctx.build(2, backend=True)
    ctx.state["target"] = backend
    original = ctx.owner.code.probe

    def wrong_process(*, local=False):
        backend_hash, index, revision = original(local=local)
        if ctx.owner.code.active() == backend:
            return backend_hash, index, ctx.base["revision"]
        return backend_hash, index, revision

    monkeypatch.setattr(ctx.owner.code, "probe", wrong_process)
    with patch.object(code_update, "time", monotonic=iter([0, 121, 122]).__next__):
        ctx.owner.execute(request("update", ["automedia"]))
    assert ctx.owner.status.run.phase == "failed" and ctx.owner.code.active() == ctx.base
    assert ctx.owner.state["transaction"] is None


def test_only_publish_tools_are_excluded_from_runtime(releases):
    ctx = releases
    tools = ctx.source / "tools"
    tools.mkdir()
    publish_scripts = [tools / name for name in ("publish_beta.sh", "publish_release_set.py",
                                                  "registry_tag_exists.sh", "runtime_acceptance.py")]
    for path in publish_scripts:
        path.write_text("publish-only change")
    original = ctx.build(2)
    for path in publish_scripts:
        path.unlink()
    assert ctx.build(2) == original
    for name in ("tools/runtime_supervisor.py", "tools/start_application.py", "tools/release_catalog.py",
                 "app/migrations/new.py", "requirements.txt", "compose.yaml"):
        path = ctx.source / name
        path.parent.mkdir(exist_ok=True)
        with path.open("a") as output:
            output.write("runtime change")
        changed = ctx.build(2)
        assert changed["runtime"] != original["runtime"], name
        original = changed


def test_incompatible_runtime_and_channel_downgrade(releases):
    ctx = releases
    ctx.state["target"] = ctx.build(2)
    ctx.owner.execute(request("update", ["automedia"]))
    ctx.state["target"] = ctx.base
    ctx.owner.execute(request("check"))
    assert not any(c.canUpdate for c in ctx.owner.status.components if c.id == "automedia")
    migration = ctx.source / "app/migrations/new.py"
    migration.parent.mkdir()
    migration.touch()
    incompatible = ctx.build(3)
    assert incompatible["runtime"] != ctx.base["runtime"]
    ctx.state["target"] = incompatible
    ctx.owner.execute(request("check"))
    assert ctx.owner.code.target is None
    assert ctx.owner.status.components[0].method == "nas"
    assert ctx.owner.status.components[0].latestVersion == incompatible["version"]
    assert not ctx.owner.status.components[0].canUpdate


def test_one_click_updates_current_runtime_before_recommending_image(releases):
    from code_registry import discover_compatible

    ctx = releases
    compatible = ctx.build(2, backend=True)
    migration = ctx.source / "app/migrations/new.py"
    migration.parent.mkdir()
    migration.touch()
    latest = ctx.build(3)
    ctx.state.update(target=latest, compatible=(compatible, compatible["revision"]))

    ctx.owner.execute(request("update", ["automedia"]).model_copy(update={"checkFirst": True}))

    discover_compatible.assert_called_once_with("stable", ctx.base["runtime"])
    assert ctx.owner.status.run.phase == "succeeded"
    assert ctx.owner.code.active() == compatible
    assert ctx.state["process"] == compatible
    item = ctx.owner.status.components[0]
    assert (item.currentVersion, item.latestVersion, item.method) == ("v1.0.2", "v1.0.3", "nas")
    assert not item.canUpdate and ctx.owner.plan_token is None

    ctx.owner.execute(request("check"))
    assert ctx.owner.code.target is None
    assert ctx.owner.status.components[0].method == "nas"


def test_unverified_archive_cannot_switch(releases):
    import code_package
    ctx = releases
    path = ctx.source / "invalid.zip"
    with ZipFile(path, "w") as f:
        for name in ("app/main.py", "app/version.py", "WebFrontend/dist/index.html", "../escape"):
            f.writestr(name, "")
    with pytest.raises(ValueError, match="digest"):
        code_package.extract(path, ctx.source / "out", ctx.base)
    with pytest.raises(ValueError, match="contents"):
        code_package.extract(path, ctx.source / "out", dict(ctx.base, package=code_package.sha(path.read_bytes())))
    assert not (ctx.source / "escape").exists()


@pytest.mark.parametrize("protocol", [3, 4])
@pytest.mark.parametrize("registry", ["ghcr.io", "docker.io"])
def test_registry_validates_the_release_protocol_without_forwarding_reader_token(releases, tmp_path, monkeypatch, protocol, registry):
    import code_registry as reg
    from release_catalog import runtime_catalog_tag

    repository = f"{registry}/loochenx/automedia"
    monkeypatch.setenv("AUTOMEDIA_RELEASE_REPOSITORY", repository)
    config_key = "https://index.docker.io/v1/" if registry == "docker.io" else registry
    token_host = "auth.docker.io" if registry == "docker.io" else registry
    manifest_host = "registry-1.docker.io" if registry == "docker.io" else registry
    service = "registry.docker.io" if registry == "docker.io" else registry
    record = releases.base
    matching = runtime_catalog_tag("stable", record["runtime"])
    wrong = runtime_catalog_tag("stable", "0" * 64)
    blobs = {}

    def blob(content):
        digest = "sha256:" + hashlib.sha256(content).hexdigest()
        blobs[digest] = content
        return {"digest": digest, "size": len(content)}

    def layer(name, content):
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode="w:gz") as tar:
            info = tarfile.TarInfo(name)
            info.size = len(content)
            tar.addfile(info, io.BytesIO(content))
        return blob(stream.getvalue())

    config = blob(json.dumps({"config": {"Labels": {"io.automedia.role": "catalog",
        "org.opencontainers.image.revision": record["revision"]}}}).encode())
    package = layer("app-code.zip", b"fixture")
    release_set = layer("release-set.json", json.dumps({
        "schema": 1, "protocol": protocol, "revision": record["revision"],
        "images": {role: f"{repository}@sha256:" + str(index) * 64
                   for index, role in enumerate(("normal", "hold") if protocol == 4 else ("normal", "hold", "relay"), 1)},
    }).encode())
    manifest = blob(json.dumps(dict(config=config, layers=[release_set, package, layer("code-release.json", json.dumps(record).encode())])).encode())
    def serve(req):
        if req.url.host == "storage.example":
            assert "authorization" not in req.headers
            return httpx.Response(200, content=blobs[req.url.path[1:]])
        if req.url.path == "/token":
            assert req.url.host == token_host
            assert dict(req.url.params) == {"service": service, "scope": "repository:loochenx/automedia:pull"}
            assert req.headers["authorization"] == "Basic fixture"
            return httpx.Response(200, json={"token": "reader"})
        assert req.url.host == manifest_host
        assert req.headers["authorization"] == "Bearer reader"
        key = req.url.path.split("/")[-1]
        if key in {"release-latest", matching, wrong}:
            return httpx.Response(200, json={"manifests": [dict(manifest, platform=dict(os="linux", architecture="amd64"))]})
        if key.startswith("release-runtime-"):
            return httpx.Response(404)
        return httpx.Response(307, headers={"Location": "https://storage.example/" + key})
    auth = tmp_path / "reader.json"
    proxy = "http://proxy.example:3128"
    auth.write_text(json.dumps({"auths": {config_key: {"auth": "fixture"}}, "proxies": {"default": {"httpsProxy": proxy}}}))
    monkeypatch.setattr(reg, "CONFIG", auth)
    client = httpx.Client(transport=httpx.MockTransport(serve))
    with patch.object(reg.httpx, "Client", return_value=client) as factory, reg.open_registry(30) as reader:
        factory.assert_called_once_with(timeout=30, proxy=proxy)
        if protocol == 3:
            with pytest.raises(ValueError, match="catalog_contract_invalid"):
                reader.candidate("stable")
            return
        actual, descriptor = reader.candidate("stable")
        assert actual == record and reader.file(descriptor, "app-code.zip", 1024) == b"fixture"
        assert reader.candidate("stable", runtime=record["runtime"]) == (actual, descriptor)
        assert reader.candidate("stable", runtime="1" * 64) is None
        with pytest.raises(ValueError, match="code_catalog_runtime"):
            reader.candidate("stable", runtime="0" * 64)
        blobs[descriptor["digest"]] = b"changed"
        with pytest.raises(ValueError, match="digest"):
            reader.file(descriptor, "app-code.zip", 1024)


def test_release_publisher_labels_only_the_verified_runtime(releases):
    from publish_release_set import compatibility_tag

    record = releases.base
    metadata = releases.source.parent / record["revision"] / "code-release.json"
    assert compatibility_tag(metadata, record["revision"], record["version"]) == f'release-runtime-stable-{record["runtime"]}'
    with pytest.raises(ValueError, match="published_code_release_mismatch"):
        compatibility_tag(metadata, "0" * 40, record["version"])
    beta = f'{record["version"]}-beta.{record["revision"][:12]}'
    metadata.write_text(json.dumps(dict(record, version=beta)))
    assert compatibility_tag(metadata, record["revision"], beta) == f'release-runtime-beta-{record["runtime"]}'


def test_hold_image_disables_code_installation_even_with_a_valid_base(releases, monkeypatch):
    owner = releases.owner
    releases.state["target"] = releases.build(2)
    monkeypatch.setenv("AUTOMEDIA_CODE_DISABLED", "true")
    owner.execute(request("check"))
    assert not owner.code.deployed() and not owner.status.components[0].canUpdate


@pytest.mark.parametrize("credential", [None, "expired"])
def test_public_registry_can_check_without_credentials_or_after_expiry(tmp_path, monkeypatch, credential):
    import code_registry as reg
    from release_catalog import DOCKER_HUB_REPOSITORY

    monkeypatch.setenv("AUTOMEDIA_RELEASE_REPOSITORY", DOCKER_HUB_REPOSITORY)

    seen = []

    def serve(request):
        assert request.url.host == "ghcr.io" and request.url.path == "/token"
        assert request.url.params["scope"] == "repository:loochenx/automedia:pull"
        authorization = request.headers.get("authorization")
        seen.append(authorization)
        if authorization:
            return httpx.Response(401)
        return httpx.Response(200, json={"token": "anonymous-fixture"})

    config = tmp_path / "reader.json"
    if credential:
        config.write_text(json.dumps({"auths": {"ghcr.io": {"auth": credential}}}))
    monkeypatch.setattr(reg, "CONFIG", config)
    client = httpx.Client(transport=httpx.MockTransport(serve))
    with patch.object(reg.httpx, "Client", return_value=client), reg.open_registry(30, channel="beta") as registry:
        assert registry.token == "anonymous-fixture"
    assert seen == (["Basic expired", None] if credential else [None])
