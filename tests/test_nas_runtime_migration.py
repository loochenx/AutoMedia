"""Fault injection exercises real configuration/data files, with mocked Docker."""
import copy
import importlib.util
import json
from pathlib import Path
import sqlite3
import time

import pytest


SPEC = importlib.util.spec_from_file_location("nas_runtime_migration",
    Path(__file__).parents[1] / "tools/nas_runtime_migration.py")
assert SPEC and SPEC.loader
runtime = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(runtime)


def image(number):
    return "sha256:" + str(number) * 64


class FakeDocker:
    containers = {}
    aliases = {}
    volumes = {}
    events = []
    failure = None
    serial = 0

    def __init__(self, backup):
        self.backup = backup

    def image(self, reference):
        return {"Id": self.aliases.get(reference, reference)}

    def inspect(self, name):
        return copy.deepcopy(self.containers.get(name))

    def render(self, descriptor):
        assert len(descriptor["files"]) == 1
        return json.loads(Path(descriptor["files"][0]).read_text())

    def compose(self, config, *args):
        return self.run(["docker", "compose", "--project-name", "mediaauto", "-f", str(config), *args])

    def run(self, command, *, optional=False):
        self.events.append(command)
        if command[1:3] == ["volume", "inspect"]:
            return json.dumps([{"Mountpoint": self.volumes[command[-1]]}])
        if command[1:3] == ["image", "save"]:
            Path(command[command.index("-o") + 1]).write_bytes(b"image backup")
        elif command[1:3] == ["image", "tag"]:
            self.aliases[command[-1]] = command[-2]
        elif command[1] == "stop":
            self.containers[command[-1]]["State"]["Running"] = False
        elif command[1] == "rm":
            assert not self.containers[command[-1]]["State"]["Running"]
            del self.containers[command[-1]]
        elif command[1] == "compose":
            config = json.loads(Path(command[command.index("-f") + 1]).read_text())
            roles = command[command.index("--force-recreate") + 1:]
            for key in roles:
                service = config["services"][key]
                name = service["container_name"]
                if self.failure == name:
                    type(self).failure = None
                    raise RuntimeError("injected start failure")
                type(self).serial += 1
                self.containers[name] = {"Id": "new-" + str(self.serial),
                    "Image": self.image(service["image"])["Id"],
                    "State": {"Running": True}, "Config": {"Labels": {
                        "com.docker.compose.project": command[command.index("--project-name") + 1],
                        "com.docker.compose.service": key}}, "Mounts": []}
        return ""


def port(published, target, host="0.0.0.0"):
    return {"published": str(published), "target": target, "host_ip": host, "protocol": "tcp"}


def bind(source, target, read_only=False):
    return {"type": "bind", "source": str(source), "target": target, "read_only": read_only}


