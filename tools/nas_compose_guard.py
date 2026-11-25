"""Check a code release against the live topology, then freeze its exact bytes.

The NAS may use a resolved JSON Compose with private values while the repository
keeps a parameterized YAML template. Rendering both from the production project
directory compares their runtime meaning without ever printing those values.
"""
from __future__ import annotations

import argparse
import copy
import json
import os
from pathlib import Path
import subprocess
import sys


def render(compose: Path, root: Path) -> dict:
    command = ["docker", "compose", "--project-name", "mediaauto",
               "--project-directory", str(root), "--env-file", str(root / ".env"),
               "-f", str(compose), "config", "--format", "json"]
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    if result.returncode:
        # Compose diagnostics can include interpolated private values.
        raise RuntimeError("Compose validation failed; no deployment files changed")
    try:
        value = json.loads(result.stdout)
    except (TypeError, ValueError):
        raise RuntimeError("Compose returned invalid configuration") from None
    if not isinstance(value, dict) or not isinstance(value.get("services"), dict):
        raise RuntimeError("Compose returned invalid configuration")
    return value


def effective_config(config: dict) -> dict:
    """An omitted variable and the service's built-in default have identical meaning."""
    config = copy.deepcopy(config)
    defaults = {
        "mediaauto": {"MEDIAAUTO_ADMIN_USERNAME": "automedia", "MEDIAAUTO_BRIDGE_IP": "172.17.0.1"},
        "drivemby-size-relay": {"DRIVEMBY_AGENT_LAN_IP": "192.168.0.4", "DRIVEMBY_AGENT_BRIDGE_IP": "172.17.0.1"},
        "update-controller": {
            "MEDIAAUTO_INSTALL_ROOT": "/vol1/1000/Docker/mediaauto",
            "MEDIAAUTO_UPDATE_ROOT": "/vol1/1000/Docker/mediaauto-updates",
            "MEDIAAUTO_MEDIA_ROOT": "/vol1/1000/Media",
        },
    }
    for name, values in defaults.items():
        service = config["services"].get(name)
        if service is None:
            continue
        env = service.get("environment", {})
        for key, value in values.items():
            if env.get(key) == value:
                del env[key]
        if not env:
            service.pop("environment", None)
    return config


def freeze(root: Path, staging: Path) -> None:
    root, staging = root.resolve(strict=True), staging.resolve(strict=True)
    if root == staging or root in staging.parents or staging in root.parents:
        raise RuntimeError("Production and staging directories must be independent")
    from compose_file import recover
    recover(root)
    live, candidate = (base / "docker-compose.yml" for base in (root, staging))
    for path in (live, candidate, root / ".env"):
        if path.is_symlink() or not path.is_file():
            raise RuntimeError("Compose and environment inputs must be regular files")
    frozen = live.read_bytes()
    if effective_config(render(live, root)) != effective_config(render(candidate, root)):
        raise RuntimeError("Compose runtime configuration differs; use a separate topology migration")
    if live.read_bytes() != frozen:
        raise RuntimeError("Production Compose changed during validation")
    temporary = candidate.with_name(candidate.name + ".code-release-new")
    created = False
    try:
        with temporary.open("xb") as stream:
            created = True
            os.chmod(temporary, 0o600)
            stream.write(frozen)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(candidate)
    finally:
        if created:
            temporary.unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--staging", type=Path, required=True)
    args = parser.parse_args()
    freeze(args.root, args.staging)
    print("Compose runtime configuration matches; live deployment bytes frozen")


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError) as error:
        print("Code release stopped: " + str(error), file=sys.stderr)
        raise SystemExit(1) from None
