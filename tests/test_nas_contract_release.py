"""A compatible hold and source freeze include the current contract and schema."""

import hashlib
import json

import pytest

from tools.nas_release import source_hashes, validate_image_role
from tools.nas_release_probe import assert_runtime_files


def test_contract_artifacts_and_build_inputs_are_part_of_source_freeze(tmp_path):
    for relative in ("contracts/api.openapi.json", "CLAUDE.md", "pyproject.toml", "tools/export_api_contracts.py"):
        path = tmp_path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("original")
    before = source_hashes(tmp_path)
    assert set(before) == {"contracts/api.openapi.json", "CLAUDE.md", "pyproject.toml", "tools/export_api_contracts.py"}
    (tmp_path / "contracts/api.openapi.json").write_text("changed")
    assert source_hashes(tmp_path) != before


def test_compatible_hold_cannot_use_older_code_even_if_it_can_open_database(tmp_path):
    root = tmp_path / "app-root"
    (root / "app/migrations").mkdir(parents=True)
    (root / "WebFrontend/dist").mkdir(parents=True)
    migration = root / "app/migrations/v87_local_mutations.py"
    migration.write_text("understands pending local operations")
    frontend = root / "WebFrontend/dist/index.html"
    frontend.write_text("current UI")
    manifest = tmp_path / "runtime-files.json"
    manifest.write_text(json.dumps({
        "app/migrations/v87_local_mutations.py": hashlib.sha256(migration.read_bytes()).hexdigest(),
        "WebFrontend/dist/index.html": hashlib.sha256(frontend.read_bytes()).hexdigest(),
    }))
    assert_runtime_files(root, manifest)
    migration.unlink()
    with pytest.raises(AssertionError, match="运行文件"):
        assert_runtime_files(root, manifest)


@pytest.mark.parametrize("missing", ["MEDIAAUTO_ASSET_DELIVERY_HOLD", "MEDIAAUTO_PLAYER_SUBSCRIPTIONS_HOLD", "MEDIAAUTO_DISABLE_WORKER"])
def test_recovery_requires_all_builtin_pauses_before_any_probe_override(missing):
    values = {"MEDIAAUTO_ASSET_DELIVERY_HOLD": "true", "MEDIAAUTO_PLAYER_SUBSCRIPTIONS_HOLD": "true", "MEDIAAUTO_DISABLE_WORKER": "true"}
    validate_image_role({"Config": {"Env": [f"{key}={value}" for key, value in values.items()]}}, hold=True)
    values.pop(missing)
    with pytest.raises(RuntimeError, match=missing):
        validate_image_role({"Config": {"Env": [f"{key}={value}" for key, value in values.items()]}}, hold=True)


@pytest.mark.parametrize("flag", ["MEDIAAUTO_ASSET_DELIVERY_HOLD", "MEDIAAUTO_PLAYER_SUBSCRIPTIONS_HOLD", "MEDIAAUTO_DISABLE_WORKER"])
def test_normal_candidate_does_not_inherit_a_recovery_pause(flag):
    validate_image_role({"Config": {"Env": [f"{flag}=false"]}}, hold=False)
    with pytest.raises(RuntimeError, match=flag):
        validate_image_role({"Config": {"Env": [f"{flag}=true"]}}, hold=False)
