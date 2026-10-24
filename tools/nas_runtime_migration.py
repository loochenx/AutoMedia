"""Staged, locked runtime migration; never restore production data from backup.

Run prepare AFTER the compatible code release. A private input manifest contains:
{
  "schema": 1, "root": "/vol1/1000/Docker/mediaauto",
  "final": {"files": ["/absolute/candidate.compose.yml"],
            "env_file": "/absolute/runtime.env"},
  "old_projects": {
    "main": {"files": ["/absolute/docker-compose.yml"], "env_file": "/absolute/.env"},
    "agent": {"files": ["/absolute/agent.yml", "/absolute/relay.yml"],
              "env_file": "/absolute/agent.env"},
    "pansou": {"files": ["/absolute/pansou.yml"], "env_file": "/absolute/pansou.env"}
  },
  "images": {"normal": "sha256:...", "recovery": "sha256:...",
             "agent": "sha256:...", "relay": "sha256:...", "pansou": "sha256:..."},
  "verification_report": "/absolute/isolated-verification.json",
  "protected_files": ["/absolute/representative.strm"],
  "minimum_free_bytes": 2147483648
}
The verification report must identify the same images and attest
isolated_tests_passed, recovery_probe_passed, rollback_drill_passed=true.

CLI: prepare --manifest ... --backup NEW_DIRECTORY; verify --backup ...;
switch --stage pansou|playback --backup ...; status --backup ...;
switch --stage activate --acceptance REPORT --backup ...; recover --backup ... .
Activation requires a fresh report with batch=<backup directory name>, images,
and identity_passed, relay_ack_passed, agent_direct_observation_passed,
playback_entry_passed, agent_self_check_passed, ui_passed=true. It authorizes
normal workers, not a claim that later real-device/performance acceptance passed.
All commands use the same .release.lock as nas_release.py. No Docker operation
uses down, prune, pull, build, rm -v, or remove-orphans.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import time


NAMES = {"main": "mediaauto", "agent": "mediaauto-drivemby-agent",
         "gateway": "mediaauto-drivemby-gateway", "relay": "mediaauto-drivemby-size-relay",
         "pansou": "pansou-app", "autoheal": "pansou-autoheal"}
SERVICES = {"main": "mediaauto", "agent": "drivemby-agent",
            "relay": "drivemby-size-relay", "pansou": "pansou"}
VOLUMES = {"agent": "mediaauto-drivemby-test_drivemby_agent_data",
           "pansou": "pansou_pansou-data"}
GROUPS = {"main": ("main",), "agent": ("agent", "gateway", "relay"),
          "pansou": ("pansou", "autoheal")}


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_json(path: Path, value) -> None:
    atomic_write(path, (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode())


def atomic_write(path: Path, data: bytes) -> None:
    if path.is_symlink():
        raise RuntimeError("Refusing a symlink deployment entry")
    temporary = path.with_name(path.name + ".runtime-new")
    previous = path.stat() if path.exists() else None
    with temporary.open("xb") as stream:
        os.chmod(temporary, 0o600)
        if previous is not None and os.geteuid() == 0:
            os.fchown(stream.fileno(), previous.st_uid, previous.st_gid)
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)


def compose_snapshot(value):
    """Resolved values are literal; Compose would interpolate '$' again on use."""
    if isinstance(value, str):
        return value.replace("$", "$$")
    if isinstance(value, list):
        return [compose_snapshot(item) for item in value]
    if isinstance(value, dict):
        return {key: compose_snapshot(item) for key, item in value.items()}
    return value


def configuration_changes(root: Path, volume_paths: dict) -> list[dict]:
    main_path = root / "data/config.json"
    agent_path = Path(volume_paths["agent"]) / "config.json"
    main, agent = (json.loads(path.read_text()) for path in (main_path, agent_path))
    observation = main.get("drivembyObservation")
    if not isinstance(observation, dict) or observation.get("enabled") is not True:
        raise RuntimeError("An enabled, reviewed observation binding is required")
    access = agent.get("access")
    if not isinstance(access, dict):
        raise RuntimeError("Agent access configuration is missing")

    def field(keys, before, after):
        return {"keys": keys, "before": {"present": before is not _MISSING,
                "value": None if before is _MISSING else before},
                "after": {"present": True, "value": after}}

    return [{"path": str(main_path), "fields": [field(["drivembyObservation"], observation,
             {**observation, "entryMode": "agent-direct", "fileProbeURL": "http://172.17.0.1:18097"})]},
            {"path": str(agent_path), "fields": [
                field(["disableAutoUpdate"], agent.get("disableAutoUpdate", _MISSING), True),
                field(["access", "lanUrl"], access.get("lanUrl", _MISSING), "http://192.168.0.4:8097"),
                field(["access", "externalBaseUrl"], access.get("externalBaseUrl", _MISSING),
                      "https://drivemby.fn.250410.xyz")]}]


_MISSING = object()


def apply_configuration(changes: list[dict], *, final: bool) -> None:
    prepared = []
    for change in changes:
        path = Path(change["path"])
        value = json.loads(path.read_text())
        for field in change["fields"]:
            parent = value
            for key in field["keys"][:-1]:
                if not isinstance(parent.get(key), dict):
                    raise RuntimeError("A managed configuration object changed")
                parent = parent[key]
            key = field["keys"][-1]
            current = {"present": key in parent, "value": parent.get(key)}
            if current not in (field["before"], field["after"]):
                raise RuntimeError("A managed configuration field changed outside this batch")
            target = field["after" if final else "before"]
            if target["present"]:
                parent[key] = target["value"]
            else:
                parent.pop(key, None)
        prepared.append((path, value))
    for path, value in prepared:
        atomic_write(path, (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode())


@contextmanager
def exclusive(root: Path):
    with (root / ".release.lock").open("a") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("A code release or runtime migration is already running") from None
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


class Docker:
    def __init__(self, backup: Path):
        self.backup = backup

    def run(self, args: list[str], *, optional=False) -> str:
        result = subprocess.run(args, capture_output=True, text=True, check=False)
        with (self.backup / "runtime.log").open("a") as stream:
            stream.write(json.dumps({"argv": args, "returncode": result.returncode}) + "\n")
            if result.returncode:
                stream.write(result.stderr + "\n")
        if result.returncode:
            if optional and "No such" in result.stderr:
                return ""
            raise RuntimeError("Docker command failed; see private runtime.log")
        return result.stdout

    def inspect(self, name: str):
        raw = self.run(["docker", "container", "inspect", name], optional=True)
        return json.loads(raw)[0] if raw else None

    def image(self, reference: str):
        return json.loads(self.run(["docker", "image", "inspect", reference]))[0]

    def compose(self, config: Path, *args: str):
        return self.run(["docker", "compose", "--project-name", "mediaauto",
                         "-f", str(config), *args])

    def render(self, descriptor: dict):
        command = ["docker", "compose"]
        for name in descriptor["files"]:
            path = Path(name)
            if not path.is_absolute() or not path.is_file() or path.is_symlink():
                raise RuntimeError("Compose inputs must be existing absolute regular files")
            command += ["-f", str(path)]
        if descriptor.get("env_file"):
            command += ["--env-file", descriptor["env_file"]]
        return json.loads(self.run(command + ["config", "--format", "json"]))


def ports(service: dict) -> set[tuple[str, int, int]]:
    result = set()
    for port in service.get("ports", []):
        if not isinstance(port, dict) or port.get("protocol", "tcp") != "tcp":
            raise RuntimeError("Expected normalized TCP port mappings")
        result.add((port.get("host_ip", "0.0.0.0"), int(port["published"]), int(port["target"])))
    return result


def validate_final(config: dict, images: dict, docker: Docker, old: dict, root: Path):
    services = config.get("services", {})
    if config.get("name") != "mediaauto" or set(services) != set(SERVICES.values()):
        raise RuntimeError("The final project must contain exactly the four planned services")
    external = config.get("volumes", {})
    for name in VOLUMES.values():
        if not any(v.get("external") is True and v.get("name") == name
                   for v in external.values()):
            raise RuntimeError("Missing an explicitly named external production volume")
    for role, key in SERVICES.items():
        service = services[key]
        if (service.get("container_name") != NAMES[role] or service.get("build")
                or service.get("pull_policy") != "never"
                or service.get("privileged") or service.get("pid") == "host"):
            raise RuntimeError("Unsafe runtime service configuration")
        expected_network = "service:drivemby-agent" if role == "relay" else "bridge"
        if service.get("network_mode") != expected_network:
            raise RuntimeError("Unexpected network mode")
        image_role = "normal" if role == "main" else role
        if role == "main" and service["image"] != "mediaauto":
            raise RuntimeError("Main image must retain the mediaauto release alias")
        if docker.image(service["image"])["Id"] != images[image_role]:
            raise RuntimeError("A configured image differs from the verified image ID")
    main, agent, relay, pansou = (services[SERVICES[r]] for r in SERVICES)
    if ports(main) != {("0.0.0.0", 1158, 1158), ("0.0.0.0", 11580, 11580),
                       ("192.168.0.4", 8097, 8098), ("172.17.0.1", 8097, 8098)}:
        raise RuntimeError("Main port takeover differs from the reviewed topology")
    if ports(agent) != {("172.17.0.1", 18097, 8097)} or ports(relay):
        raise RuntimeError("Agent or relay exposes an unexpected port")
    if ports(pansou) != {("0.0.0.0", 805, 80)}:
        raise RuntimeError("PanSou port differs from the baseline")
    if (set(agent.get("cap_drop", [])) != {"ALL"}
            or set(agent.get("cap_add", [])) != {"NET_ADMIN", "SETPCAP", "DAC_OVERRIDE"}
            or set(relay.get("cap_add", [])) != {"DAC_OVERRIDE"}
            or set(relay.get("cap_drop", [])) != {"ALL"}):
        raise RuntimeError("Unexpected Agent/relay capability boundary")
    old_main = old["main"]["services"]["mediaauto"]
    for key in ("MEDIAAUTO_ADMIN_PASSWORD", "MEDIAAUTO_COOKIE_SECURE"):
        if main.get("environment", {}).get(key) != old_main.get("environment", {}).get(key):
            raise RuntimeError("Main authentication configuration changed")
    if main.get("environment", {}).get("MEDIAAUTO_AGENT_PLAYBACK_ENABLED") != "true":
        raise RuntimeError("The final playback listener must be enabled")
    if (main.get("environment", {}).get("MEDIAAUTO_AGENT_UPSTREAM_URL") != "http://172.17.0.1:18097"
            or agent.get("environment", {}).get("DRIVEMBY_URL") != "http://127.0.0.1:8099"):
        raise RuntimeError("Unexpected internal upstream")
    for role, target, expected in (("main", "/data", str(root / "data")),
                                   ("agent", "/data", VOLUMES["agent"]),
                                   ("relay", "/agent-data", VOLUMES["agent"]),
                                   ("pansou", "/app/data", VOLUMES["pansou"])):
        mounts = services[SERVICES[role]].get("volumes", [])
        matching = [m for m in mounts if m.get("target") == target]
        if len(matching) != 1:
            raise RuntimeError("Missing required persistent mount")
        mount = matching[0]
        source = mount.get("source")
        if mount.get("type") == "volume":
            source = external.get(source, {}).get("name")
        if source != expected:
            raise RuntimeError("Persistent mount would change production data")
    old_pan = next(s for s in old["pansou"]["services"].values()
                   if s.get("container_name") == NAMES["pansou"])
    if pansou.get("environment", {}) != old_pan.get("environment", {}):
        raise RuntimeError("PanSou search/private environment differs from the baseline")
    for role in ("main", "agent", "relay"):
        group = "main" if role == "main" else "agent"
        original = next(s for s in old[group]["services"].values()
                        if s.get("container_name") == NAMES[role])
        previous = {m["target"]: m for m in original.get("volumes", [])
                    if m.get("type") == "bind"}
        incoming = {m["target"]: m for m in services[SERVICES[role]].get("volumes", [])
                    if m.get("type") == "bind"}
        if set(previous) != set(incoming):
            raise RuntimeError("The migration must preserve every production bind mount")
        for target, mount in previous.items():
            replacement = incoming[target]
            if (mount["source"] != replacement["source"]
                    or bool(mount.get("read_only")) != bool(replacement.get("read_only"))):
                raise RuntimeError("A production bind mount or its write boundary changed")


def prepare(manifest: Path, backup: Path, docker_type=Docker):
    source = json.loads(manifest.read_text())
    root = Path(source["root"]).resolve(strict=True)
    backup = backup.absolute()
    if (source.get("schema") != 1 or root == Path("/") or backup.exists()
            or backup == root or root in backup.parents or backup in root.parents):
        raise RuntimeError("Use a new batch outside the production root")
    if set(source["images"]) != {"normal", "recovery", "agent", "relay", "pansou"}:
        raise RuntimeError("All five verified image IDs are required")
    with exclusive(root):
        backup.mkdir(parents=True, mode=0o700)
        atomic_write(backup / "nas_runtime_migration.py", Path(__file__).read_bytes())
        docker = docker_type(backup)
        old = {group: docker.render(source["old_projects"][group]) for group in GROUPS}
        final = docker.render(source["final"])
        images = source["images"]
        if any(not value.startswith("sha256:") or docker.image(value)["Id"] != value
               for value in images.values()):
            raise RuntimeError("Image inputs must be exact local image IDs")
        validate_final(final, images, docker, old, root)
        baseline = {}
        for group, roles in GROUPS.items():
            for role in roles:
                current = docker.inspect(NAMES[role])
                service_names = [key for key, service in old[group]["services"].items()
                                 if service.get("container_name") == NAMES[role]]
                if not current or not current["State"]["Running"] or len(service_names) != 1:
                    raise RuntimeError("Every old service must have one running baseline container")
                labels = current["Config"].get("Labels") or {}
                if (labels.get("com.docker.compose.project") != old[group].get("name")
                        or labels.get("com.docker.compose.service") != service_names[0]):
                    raise RuntimeError("Old container ownership differs from the supplied Compose")
                baseline[role] = {"image": current["Image"], "id": current["Id"],
                                  "service": service_names[0], "project": old[group]["name"]}
                old[group]["services"][service_names[0]]["image"] = (
                    "mediaauto" if role == "main" else current["Image"])
                old[group]["services"][service_names[0]]["pull_policy"] = "never"
        if baseline["main"]["image"] != images["normal"]:
            raise RuntimeError("Prepare must follow the verified compatible code release")
        for role in ("relay", "pansou"):
            if baseline[role]["image"] != images[role]:
                raise RuntimeError("This migration must not upgrade relay or PanSou")
        volume_paths = {}
        for role, name in VOLUMES.items():
            info = json.loads(docker.run(["docker", "volume", "inspect", name]))[0]
            volume_paths[role] = info["Mountpoint"]
            expected_target = "/data" if role == "agent" else "/app/data"
            mounted = docker.inspect(NAMES[role])["Mounts"]
            if not any(m.get("Name") == name and m.get("Destination") == expected_target
                       for m in mounted):
                raise RuntimeError("An external volume is not the running production volume")
        protected = set(source.get("protected_files", []))
        protected.update((str(root / "data/strm-sign.key"),
                          str(Path(volume_paths["agent"]) / "agent.json")))
        protected_hashes = {str(Path(p).resolve(strict=True)): digest(Path(p)) for p in protected}
        if any(backup == Path(p) or backup in Path(p).parents for p in protected_hashes):
            raise RuntimeError("Backup contains a production protection input")
        write_json(backup / "input.json", source)
        for service in old["agent"]["services"].values():
            if service.get("container_name") == NAMES["gateway"]:
                for mount in service.get("volumes", []):
                    source_path = Path(mount.get("source", "/nonexistent"))
                    if mount.get("type") == "bind" and source_path.is_file():
                        saved = backup / ("old-gateway-bind-" + str(len(list(backup.glob("old-gateway-bind-*")))))
                        atomic_write(saved, source_path.read_bytes())
                        mount["source"] = str(saved)
        for group, value in old.items():
            write_json(backup / ("old-" + group + ".json"), compose_snapshot(value))
        write_json(backup / "final.json", compose_snapshot(final))
        transition = json.loads(json.dumps(old["main"]))
        transition["name"] = "mediaauto"
        transition["services"]["pansou"] = final["services"]["pansou"]
        transition.setdefault("volumes", {}).update(final.get("volumes", {}))
        write_json(backup / "transition.json", compose_snapshot(transition))
        atomic_write(backup / "old-root-compose", (root / "docker-compose.yml").read_bytes())
        atomic_write(backup / "old-root-env", (root / ".env").read_bytes())
        # Freeze a fully resolved JSON Compose: no later env_file edits or
        # interpolation can change the reviewed runtime configuration.
        atomic_write(backup / "final-env", Path(source["final"]["env_file"]).read_bytes())
        report = Path(source["verification_report"])
        atomic_write(backup / "verification.json", report.read_bytes())
        frozen = {p.name: digest(p) for p in backup.iterdir()
                  if p.is_file() and p.name != "runtime.log"}
        control = {"root": str(root), "images": images, "baseline": baseline,
                   "volume_paths": volume_paths, "protected": protected_hashes,
                   "configuration_changes": configuration_changes(root, volume_paths),
                   "minimum_free_bytes": max(1, int(source.get("minimum_free_bytes", 2 * 1024**3))),
                   "frozen": frozen}
        write_json(backup / "control.json", control)
        write_json(backup / "state.json", {"phase": "prepared", "verified": False,
                   "created_at": time.time(), "data_rewound": False})
    return {"prepared": True, "batch": backup.name}


class Migration:
    def __init__(self, backup: Path, docker_type=Docker):
        self.backup = backup.resolve(strict=True)
        self.control = json.loads((self.backup / "control.json").read_text())
        self.root = Path(self.control["root"])
        self.docker = docker_type(self.backup)
        self.state_path = self.backup / "state.json"

    def state(self):
        return json.loads(self.state_path.read_text())

    def update(self, **values):
        state = self.state()
        state.update(values, updated_at=time.time(), data_rewound=False)
        write_json(self.state_path, state)

    def frozen(self, *, check_protected=True):
        for name, expected in self.control["frozen"].items():
            if digest(self.backup / name) != expected:
                raise RuntimeError("A frozen batch input changed")
        for path, expected in self.control["protected"].items() if check_protected else ():
            if digest(Path(path)) != expected:
                raise RuntimeError("A signing key, Agent identity or protected STRM changed")

    def baseline(self, *roles: str):
        for role in roles:
            current = self.owned(role)
            if (not current or current["Id"] != self.control["baseline"][role]["id"]
                    or not current["State"]["Running"]):
                raise RuntimeError("A baseline container changed; prepare a new batch")

    def live_config(self, stage: str):
        expected = {"old": ("old-root-compose", "old-root-env"),
                    "transition": ("transition.json", "old-root-env"),
                    "final": ("final.json", "final-env")}[stage]
        for live, saved in zip(("docker-compose.yml", ".env"), expected, strict=True):
            if (self.root / live).read_bytes() != (self.backup / saved).read_bytes():
                raise RuntimeError("Production configuration changed outside this batch")

    def install(self, stage: str):
        files = {"old": ("old-root-compose", "old-root-env"),
                 "transition": ("transition.json", "old-root-env"),
                 "final": ("final.json", "final-env")}[stage]
        for live, saved in zip(("docker-compose.yml", ".env"), files, strict=True):
            atomic_write(self.root / live, (self.backup / saved).read_bytes())

    def owned(self, role: str):
        current = self.docker.inspect(NAMES[role])
        if not current:
            return None
        baseline = self.control["baseline"][role]
        permitted = {baseline["image"]}
        if role == "main":
            permitted.update((self.control["images"]["normal"], self.control["images"]["recovery"]))
        elif role in self.control["images"]:
            permitted.add(self.control["images"][role])
        labels = current["Config"].get("Labels") or {}
        if (current["Image"] not in permitted
                or labels.get("com.docker.compose.project") not in {baseline["project"], "mediaauto"}
                or labels.get("com.docker.compose.service") not in {baseline["service"], SERVICES.get(role)}):
            raise RuntimeError("Refusing to stop an unexpected container occupying a planned name")
        return current

    def stop(self, *roles: str):
        for role in roles:
            if self.owned(role):
                self.docker.run(["docker", "stop", "--time", "30", NAMES[role]])

    def remove(self, *roles: str):
        for role in roles:
            if self.owned(role):
                self.docker.run(["docker", "rm", NAMES[role]])

    def up(self, *roles: str):
        self.docker.compose(self.root / "docker-compose.yml", "up", "-d", "--no-build",
                            "--pull", "never", "--no-deps", "--force-recreate",
                            *(SERVICES[role] for role in roles))

    def old_up(self, group: str, *roles: str):
        config = self.backup / ("old-" + group + ".json")
        project = self.control["baseline"][roles[0]]["project"]
        self.docker.run(["docker", "compose", "--project-name", project, "-f", str(config),
                         "up", "-d", "--no-build", "--pull", "never", "--no-deps",
                         "--force-recreate", *(self.control["baseline"][r]["service"] for r in roles)])

    def tag_main(self, image: str):
        self.docker.run(["docker", "image", "tag", image, "mediaauto"])

    def cold_backup(self, name: str, paths: dict[str, str]):
        destination = self.backup / name
        destination.mkdir(mode=0o700)
        for key, source in paths.items():
            shutil.copytree(Path(source), destination / key, symlinks=True)

    def idle(self):
        path = self.root / "data/mediaauto.sqlite"
        with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as conn:
            conn.execute("PRAGMA query_only=ON")
            conn.row_factory = sqlite3.Row
            pending = conn.execute("SELECT * FROM pipeline_task WHERE state NOT IN "
                                   "('completed','adopted','cancelled','failed','waiting_resource')").fetchall()
            fields = ("lease_until", "transfer_job_id", "cloud_file_id", "cloud_path", "pickcode",
                      "delivery_reservation_id", "delivery_intent_id", "delivery_receipt_id", "drivemby_gate_json")
            def quiet(row):
                item = dict(row)
                if (item.get("state") != "pending_search" or not all(f in item for f in fields)
                        or any(item[f] for f in fields)):
                    return False
                try:
                    following = datetime.fromisoformat(str(item.get("next_run_at") or ""))
                    return following.tzinfo is not None and following > datetime.now(timezone.utc) + timedelta(minutes=5)
                except ValueError:
                    return False
            jobs = conn.execute("SELECT COUNT(*) FROM job_run WHERE state IN "
                                "('running','queued','waiting_retry')").fetchone()[0]
            if jobs or any(not quiet(row) for row in pending):
                raise RuntimeError("In-flight tasks or jobs prevent a safe topology cutover")

    def wait(self, role: str, *, playback=True, expected_image=None):
        for _ in range(60):
            current = self.owned(role)
            if current and current["State"]["Running"]:
                if expected_image and current["Image"] != expected_image:
                    raise RuntimeError("The actual running image differs from this stage")
                health = current["State"].get("Health", {}).get("Status")
                if health in (None, "healthy"):
                    if role == "main":
                        code = "import urllib.request; urllib.request.urlopen('http://127.0.0.1:1158/readyz',timeout=3)"
                        if playback:
                            code += "; urllib.request.urlopen('http://127.0.0.1:8098/healthz',timeout=3)"
                        try:
                            self.docker.run(["docker", "exec", NAMES[role], "python", "-c", code])
                        except RuntimeError:
                            time.sleep(1)
                            continue
                    return
            time.sleep(1)
        raise RuntimeError("A service failed readiness; preserve the batch for recovery")

    def verify(self):
        self.frozen()
        self.live_config("old")
        self.baseline(*NAMES)
        if self.state().get("pansou_started"):
            raise RuntimeError("Cannot re-verify a batch after mutation; inspect status or recover")
        report = json.loads((self.backup / "verification.json").read_text())
        if (report.get("images") != self.control["images"]
                or not all(report.get(k) is True for k in
                           ("isolated_tests_passed", "recovery_probe_passed", "rollback_drill_passed"))):
            raise RuntimeError("Missing matching isolated/recovery/rollback evidence")
        if shutil.disk_usage(self.backup).free < self.control["minimum_free_bytes"]:
            raise RuntimeError("Insufficient backup disk space")
        images = set(self.control["images"].values()) | {v["image"] for v in self.control["baseline"].values()}
        for image in images:
            if self.docker.image(image)["Id"] != image:
                raise RuntimeError("A frozen image is no longer available locally")
        archive = self.backup / "runtime-images.tar"
        if not archive.exists():
            pending = archive.with_suffix(".tar.partial")
            self.docker.run(["docker", "image", "save", "-o", str(pending), *sorted(images)])
            pending.replace(archive)
        self.update(phase="verified", verified=True, image_archive_sha256=digest(archive))
        return {"verified": True}

    def switch(self, stage: str, acceptance: Path | None = None):
        self.frozen()
        state = self.state()
        if not state.get("verified") or state.get("recovered"):
            raise RuntimeError("Verify a fresh batch before switching")
        if stage == "activate":
            return self.activate(acceptance)
        if stage == "pansou":
            if state.get("pansou_started"):
                raise RuntimeError("PanSou switch already started; inspect or recover")
            self.live_config("old")
            self.baseline(*NAMES)
            self.update(phase="pansou_stopping", pansou_started=True)
            try:
                self.stop("autoheal", "pansou")
                self.cold_backup("pansou-cold", {"data": self.control["volume_paths"]["pansou"]})
                self.remove("pansou")
                self.install("transition")
                self.up("pansou")
                self.wait("pansou", expected_image=self.control["images"]["pansou"])
                self.update(phase="pansou_ready", pansou_ready=True)
            except BaseException:
                self.recover()
                raise
        elif stage == "playback":
            if not state.get("pansou_ready") or state.get("playback_started"):
                raise RuntimeError("Finish PanSou first; do not repeat a started playback switch")
            self.live_config("transition")
            self.baseline("main", "agent", "gateway", "relay")
            self.idle()
            self.update(phase="playback_stopping", playback_started=True)
            try:
                self.stop("main", "relay", "gateway", "agent")
                self.idle()
                self.cold_backup("playback-cold", {"main-data": str(self.root / "data"),
                                 "agent-data": self.control["volume_paths"]["agent"]})
                self.update(configuration_started=True)
                apply_configuration(self.control["configuration_changes"], final=True)
                self.remove("relay", "gateway", "agent")
                self.install("final")
                self.tag_main(self.control["images"]["recovery"])
                self.up("agent")
                self.up("relay")
                self.up("main")
                for role in ("agent", "relay", "main"):
                    self.wait(role, expected_image=self.control["images"]["recovery" if role == "main" else role])
                self.frozen()
                self.update(phase="playback_paused", playback_ready=True, playback_ready_at=time.time())
            except BaseException:
                self.recover()
                raise
        else:
            raise RuntimeError("Unknown stage")
        return self.status()

    def activate(self, report_path: Path | None):
        state = self.state()
        if not state.get("playback_ready") or state.get("activated") or not report_path:
            raise RuntimeError("A paused playback cutover and fresh acceptance report are required")
        self.live_config("final")
        report = json.loads(report_path.read_text())
        checks = ("identity_passed", "relay_ack_passed", "agent_direct_observation_passed",
                  "playback_entry_passed", "agent_self_check_passed", "ui_passed")
        if (report.get("batch") != self.backup.name or report.get("images") != self.control["images"]
                or not all(report.get(key) is True for key in checks)
                or not state["playback_ready_at"] <= report.get("checked_at", 0) <= time.time()):
            raise RuntimeError("Acceptance evidence does not match this paused runtime")
        atomic_write(self.backup / "activation-acceptance.json", report_path.read_bytes())
        self.update(phase="activating", activation_started=True)
        try:
            self.tag_main(self.control["images"]["normal"])
            self.up("main")
            self.wait("main", expected_image=self.control["images"]["normal"])
            self.update(phase="active", activated=True)
        except BaseException:
            self.tag_main(self.control["images"]["recovery"])
            self.up("main")
            self.wait("main", expected_image=self.control["images"]["recovery"])
            self.update(phase="playback_paused", activation_failed=True)
            raise
        return self.status()

    def recover(self):
        # A failed candidate may have damaged identity/evidence. Never overwrite
        # it, but do not let changed live data prevent restoring the old topology.
        self.frozen(check_protected=False)
        state = self.state()
        if not state.get("pansou_started") or state.get("recovered"):
            raise RuntimeError("No unfinished runtime switch to recover")
        self.update(phase="recovering")
        if state.get("playback_started"):
            self.stop("main", "relay", "agent", "gateway")
            self.remove("relay", "agent", "gateway")
            if state.get("configuration_started"):
                apply_configuration(self.control["configuration_changes"], final=False)
            self.install("transition")
            self.tag_main(self.control["images"]["recovery"])
            self.old_up("agent", "agent")
            self.old_up("agent", "relay", "gateway")
            # Transition is the P4 success configuration, not the P3 root file.
            self.up("main")
            for role in ("agent", "relay"):
                self.wait(role)
            self.wait("main", playback=False, expected_image=self.control["images"]["recovery"])
        else:
            self.stop("pansou")
            self.remove("pansou")
            self.install("old")
            self.old_up("pansou", "pansou", "autoheal")
            self.wait("pansou")
        self.update(phase="recovered", recovered=True)
        return self.status()

    def status(self):
        return {"batch": self.backup.name, **self.state(),
                "images": {role: (current or {}).get("Image")
                           for role in NAMES if (current := self.docker.inspect(NAMES[role]))}}


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("phase", choices=("prepare", "verify", "switch", "status", "recover"))
    parser.add_argument("--backup", required=True, type=Path)
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--stage", choices=("pansou", "playback", "activate"))
    parser.add_argument("--acceptance", type=Path)
    args = parser.parse_args()
    if args.phase == "prepare":
        if not args.manifest:
            parser.error("prepare requires --manifest")
        result = prepare(args.manifest, args.backup)
    else:
        migration = Migration(args.backup)
        with exclusive(migration.root):
            if args.phase == "switch":
                if not args.stage:
                    parser.error("switch requires --stage")
                result = migration.switch(args.stage, args.acceptance)
            else:
                result = getattr(migration, args.phase)()
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, OSError, ValueError, KeyError) as error:
        print("Runtime migration stopped: " + str(error), file=sys.stderr)
        raise SystemExit(1) from None