@pytest.fixture
def inputs(tmp_path):
    FakeDocker.containers, FakeDocker.aliases = {}, {}
    FakeDocker.events, FakeDocker.volumes = [], {}
    FakeDocker.failure, FakeDocker.serial = None, 0
    root = tmp_path / "live"
    data = root / "data"
    data.mkdir(parents=True)
    (data / "strm-sign.key").write_bytes(b"existing key")
    (data / "video-size-evidence").mkdir()
    (data / "video-size-relay-status").mkdir()
    (data / "video-size-evidence/active.json").write_bytes(b"unchanged evidence")
    runtime.write_json(data / "config.json", {"drivembyObservation": {
        "enabled": True, "fileProbeURL": "http://172.17.0.1:8097"}, "unrelated": "original"})
    with sqlite3.connect(data / "mediaauto.sqlite") as conn:
        conn.executescript("CREATE TABLE pipeline_task(id TEXT,state TEXT);"
                           "INSERT INTO pipeline_task VALUES('existing','completed');"
                           "CREATE TABLE job_run(state TEXT);"
                           "CREATE TABLE receipts(id TEXT);")
    media = tmp_path / "media"
    media.mkdir()
    sample = media / "episode.strm"
    sample.write_bytes(b"signed existing content")
    agent_data = tmp_path / "agent-data"
    agent_data.mkdir()
    (agent_data / "agent.json").write_bytes(b"original agent identity")
    runtime.write_json(agent_data / "config.json", {"disableAutoUpdate": False,
        "access": {"lanUrl": "", "externalBaseUrl": "https://drivemby.fn.250410.xyz"},
        "privateCredential": "unchanged"})
    pan_data = tmp_path / "pansou-data"
    pan_data.mkdir()
    (pan_data / "cache.db").write_bytes(b"existing cache")
    images = {key: image(index) for index, key in enumerate(
        ("normal", "recovery", "agent", "relay", "pansou"), start=1)}
    FakeDocker.aliases = {"mediaauto": images["normal"], "agent-derived": images["agent"],
                          "relay-fixed": images["relay"], "pansou-fixed": images["pansou"]}
    FakeDocker.volumes = {runtime.VOLUMES["agent"]: str(agent_data),
                          runtime.VOLUMES["pansou"]: str(pan_data)}
    external = {"drivemby_agent_data": {"external": True, "name": runtime.VOLUMES["agent"]},
                "pansou_data": {"external": True, "name": runtime.VOLUMES["pansou"]}}
    agent_volume = {"type": "volume", "source": "drivemby_agent_data", "target": "/data"}
    pan_volume = {"type": "volume", "source": "pansou_data", "target": "/app/data"}
    main = {"container_name": "mediaauto", "image": "mediaauto", "network_mode": "bridge",
            "ports": [port(1158, 1158), port(11580, 11580)],
            "volumes": [bind(data, "/data"), bind(media, "/media")],
            "environment": {"MEDIAAUTO_ADMIN_PASSWORD": "private $literal-password",
                            "MEDIAAUTO_COOKIE_SECURE": "false"}}
    agent = {"container_name": runtime.NAMES["agent"], "image": image(6),
             "network_mode": "bridge", "ports": [port(8097, 8098, "192.168.0.4")],
             "volumes": [bind(media, "/media", True), agent_volume],
             "environment": {"DRIVEMBY_URL": "http://127.0.0.1:8099"}}
    relay = {"container_name": runtime.NAMES["relay"], "image": "relay-fixed",
             "network_mode": "service:drivemby-agent", "volumes": [
                 bind(data / "video-size-evidence", "/run/video-size-evidence", True),
                 bind(data / "video-size-relay-status", "/run/video-size-status"),
                 bind(data / "strm-sign.key", "/run/strm-sign.key", True), bind(media, "/media", True),
                 {"type": "volume", "source": "drivemby_agent_data", "target": "/agent-data", "read_only": True}],
             "cap_drop": ["ALL"], "cap_add": ["DAC_OVERRIDE"]}
    pan = {"container_name": runtime.NAMES["pansou"], "image": "pansou-fixed",
           "network_mode": "bridge", "ports": [port(805, 80)], "volumes": [pan_volume],
           "environment": {"PROXY": "private $proxy", "HEALTH_CHECK_INTERVAL": "30"}}
    old = {"main": {"name": "mediaauto", "services": {"mediaauto": main}},
           "agent": {"name": "mediaauto-drivemby-test", "volumes": external, "services": {
               "drivemby-agent": agent, "drivemby-size-relay": relay,
               "drivemby-gateway": {"container_name": runtime.NAMES["gateway"], "image": image(7)}}},
           "pansou": {"name": "pansou", "volumes": external, "services": {
               "pansou-app": pan, "autoheal": {"container_name": runtime.NAMES["autoheal"], "image": image(8)}}}}
    final = {"name": "mediaauto", "volumes": external, "services": {
        "mediaauto": copy.deepcopy(main), "drivemby-agent": copy.deepcopy(agent),
        "drivemby-size-relay": copy.deepcopy(relay), "pansou": copy.deepcopy(pan)}}
    final["services"]["mediaauto"]["ports"] += [port(8097, 8098, "192.168.0.4"), port(8097, 8098, "172.17.0.1")]
    final["services"]["mediaauto"]["environment"].update(
        MEDIAAUTO_AGENT_PLAYBACK_ENABLED="true", MEDIAAUTO_AGENT_UPSTREAM_URL="http://172.17.0.1:18097")
    final["services"]["drivemby-agent"].update(image="agent-derived", ports=[port(18097, 8097, "172.17.0.1")],
        cap_drop=["ALL"], cap_add=["NET_ADMIN", "SETPCAP", "DAC_OVERRIDE"])
    for service in final["services"].values():
        service["pull_policy"] = "never"
    old_projects = {}
    for group, config in old.items():
        path = tmp_path / (group + ".json")
        runtime.write_json(path, config)
        old_projects[group] = {"files": [str(path)]}
        for key, service in config["services"].items():
            name = service["container_name"]
            current_image = FakeDocker.aliases.get(service["image"], service["image"])
            mounts = []
            if name == runtime.NAMES["agent"]:
                mounts = [{"Name": runtime.VOLUMES["agent"], "Destination": "/data"}]
            elif name == runtime.NAMES["pansou"]:
                mounts = [{"Name": runtime.VOLUMES["pansou"], "Destination": "/app/data"}]
            FakeDocker.containers[name] = {"Id": "baseline-" + name, "Image": current_image,
                "State": {"Running": True}, "Mounts": mounts, "Config": {"Labels": {
                    "com.docker.compose.project": config["name"], "com.docker.compose.service": key}}}
    runtime.write_json(root / "docker-compose.yml", old["main"])
    (root / ".env").write_text("PRIVATE=existing\n")
    runtime.write_json(tmp_path / "final.json", final)
    (tmp_path / "final.env").write_text("PRIVATE=final\n")
    report = {"images": images, "isolated_tests_passed": True,
              "recovery_probe_passed": True, "rollback_drill_passed": True}
    runtime.write_json(tmp_path / "verification.json", report)
    manifest = {"schema": 1, "root": str(root), "old_projects": old_projects, "images": images,
        "final": {"files": [str(tmp_path / "final.json")], "env_file": str(tmp_path / "final.env")},
        "verification_report": str(tmp_path / "verification.json"), "protected_files": [str(sample)],
        "minimum_free_bytes": 1}
    runtime.write_json(tmp_path / "manifest.json", manifest)
    return tmp_path, manifest, final


