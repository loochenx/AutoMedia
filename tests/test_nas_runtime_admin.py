import importlib.util
from pathlib import Path

import pytest


SPEC = importlib.util.spec_from_file_location("nas_runtime_admin",
    Path(__file__).parents[1] / "tools/nas_runtime_admin.py")
module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(module)


def build(phase="prepare", *, backup="/backups/batch/runtime", image="sha256:" + "1" * 64):
    return module.command(image, Path("/project/mediaauto"), Path("/backups/batch"),
                          Path("/candidate"), Path("/media"), [phase, "--backup", backup],
                          docker_binary="/usr/bin/docker", volume_paths=["/volumes/agent", "/volumes/pan"])


def test_admin_has_no_host_network_privilege_and_mounts_volumes_readonly():
    argv = build()
    assert argv[argv.index("--network") + 1] == "none"
    assert "--privileged" not in argv and "NET_ADMIN" not in argv
    assert argv[argv.index("--cap-add") + 1] == "DAC_OVERRIDE"
    assert {argv[i + 1] for i, value in enumerate(argv) if value == "--cap-add"} == {"DAC_OVERRIDE", "CHOWN"}
    assert "--pid" not in argv
    # Only Agent's three managed config fields need writes; identity stays protected.
    assert "type=bind,source=/volumes/agent,target=/volumes/agent" in argv
    assert "type=bind,source=/volumes/pan,target=/volumes/pan,readonly" in argv
    assert "/candidate/tools/nas_runtime_migration.py" in argv
    assert "/backups/batch/runtime/nas_runtime_migration.py" in build("recover")


@pytest.mark.parametrize("backup", ["/project/mediaauto", "/elsewhere", "../other", "/backups/batch/../other"])
def test_batch_escape_is_rejected(backup):
    with pytest.raises(ValueError):
        build(backup=backup)


def test_floating_image_is_not_an_administration_runtime():
    with pytest.raises(ValueError):
        build(image="mediaauto")
