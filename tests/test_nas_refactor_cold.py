"""Isolated performance probes preserve the frozen snapshot and own resources."""

import argparse
import copy
import json
from pathlib import Path
import subprocess

import pytest

from tools.nas_refactor_cold import ColdComparison, LABEL, compare_runs, snapshot_sha256, validate_backup
from tools.nas_refactor_probe import PATHS


def inputs(tmp_path):
    live = tmp_path / "live"
    live.mkdir()
    backup = tmp_path / "backup"
    (backup / "data").mkdir(parents=True)
    (backup / "data/automedia.sqlite").write_bytes(b"cold database bytes")
    (backup / "data/strm-sign.key").write_bytes(b"original-signing-key")
    (backup / "source").mkdir()
    (backup / "source/.env").write_text("AUTOMEDIA_ADMIN_PASSWORD=fixture-only\n")
    (backup / "nas_offline_boot.py").write_text("# fixture")
    (backup / "release.json").write_text(json.dumps({"root": str(live)}))
    (backup / "state.json").write_text(json.dumps({"verified": True, "switch_started": False}))
    media = tmp_path / "media"
    media.mkdir()
    return argparse.Namespace(release_backup=backup, media_root=media, old_image="old", candidate_image="candidate",
                              companion_services="", requests_per_path=3, sleep_ms=0)


def metrics(name, image, latency=10.0, rss=100):
    return {"mainContainer": name, "counterValid": True, "restartedDuringProbe": False,
            "counts": {"subscription": 3, "pipeline_task": 4}, "signingKeySha256": "original",
            "services": [{"name": name, "image": image}],
            "rounds": [{"cacheState": cache, "protocolErrors": 0, "cpuSeconds": 1.0, "rssAfterBytes": rss,
                        "paths": {path: {"first_ms": latency * 2, "p95_ms": latency} for path in PATHS}}
                       for cache in ("cold_start_then_warming", "warm")]}


class DockerFixture:
    def __init__(self):
        self.calls = []
        self.containers = {}
        self.removed = []

    def run(self, command, **kwargs):
        self.calls.append(command)
        args = command[1:]
        if args[:2] == ["image", "inspect"]:
            result = [{"Id": "sha256:" + image, "Config": {"Env": []}} for image in args[2:]]
            return subprocess.CompletedProcess(command, 0, json.dumps(result), "")
        if args[0] == "run":
            name = args[args.index("--name") + 1]
            mounts = [args[index + 1] for index, value in enumerate(args) if value == "--mount"]
            private = next(value.split("source=", 1)[1].split(",target=", 1)[0] for value in mounts if "target=/data" in value)
            token = args[args.index("--label") + 1].split("=", 1)[1]
            self.containers[name] = {"Config": {"Labels": {LABEL: token}}, "private": Path(private), "Image": args[-2]}
        elif args[0] == "inspect":
            if args[1] not in self.containers:
                raise subprocess.CalledProcessError(1, command)
            return subprocess.CompletedProcess(command, 0, json.dumps([self.containers[args[1]]], default=str), "")
        elif args[0] == "rm":
            name = args[-1]
            self.removed.append(name)
            self.containers.pop(name)
        return subprocess.CompletedProcess(command, 0, "", "")


def test_four_fresh_alternating_starts_use_exact_same_input_and_safe_mounts(tmp_path):
    args = inputs(tmp_path)
    fixture = DockerFixture()
    original = snapshot_sha256(args.release_backup / "data")
    measured = []

    def measure(settings):
        assert settings.cache_state == "cold" and settings.rounds == 2
        assert settings.services == settings.main_container
        state = fixture.containers[settings.main_container]
        private = state["private"]
        assert snapshot_sha256(private) == original
        assert not (private / "probe-touched").exists()
        (private / "probe-touched").write_text("only this private run")
        image = state["Image"]
        measured.append(image)
        return metrics(settings.main_container, image, latency=10.2 if image.endswith("candidate") else 10.0)

    result = ColdComparison(args, run=fixture.run, measure=measure).execute()
    assert result["passed"] and result["sourceSnapshotUnchanged"]
    assert measured == ["sha256:old", "sha256:candidate", "sha256:candidate", "sha256:old"]
    assert len(fixture.removed) == 4 and not fixture.containers
    assert len({item["privateData"] for item in result["runs"]}) == 4
    assert all((Path(item["privateData"]) / "probe-touched").exists() for item in result["runs"])
    assert snapshot_sha256(args.release_backup / "data") == original
    for command in fixture.calls:
        if command[1] == "run":
            assert command[command.index("--network") + 1] == "none"
            assert "--read-only" in command and "--no-healthcheck" in command
            mounts = [command[index + 1] for index, value in enumerate(command) if value == "--mount"]
            assert any("target=/media,readonly" in value for value in mounts)
            assert any("target=/release,readonly" in value for value in mounts)
            assert "AUTOMEDIA_DISABLE_WORKER=true" in command
            assert "AUTOMEDIA_COOKIE_SECURE=false" in command
            assert "AUTOMEDIA_ADMIN_USERNAME" in command and "AUTOMEDIA_ADMIN_PASSWORD" in command
            assert any(item.startswith("AUTOMEDIA_PROBE_COPY=cold-performance-") for item in command)
        if command[1] == "rm":
            assert "-v" not in command and "--volumes" not in command
            assert command[-1].startswith("automedia-cold-")
    assert result["systemCacheAction"] == "unchanged"


