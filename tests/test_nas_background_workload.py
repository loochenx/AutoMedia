"""Synthetic performance entrypoint refuses unmarked data and external routes."""

import pytest

from tools import nas_background_workload as workload


def test_performance_fixture_refuses_production_and_external_network(monkeypatch):
    monkeypatch.delenv("MEDIAAUTO_SYNTHETIC_PERFORMANCE", raising=False)
    with pytest.raises(RuntimeError, match="empty_marked_private_data_required"):
        workload.guard()
    monkeypatch.setenv("MEDIAAUTO_SYNTHETIC_PERFORMANCE", "network-none-private-data")
    monkeypatch.setenv("MEDIAAUTO_DATA_DIR", "/data")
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
    monkeypatch.setenv("MEDIAAUTO_SYNTHETIC_PERFORMANCE", "network-none-private-data")
    monkeypatch.setenv("MEDIAAUTO_DATA_DIR", "/data")
    monkeypatch.setattr(workload.Path, "is_file", lambda path: True)
    monkeypatch.setattr(
        workload.Path, "exists", lambda path: str(path).endswith("mediaauto.sqlite")
    )
    with pytest.raises(RuntimeError, match="empty_marked_private_data_required"):
        workload.guard()