def prepared(inputs):
    path, _, _ = inputs
    backup = path / "batch"
    runtime.prepare(path / "manifest.json", backup, FakeDocker)
    return runtime.Migration(backup, FakeDocker)


def test_configuration_rollback_preserves_new_unrelated_settings_and_receipts(inputs):
    subject = prepared(inputs)
    subject.verify()
    subject.switch("pansou")
    subject.switch("playback")
    main_path = subject.root / "data/config.json"
    agent_path = Path(subject.control["volume_paths"]["agent"]) / "config.json"
    main = json.loads(main_path.read_text())
    assert main["drivembyObservation"]["entryMode"] == "agent-direct"
    assert main["drivembyObservation"]["fileProbeURL"] == "http://172.17.0.1:18097"
    main["unrelated"] = "changed after cutover"
    runtime.write_json(main_path, main)
    agent = json.loads(agent_path.read_text())
    assert agent["disableAutoUpdate"] is True
    agent["privateCredential"] = "new credential after cutover"
    runtime.write_json(agent_path, agent)
    with sqlite3.connect(subject.root / "data/mediaauto.sqlite") as conn:
        conn.execute("INSERT INTO receipts VALUES('new receipt')")
    subject.recover()
    main = json.loads(main_path.read_text())
    assert main["unrelated"] == "changed after cutover"
    assert main["drivembyObservation"] == {"enabled": True, "fileProbeURL": "http://172.17.0.1:8097"}
    agent = json.loads(agent_path.read_text())
    assert agent["disableAutoUpdate"] is False
    assert agent["access"]["lanUrl"] == ""
    assert agent["privateCredential"] == "new credential after cutover"
    with sqlite3.connect(subject.root / "data/mediaauto.sqlite") as conn:
        assert conn.execute("SELECT id FROM receipts").fetchall() == [("new receipt",)]


