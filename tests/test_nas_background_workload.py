"""Synthetic performance entrypoint refuses unmarked data and external routes."""

import pytest

from tools import nas_background_workload as workload


def test_performance_fixture_refuses_production_and_external_network(monkeypatch):
    monkeypatch.delenv("AUTOMEDIA_SYNTHETIC_PERFORMANCE", raising=False)
    with pytest.raises(RuntimeError, match="empty_marked_private_data_required"):
        workload.guard()
    monkeypatch.setenv("AUTOMEDIA_SYNTHETIC_PERFORMANCE", "network-none-private-data")
    monkeypatch.setenv("AUTOMEDIA_DATA_DIR", "/data")
    monkeypatch.setattr(
        workload.Path, "is_file", lambda path: str(path).endswith(".performance-fixture")
    )
    monkeypatch.setattr(workload.Path, "exists", lambda path: False)
    monkeypatch.setattr(workload.Path, "read_text", lambda path: "Iface Destination\neth0 00000000")
    with pytest.raises(RuntimeError, match="network_none_required"):
        workload.guard()
    monkeypatch.setattr(workload.Path, "read_text", lambda path: "Iface Destination\n")
    workload.guard()


def test_performance_fixture_refuses_any_existing_database(monkeypatch):
    monkeypatch.setenv("AUTOMEDIA_SYNTHETIC_PERFORMANCE", "network-none-private-data")
    monkeypatch.setenv("AUTOMEDIA_DATA_DIR", "/data")
    monkeypatch.setattr(workload.Path, "is_file", lambda path: True)
    monkeypatch.setattr(
        workload.Path, "exists", lambda path: str(path).endswith("automedia.sqlite")
    )
    with pytest.raises(RuntimeError, match="empty_marked_private_data_required"):
        workload.guard()


def test_synthetic_uuid_sequence_is_repeatable_and_remains_version_four(monkeypatch):
    import uuid
    original = uuid.uuid4
    # The replacement lives only in a guarded, disposable fixture process.
    # Restore the module attribute even if an assertion fails in this test.
    monkeypatch.setattr(uuid, 'uuid4', original)
    workload.deterministic_fixture_ids()
    first = [uuid.uuid4() for _ in range(100)]
    workload.deterministic_fixture_ids()
    second = [uuid.uuid4() for _ in range(100)]
    assert first == second and len(set(first)) == 100
    assert all(value.version == 4 for value in first)
    assert first != sorted(first)
