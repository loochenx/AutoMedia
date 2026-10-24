"""Linux counter parsing and fixed-workload accounting without Docker/NAS access."""
from __future__ import annotations

import argparse
import io
import json

import pytest

from tools import nas_refactor_probe as probe


def test_proc_stat_uses_field_positions_after_the_last_comm_parenthesis():
    fields = ["S"] + ["0"] * 21
    fields[11:15] = ["100", "20", "30", "4"]
    fields[19] = "987654"
    assert probe.proc_stat("123 (python worker ) special) " + " ".join(fields)) == {
        "startTicks": 987654, "cpuTicks": 154,
    }


def test_proc_status_extracts_namespace_pid_and_actual_resident_bytes():
    assert probe.proc_status("Name:\tpython\nVmRSS:\t4096 kB\nNSpid:\t10040\t23\n") == (4194304, 23)
    assert probe.proc_status("Name:\tfinished\n") == (0, None)


def test_cpu_delta_preserves_reaped_child_work_and_validates_pid_reuse():
    before = {"main": {"cpuTicks": 120, "rssBytes": 4096, "processes": {
        10: {"startTicks": 1}, 11: {"startTicks": 2},
    }}}
    # Child CPU transfers into the parent's waited-child counters on reap.
    after = {"main": {"cpuTicks": 150, "rssBytes": 3000, "processes": {10: {"startTicks": 1}}}}
    result = probe.workload_delta(before, after, 100)
    assert result["cpuSeconds"] == .3
    assert result["counterValid"] is True
    after["main"]["processes"][10]["startTicks"] = 3
    assert probe.workload_delta(before, after, 100)["counterValid"] is False
    after["main"]["cpuTicks"] = 100
    assert probe.workload_delta(before, after, 100)["counterValid"] is False


@pytest.mark.parametrize("main,names", [("main", ["main", "main"]), ("main", ["agent"]), ("--privileged", ["--privileged"])])
def test_container_arguments_cannot_omit_cpu_owner_or_inject_options(main, names):
    with pytest.raises(ValueError):
        probe.validate_names(main, names)


def test_measure_selects_requested_container_and_excludes_probe_process(monkeypatch):
    names = ["candidate", "agent", "relay", "pansou"]
    infos = [{"Name": "/" + name, "Image": "sha256:fixed", "State": {"Pid": index + 1, "StartedAt": "fresh"},
              "RestartCount": 0, "Config": {"Labels": {}}, "Mounts": []}
             for index, name in enumerate(names)]
    monkeypatch.setattr(probe.subprocess, "check_output", lambda args: json.dumps(infos).encode())
    monkeypatch.setattr(probe.os, "sysconf", lambda key: 100)
    event_lines = [
        {"event": "ready", "pid": 25},
        *({"event": "round", "number": n,
           "paths": {path: {"count": 2, "p95_ms": 3} for path in probe.PATHS},
           "rawLatencyMs": {path: [2.0, 3.0] for path in probe.PATHS},
           "protocolErrors": 0} for n in (1, 2)),
        {"event": "facts", "counts": {"subscription": 1}, "signingKeySha256": "digest"},
    ]

    class Input(io.StringIO):
        def close(self):
            pass

    class Process:
        def __init__(self, command, **kwargs):
            assert command[:5] == ["docker", "exec", "-i", "candidate", "python"]
            self.stdin = Input()
            self.stdout = io.StringIO("\n".join(json.dumps(event) for event in event_lines))
            self.finished = False

        def wait(self, timeout=None):
            self.finished = True
            return 0

        def poll(self):
            return 0 if self.finished else None

        def kill(self):
            raise AssertionError("successful probe must not kill the exec process")

    monkeypatch.setattr(probe.subprocess, "Popen", Process)
    samples = 0

    def snapshot(services, *, excluded=None):
        nonlocal samples
        samples += 1
        assert services == names
        if samples == 1:
            assert excluded is None
        else:
            assert excluded == (1234, 500)
        return {name: {"cpuTicks": samples * 10, "rssBytes": 2000, "processes": (
            {1234: {"startTicks": 500, "namespacePid": 25}} if name == "candidate" and samples == 1
            else {10: {"startTicks": 1}}
        )} for name in names}

    monkeypatch.setattr(probe, "sample_services", snapshot)
    args = argparse.Namespace(main_container="candidate", services=",".join(names), cache_state="cold",
                              rounds=2, requests_per_path=2, sleep_ms=0, warmup_requests=1)
    result = probe.measure(args)
    assert result["counterValid"] is True
    assert result["cpuSeconds"] == .8
    assert result["workload"]["warmupRequestsPerPath"] == 0
    assert [r["cacheState"] for r in result["rounds"]] == ["cold_start_then_warming", "warm"]
    assert result["workload"]["systemCacheAction"] == "unchanged"
    assert all(row["rawLatencyMs"] == {path: [2.0, 3.0] for path in probe.PATHS}
               for row in result["rounds"])