def test_partial_configuration_write_is_recoverable(inputs, monkeypatch):
    subject = prepared(inputs)
    changes = subject.control["configuration_changes"]
    original = runtime.atomic_write
    agent_path = Path(changes[1]["path"])

    def interrupted(path, data):
        if path == agent_path:
            raise OSError("injected configuration interruption")
        return original(path, data)

    monkeypatch.setattr(runtime, "atomic_write", interrupted)
    with pytest.raises(OSError):
        runtime.apply_configuration(changes, final=True)
    monkeypatch.setattr(runtime, "atomic_write", original)
    runtime.apply_configuration(changes, final=False)
    main = json.loads(Path(changes[0]["path"]).read_text())
    assert "entryMode" not in main["drivembyObservation"]
    assert json.loads(agent_path.read_text())["disableAutoUpdate"] is False


def test_managed_configuration_drift_stops_before_any_write(inputs):
    subject = prepared(inputs)
    main_path = subject.root / "data/config.json"
    before = main_path.read_bytes()
    agent_path = Path(subject.control["volume_paths"]["agent"]) / "config.json"
    agent = json.loads(agent_path.read_text())
    agent["access"]["lanUrl"] = "http://different-nas:8097"
    runtime.write_json(agent_path, agent)
    with pytest.raises(RuntimeError, match="outside this batch"):
        runtime.apply_configuration(subject.control["configuration_changes"], final=True)
    assert main_path.read_bytes() == before


def verified(inputs):
    subject = prepared(inputs)
    subject.verify()
    return subject


def test_pansou_transition_keeps_existing_main_ports_and_original_volumes(inputs):
    subject = verified(inputs)
    original_main = FakeDocker.inspect(FakeDocker(subject.backup), "mediaauto")
    subject.switch("pansou")
    transition = json.loads((subject.root / "docker-compose.yml").read_text())
    assert len(transition["services"]["mediaauto"]["ports"]) == 2
    assert FakeDocker.containers["mediaauto"] == original_main
    assert (subject.backup / "pansou-cold/data/cache.db").read_bytes() == b"existing cache"
    assert FakeDocker.containers["pansou-app"]["Config"]["Labels"]["com.docker.compose.project"] == "mediaauto"
    assert not FakeDocker.containers["pansou-autoheal"]["State"]["Running"]
    assert transition["volumes"]["pansou_data"]["external"] is True


def test_playback_starts_paused_then_activation_only_recreates_main(inputs):
    subject = verified(inputs)
    subject.switch("pansou")
    subject.switch("playback")
    assert FakeDocker.containers["mediaauto"]["Image"] == subject.control["images"]["recovery"]
    agent_id = FakeDocker.containers[runtime.NAMES["agent"]]["Id"]
    report = {"batch": subject.backup.name, "images": subject.control["images"], "checked_at": time.time()}
    report.update({key: True for key in ("identity_passed", "relay_ack_passed", "agent_direct_observation_passed",
        "playback_entry_passed", "agent_self_check_passed", "ui_passed")})
    runtime.write_json(subject.backup / "acceptance.json", report)
    result = subject.switch("activate", subject.backup / "acceptance.json")
    assert result["activated"]
    assert FakeDocker.containers["mediaauto"]["Image"] == subject.control["images"]["normal"]
    assert FakeDocker.containers[runtime.NAMES["agent"]]["Id"] == agent_id
    commands = FakeDocker.events
    assert all("-v" not in command and "down" not in command and "prune" not in command for command in commands)


