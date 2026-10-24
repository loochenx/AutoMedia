"""Run the frozen migration with access to root-owned Docker volumes.

The SSH account already controls Docker. This disposable, network-isolated
administration container adds no service, host network privilege or host PID
namespace. Only explicitly named project/configuration/data paths are mounted.
"""

import argparse
import json
from pathlib import Path
import re
import shutil
import subprocess


VOLUMES = ("mediaauto-drivemby-test_drivemby_agent_data", "pansou_pansou-data")


def command(image, root, batch, candidate, media, arguments, *, docker_binary, volume_paths):
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
        raise ValueError("Use a verified local image ID")
    if not arguments or arguments[0] not in {"prepare", "verify", "switch", "status", "recover"}:
        raise ValueError("A migration phase is required")
    try:
        backup = Path(arguments[arguments.index("--backup") + 1])
    except (ValueError, IndexError):
        raise ValueError("An explicit batch backup is required") from None
    if not backup.is_absolute() or ".." in backup.parts or not backup.is_relative_to(batch):
        raise ValueError("Migration backup must be inside this administration batch")
    controller = (candidate / "tools/nas_runtime_migration.py" if arguments[0] == "prepare"
                  else backup / "nas_runtime_migration.py")
    mounts = [(root, False), (batch, False), (candidate, True),
              (root.parent / "drivemby-agent", True), (root.parent / "pansou", True),
              (media, True), *((Path(value), index != 0) for index, value in enumerate(volume_paths)),
              (Path(docker_binary), True),
              (Path("/usr/libexec/docker/cli-plugins/docker-compose"), True),
              (Path("/var/run/docker.sock"), False)]
    target_overrides = {str(docker_binary): "/usr/local/bin/docker",
                        "/usr/libexec/docker/cli-plugins/docker-compose":
                        "/usr/local/lib/docker/cli-plugins/docker-compose"}
    result = [str(docker_binary), "run", "--rm", "--name", "mediaauto-runtime-admin-" + batch.name,
              "--network", "none", "--read-only", "--user", "0:0", "--cap-drop", "ALL",
              "--cap-add", "DAC_OVERRIDE", "--cap-add", "CHOWN",
              "--security-opt", "no-new-privileges:true",
              "--tmpfs", "/tmp:rw,nosuid,nodev,size=64m", "--tmpfs", "/data:rw,size=1m"]
    for source, readonly in mounts:
        if not source.is_absolute() or source == Path("/") or "," in str(source):
            raise ValueError("An unsafe administration mount was requested")
        target = target_overrides.get(str(source), str(source))
        mount = "type=bind,source=" + str(source) + ",target=" + target
        result += ["--mount", mount + (",readonly" if readonly else "")]
    return result + ["--entrypoint", "python", image, str(controller), *arguments]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--helper-image", required=True)
    parser.add_argument("--production-root", type=Path, default=Path("/vol1/1000/Docker/mediaauto"))
    parser.add_argument("--batch-root", type=Path, required=True)
    parser.add_argument("--candidate-root", type=Path, required=True)
    parser.add_argument("--media-root", type=Path, default=Path("/vol1/1000/Media"))
    parser.add_argument("migration_args", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    arguments = args.migration_args
    if arguments[:1] == ["--"]:
        arguments = arguments[1:]
    root, batch, candidate, media = (p.resolve(strict=True) for p in
                                   (args.production_root, args.batch_root, args.candidate_root, args.media_root))
    if root in batch.parents or batch in root.parents or candidate == root or candidate == batch:
        raise RuntimeError("Administration inputs must have independent roots")
    docker = shutil.which("docker")
    if not docker:
        raise RuntimeError("Docker CLI is unavailable")
    info = json.loads(subprocess.check_output([docker, "volume", "inspect", *VOLUMES]))
    by_name = {value["Name"]: value["Mountpoint"] for value in info}
    paths = [by_name[name] for name in VOLUMES]
    subprocess.run(command(args.helper_image, root, batch, candidate, media, arguments,
                           docker_binary=docker, volume_paths=paths), check=True)


if __name__ == "__main__":
    main()
