"""Contract export stays offline; transport models preserve actual wire semantics."""

import json
from pathlib import Path
import socket
import subprocess
import sys

from pydantic import ValidationError
import pytest

from app.contracts.api_responses import JobSummary, LocalChanges, SubscriptionListItem, TaskResponse
from tools.export_api_contracts import ROOT, contract_schema, rendered_schema


def test_offline_schema_matches_artifact_without_runtime_or_credentials(monkeypatch, tmp_path):
    from app.db import Database

    def forbidden(*args, **kwargs):
        raise AssertionError("Contract export accessed runtime state")

    monkeypatch.setattr(Database, "initialize", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    empty_data = tmp_path / "must-remain-absent"
    monkeypatch.setenv("MEDIAAUTO_DATA_DIR", str(empty_data))
    schema = contract_schema()
    assert not empty_data.exists()
    assert schema["paths"]["/api/v1/jobs/{job_id}"]["get"]["responses"]["200"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/JobDetail",
    }
    assert json.loads((ROOT / "contracts/api.openapi.json").read_text()) == schema
    assert rendered_schema() == rendered_schema()


def test_contract_export_process_does_not_import_main_or_initialize_paths(tmp_path):
    script = "from tools.export_api_contracts import contract_schema; import sys; contract_schema(); assert 'app.main' not in sys.modules"
    result = subprocess.run([sys.executable, "-c", script], cwd=ROOT, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_transport_preserves_omitted_null_historical_fields_and_numeric_enabled():
    payload = {
        "id": "sub", "title": "Example", "tmdbId": 1, "kind": "tv", "enabled": 1,
        "createdAt": "2026-10-20T00:00:00Z", "taskCount": 0, "activeTaskCount": 0,
        "posterURL": None, "historicalField": "unchanged",
    }
    model = SubscriptionListItem.model_validate(payload)
    result = model.model_dump(mode="json", exclude_unset=True)
    assert result == payload
    assert type(result["enabled"]) is int
    assert "archivedAt" not in result
    assert result["posterURL"] is None


def test_task_and_job_states_are_distinct_and_unknown_states_rejected():
    schema = contract_schema()["components"]["schemas"]
    assert set(schema["TaskState"]["enum"]) >= {"pending_delivery", "awaiting_delivery", "completed", "adopted"}
    job = {
        "id": "job:one", "module": "system", "kind": "asset_inventory_scan", "title": "Scan",
        "source": "manual", "state": "succeeded", "createdAt": "now", "updatedAt": "now",
        "canRetry": False, "canCancel": False, "cancelRequested": False,
    }
    assert JobSummary.model_validate(job).state == "succeeded"
    with pytest.raises(ValidationError):
        JobSummary.model_validate({**job, "state": "generating_strm"})
    with pytest.raises(ValidationError):
        TaskResponse.model_validate({"id": "task", "state": "succeeded"})


def test_local_conflicts_are_bounded_and_typed():
    conflict = {"id": "m", "relativePath": "movie.strm", "operation": "write", "errorCode": "file_changed", "updatedAt": "now"}
    assert LocalChanges.model_validate({"pendingCount": 1, "recentConflicts": [conflict]}).pendingCount == 1
    with pytest.raises(ValidationError):
        LocalChanges.model_validate({"pendingCount": -1, "recentConflicts": []})
    with pytest.raises(ValidationError):
        LocalChanges.model_validate({"pendingCount": 0, "recentConflicts": [conflict] * 21})


def test_generated_client_is_checked_by_the_shared_gate():
    gate = (ROOT / "tools/check.sh").read_text()
    assert 'tools/export_api_contracts.py --check' in gate
    assert 'run contracts:check' in gate
    package = json.loads((ROOT / "WebFrontend/package.json").read_text())
    assert package["devDependencies"]["openapi-typescript"] == "7.13.0"
    assert "--check" in package["scripts"]["contracts:check"]
    assert "--default-non-nullable false" in package["scripts"]["contracts:generate"]
    assert Path(ROOT / "WebFrontend/src/generated/api.ts").is_file()