def test_failure_preserves_private_evidence_and_cleans_only_owned_container(tmp_path):
    args = inputs(tmp_path)
    fixture = DockerFixture()

    def fail(settings):
        raise RuntimeError("probe_inner_http_503")

    comparison = ColdComparison(args, run=fixture.run, measure=fail)
    with pytest.raises(RuntimeError, match="probe_inner_http_503"):
        comparison.execute()
    evidence = json.loads((comparison.evidence / "comparison.json").read_text())
    assert evidence["status"] == "failed" and evidence["errorCode"] == "probe_inner_http_503"
    assert len(fixture.removed) == 1 and not fixture.containers
    assert (comparison.evidence / "old-1/data/automedia.sqlite").read_bytes() == b"cold database bytes"
    assert (args.release_backup / "data/automedia.sqlite").read_bytes() == b"cold database bytes"


def test_cleanup_refuses_a_container_without_this_probe_ownership_label(tmp_path):
    args = inputs(tmp_path)
    fixture = DockerFixture()
    fixture.containers["automedia"] = {"Config": {"Labels": {LABEL: "somebody-else"}}}
    comparison = ColdComparison(args, run=fixture.run)
    with pytest.raises(RuntimeError, match="ownership_label"):
        comparison.cleanup("automedia")
    assert not fixture.removed and "automedia" in fixture.containers


@pytest.mark.parametrize("state", [{"verified": False}, {"verified": True, "switch_started": True}])
def test_unverified_or_post_cutover_snapshot_cannot_be_used(tmp_path, state):
    args = inputs(tmp_path)
    (args.release_backup / "state.json").write_text(json.dumps(state))
    with pytest.raises(ValueError, match="verified_pre_cutover"):
        validate_backup(args.release_backup, args.media_root)


def test_p95_and_rss_require_regression_in_both_independent_pairs():
    runs = [{"role": role, "pair": pair, "measurement": metrics(role, role)}
            for pair in (1, 2) for role in ("old", "candidate")]
    one = next(row for row in runs if row["role"] == "candidate" and row["pair"] == 1)
    one["measurement"] = metrics("new", "new", latency=20.0, rss=200)
    assert compare_runs(runs)["passed"]
    both = copy.deepcopy(runs)
    next(row for row in both if row["role"] == "candidate" and row["pair"] == 2)["measurement"] = metrics("new", "new", latency=20.0, rss=200)
    result = compare_runs(both)
    assert not result["passed"]
    assert {row["metric"] for row in result["consecutivePairRegressions"]} == {"p95", "rss"}


def test_counts_protocol_and_cpu_counter_failures_cannot_pass_performance_gate():
    original = [{"role": role, "pair": pair, "measurement": metrics(role, role)}
                for pair in (1, 2) for role in ("old", "candidate")]
    for mutation in ("identity", "protocol", "counter", "restart"):
        runs = copy.deepcopy(original)
        target = runs[1]["measurement"]
        if mutation == "identity":
            target["counts"]["pipeline_task"] += 1
        elif mutation == "protocol":
            target["rounds"][0]["protocolErrors"] = 1
        elif mutation == "counter":
            target["counterValid"] = False
        else:
            target["restartedDuringProbe"] = True
        assert not compare_runs(runs)["passed"], mutation


def test_companion_restart_between_individual_probes_invalidates_comparison():
    runs = [{"role": role, "pair": pair, "measurement": metrics(role, role)}
            for pair in (1, 2) for role in ("old", "candidate")]
    for item in runs:
        item["measurement"]["services"].append({"name": "agent", "image": "fixed", "pid": 100, "restartCount": 0})
    runs[-1]["measurement"]["services"][-1]["pid"] = 200
    result = compare_runs(runs)
    assert not result["passed"] and not result["companionServicesUnchanged"]