def test_playback_rollback_keeps_pansou_transition_and_new_database_facts(inputs):
    subject = verified(inputs)
    subject.switch("pansou")
    pan_id = FakeDocker.containers["pansou-app"]["Id"]
    subject.switch("playback")
    with sqlite3.connect(subject.root / "data/mediaauto.sqlite") as conn:
        conn.execute("INSERT INTO receipts VALUES('after-cutover')")
    subject.recover()
    assert json.loads((subject.root / "docker-compose.yml").read_text())["services"].keys() == {"mediaauto", "pansou"}
    assert FakeDocker.containers["pansou-app"]["Id"] == pan_id
    assert FakeDocker.containers[runtime.NAMES["agent"]]["Image"] == image(6)
    assert runtime.NAMES["gateway"] in FakeDocker.containers
    with sqlite3.connect(subject.root / "data/mediaauto.sqlite") as conn:
        assert conn.execute("SELECT id FROM receipts").fetchall() == [("after-cutover",)]
    assert subject.state()["data_rewound"] is False


def test_pansou_failure_restores_old_project_without_restarting_main(inputs):
    subject = verified(inputs)
    main_id = FakeDocker.containers["mediaauto"]["Id"]
    FakeDocker.failure = "pansou-app"
    with pytest.raises(RuntimeError, match="injected"):
        subject.switch("pansou")
    assert FakeDocker.containers["mediaauto"]["Id"] == main_id
    assert FakeDocker.containers["pansou-app"]["Config"]["Labels"]["com.docker.compose.project"] == "pansou"
    assert FakeDocker.containers["pansou-autoheal"]["State"]["Running"]
    assert subject.state()["recovered"]


@pytest.mark.parametrize("failure", [runtime.NAMES["agent"], runtime.NAMES["relay"], "mediaauto"])
def test_each_playback_start_fault_restores_agent_namespace_and_gateway(inputs, failure):
    subject = verified(inputs)
    subject.switch("pansou")
    FakeDocker.failure = failure
    with pytest.raises(RuntimeError, match="injected"):
        subject.switch("playback")
    assert FakeDocker.containers[runtime.NAMES["agent"]]["Image"] == image(6)
    assert FakeDocker.containers[runtime.NAMES["relay"]]["State"]["Running"]
    assert FakeDocker.containers[runtime.NAMES["gateway"]]["State"]["Running"]
    assert FakeDocker.containers["mediaauto"]["Image"] == subject.control["images"]["recovery"]


def test_busy_database_blocks_before_stopping_playback_group(inputs):
    subject = verified(inputs)
    subject.switch("pansou")
    before = copy.deepcopy(FakeDocker.containers)
    with sqlite3.connect(subject.root / "data/mediaauto.sqlite") as conn:
        conn.execute("INSERT INTO job_run VALUES('queued')")
    with pytest.raises(RuntimeError, match="In-flight"):
        subject.switch("playback")
    assert FakeDocker.containers == before
    assert not subject.state().get("playback_started")


@pytest.mark.parametrize("mutation", ["compose", "env", "identity", "frozen", "container"])
def test_changes_outside_batch_block_before_stopping_any_container(inputs, mutation):
    subject = verified(inputs)
    if mutation == "compose":
        (subject.root / "docker-compose.yml").write_text("outside change")
    elif mutation == "env":
        (subject.root / ".env").write_text("outside change")
    elif mutation == "identity":
        path = Path(subject.control["volume_paths"]["agent"]) / "agent.json"
        path.write_text("other identity")
    elif mutation == "frozen":
        (subject.backup / "final.json").write_text("modified")
    elif mutation == "container":
        FakeDocker.containers["mediaauto"]["Id"] = "external-recreate"
    before = copy.deepcopy(FakeDocker.containers)
    with pytest.raises(RuntimeError):
        subject.switch("pansou")
    assert FakeDocker.containers == before


