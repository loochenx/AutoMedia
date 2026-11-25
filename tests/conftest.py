import os
import tempfile
from pathlib import Path

import pytest


TEST_DATA_DIR = tempfile.mkdtemp(prefix="mediaauto-tests-")
os.environ["MEDIAAUTO_DATA_DIR"] = TEST_DATA_DIR
os.environ["MEDIAAUTO_ADMIN_USERNAME"] = "automedia"
os.environ["MEDIAAUTO_ADMIN_PASSWORD"] = "correct-horse-battery-staple"
os.environ["MEDIAAUTO_COOKIE_SECURE"] = "false"
os.environ["MEDIAAUTO_DISABLE_WORKER"] = "true"

# Explicit installation bootstrap for signing-only unit tests.
from app.services.strm import initialize_signing_key  # noqa: E402
initialize_signing_key()


@pytest.fixture(autouse=True)
def restore_paths_and_signing_cache():
    """Legacy fixture helpers assign paths directly; never leak them to a test."""
    from app.config import AppPaths
    from app.services.strm import reset_signing_key_cache

    paths = {name: value for name, value in vars(AppPaths).items() if isinstance(value, Path)}
    reset_signing_key_cache()
    yield
    for name, value in paths.items():
        setattr(AppPaths, name, value)
    reset_signing_key_cache()
