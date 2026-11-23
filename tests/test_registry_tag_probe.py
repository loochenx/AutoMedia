import os
from pathlib import Path
import subprocess

import pytest


@pytest.mark.parametrize(("diagnostic", "expected"), [
    ("", "true"),
    ("ERROR: ghcr.io/example/image:tag: not found", "false"),
    ("ERROR: manifest unknown", "false"),
    ("ERROR: ghcr.io/example/image:tag: unauthorized", None),
    ("ERROR: lookup ghcr.io: host not found", None),
    ("ERROR: failed to fetch manifest: 503 Service Unavailable", None),
])
def test_registry_tag_probe_fails_closed(tmp_path, diagnostic, expected):
    docker = tmp_path / "docker"
    docker.write_text('#!/bin/sh\n[ -z "$DIAGNOSTIC" ] && exit 0\necho "$DIAGNOSTIC" >&2\nexit 1\n')
    docker.chmod(0o700)
    probe = Path(__file__).resolve().parents[1] / "tools/registry_tag_exists.sh"
    result = subprocess.run([probe, "ghcr.io/example/image:tag"], text=True, capture_output=True,
                            env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "DIAGNOSTIC": diagnostic})
    assert (result.returncode == 0) == (expected is not None)
    assert result.stdout.strip() == (expected or "")