@pytest.mark.parametrize('count,expected', [(50, 48), (200, 190)])
def test_raw_latencies_retain_input_order_and_exact_nearest_rank_p95(count, expected):
    # Reverse order and a high observation make sorting/trimming the raw output visible.
    values = list(reversed(range(1, count + 1)))
    event = {'paths': {'/sample': {'count': count, 'p95_ms': expected}},
             'rawLatencyMs': {'/sample': values}}
    raw = probe.validate_latencies(event, ('/sample',), count)
    assert raw == {'/sample': values}
    assert raw['/sample'] is not values
    assert len(raw['/sample']) == count and max(raw['/sample']) == count


def test_zero_and_extreme_valid_latencies_are_not_filtered_or_rounded():
    values = [0.0, 0.000001, 2.123456789123, 10_000.0]
    event = {'paths': {'/sample': {'count': 4, 'p95_ms': 10_000.0}},
             'rawLatencyMs': {'/sample': values}}
    assert probe.validate_latencies(event, ('/sample',), 4)['/sample'] == values


@pytest.mark.parametrize('bad', [float('nan'), float('inf'), -float('inf'), -0.001, True, '3', None, 10 ** 1000])
def test_non_finite_negative_or_non_numeric_raw_latency_is_rejected(bad):
    event = {'paths': {'/sample': {'count': 2, 'p95_ms': 3.0}},
             'rawLatencyMs': {'/sample': [1.0, bad]}}
    with pytest.raises(RuntimeError, match='probe_latency_sample_invalid'):
        probe.validate_latencies(event, ('/sample',), 2)


@pytest.mark.parametrize('change,code', [
    ('raw_missing', 'raw_missing'), ('raw_path_missing', 'paths_invalid'),
    ('raw_extra_path', 'paths_invalid'), ('summary_path_missing', 'paths_invalid'),
    ('raw_count', 'count_invalid'), ('summary_count', 'count_invalid'),
    ('boolean_count', 'count_invalid'), ('p95', 'p95_mismatch'),
])
def test_raw_counts_paths_and_reported_p95_must_match(change, code):
    event = {'paths': {'/sample': {'count': 4, 'p95_ms': 9.0}},
             'rawLatencyMs': {'/sample': [1.0, 9.0, 2.0, 3.0]}}
    if change == 'raw_missing':
        del event['rawLatencyMs']
    elif change == 'raw_path_missing':
        event['rawLatencyMs'].clear()
    elif change == 'raw_extra_path':
        event['rawLatencyMs']['/extra'] = [1.0] * 4
    elif change == 'summary_path_missing':
        event['paths'].clear()
    elif change == 'raw_count':
        event['rawLatencyMs']['/sample'].pop()
    elif change == 'summary_count':
        event['paths']['/sample']['count'] = 3
    elif change == 'boolean_count':
        event['paths']['/sample']['count'] = True
    else:
        event['paths']['/sample']['p95_ms'] = 3.0
    with pytest.raises(RuntimeError, match='probe_latency_' + code):
        probe.validate_latencies(event, ('/sample',), 4)