@pytest.mark.parametrize("mutation", ["main_digest", "port", "volume", "pan_env", "relay_write", "network", "capability", "password", "pull"])
def test_prepare_rejects_unreviewed_deployment_changes(inputs, mutation):
    path, _, final = inputs
    service = final["services"]
    if mutation == "main_digest":
        service["mediaauto"]["image"] = image(1)
    elif mutation == "port":
        service["drivemby-agent"]["ports"] = [port(18097, 8097)]
    elif mutation == "volume":
        final["volumes"]["drivemby_agent_data"]["external"] = False
    elif mutation == "pan_env":
        service["pansou"]["environment"]["PROXY"] = "new setting"
    elif mutation == "relay_write":
        service["drivemby-size-relay"]["volumes"][0]["read_only"] = False
    elif mutation == "network":
        service["drivemby-agent"]["network_mode"] = "host"
    elif mutation == "capability":
        service["drivemby-agent"]["cap_add"].append("SYS_ADMIN")
    elif mutation == "password":
        service["mediaauto"]["environment"]["MEDIAAUTO_ADMIN_PASSWORD"] = "replacement"
    elif mutation == "pull":
        service["pansou"]["pull_policy"] = "always"
    runtime.write_json(path / "final.json", final)
    with pytest.raises(RuntimeError):
        runtime.prepare(path / "manifest.json", path / "batch", FakeDocker)


def test_missing_recovery_evidence_prevents_verification(inputs):
    path, _, _ = inputs
    report = json.loads((path / "verification.json").read_text())
    report["recovery_probe_passed"] = False
    runtime.write_json(path / "verification.json", report)
    subject = prepared(inputs)
    with pytest.raises(RuntimeError, match="evidence"):
        subject.verify()
    assert not subject.state()["verified"]


def test_shared_lock_excludes_code_release_and_runtime_prepare(inputs):
    path, manifest, _ = inputs
    with runtime.exclusive(Path(manifest["root"])):
        with pytest.raises(RuntimeError, match="already running"):
            runtime.prepare(path / "manifest.json", path / "batch", FakeDocker)
    assert not (path / "batch").exists()


def test_corrupted_live_identity_does_not_prevent_safe_topology_recovery(inputs):
    subject = verified(inputs)
    subject.switch("pansou")
    subject.switch("playback")
    identity = Path(subject.control["volume_paths"]["agent"]) / "agent.json"
    identity.write_bytes(b"diagnostic failure state")
    subject.recover()
    assert identity.read_bytes() == b"diagnostic failure state"
    assert FakeDocker.containers[runtime.NAMES["agent"]]["Image"] == image(6)


def test_resolved_compose_values_escape_literal_dollars(inputs):
    subject = prepared(inputs)
    snapshot = json.loads((subject.backup / "final.json").read_text())
    assert snapshot["services"]["mediaauto"]["environment"]["MEDIAAUTO_ADMIN_PASSWORD"] == "private $$literal-password"
    assert snapshot["services"]["pansou"]["environment"]["PROXY"] == "private $$proxy"


def test_activation_without_fresh_stage_evidence_cannot_resume_workers(inputs):
    subject = verified(inputs)
    subject.switch("pansou")
    subject.switch("playback")
    with pytest.raises(RuntimeError, match="fresh acceptance"):
        subject.switch("activate")
    report = subject.backup / "wrong-report.json"
    runtime.write_json(report, {"batch": "other-batch", "checked_at": time.time()})
    with pytest.raises(RuntimeError, match="does not match"):
        subject.switch("activate", report)
    assert FakeDocker.containers["mediaauto"]["Image"] == subject.control["images"]["recovery"]
