#!/usr/bin/env python3
"""Run the directory-mode fixture with the official Agent in an offline namespace.

This is an opt-in validation tool. It accepts explicit local image names, creates
only synthetic files below ``--work-dir``, publishes no ports, and removes only
containers carrying its unique fixture label.
"""

from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid
from typing import Any, Callable


MANAGED_REF = "电影/ManagedIncremental/video.strm"
UNMANAGED_REF = "外部/OrdinaryIncremental/video.strm"


def run(arguments: list[str]) -> str:
    return subprocess.check_output(arguments, stderr=subprocess.STDOUT).decode().strip()


def read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text())


def wait_until(deadline: float, condition: Callable[[], bool], error: str) -> None:
    while time.monotonic() < deadline:
        try:
            if condition():
                return
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            pass
        time.sleep(0.25)
    raise RuntimeError(error)


def health(server: str) -> dict[str, Any]:
    code = (
        "import json,urllib.request;"
        "print(json.dumps(json.load(urllib.request.urlopen("
        "'http://127.0.0.1:8099/healthz',timeout=10))))"
    )
    return json.loads(run(["docker", "exec", server, "python", "-c", code]))


def add_file(
    relay_image: str,
    fixture_code: Path,
    fixture_root: Path,
    *,
    ref: str,
    drive_id: str,
    pickcode: str,
) -> dict[str, Any]:
    output = run(
        [
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            "--entrypoint",
            "python",
            "-e",
            "PYTHONPATH=/app",
            "-v",
            f"{fixture_code}:/fixture-code.py:ro",
            "-v",
            f"{fixture_root}:/fixture",
            relay_image,
            "/fixture-code.py",
            "add",
            "/fixture",
            "--ref",
            ref,
            "--drive-id",
            drive_id,
            "--pickcode",
            pickcode,
        ]
    )
    return json.loads(output)


def revision_fields(value: dict[str, Any]) -> dict[str, Any]:
    return {
        key: value.get(key)
        for key in ("generation", "bundle_sha256", "pointer_sha256")
    }


def file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def evaluate(
    fixture_root: Path,
    relay_result: dict[str, Any],
    *,
    agent_state: dict[str, Any],
    server_inspect: dict[str, Any],
    agent_inspect: dict[str, Any],
    blocked_change_seen: bool,
) -> dict[str, Any]:
    manifest = read_json(fixture_root / "manifest.json")
    metadata = read_json(fixture_root / "fixture.json")
    loaded = read_json(fixture_root / "status/loaded.json")
    capability = read_json(fixture_root / "status/capability.json")
    events = relay_result["requests"]
    snapshot_nodes = [
        node
        for event in events
        if event["path"] == "/agent/v1/snapshot/batch"
        for node in event.get("nodes", [])
    ]
    expected = {entry["ref"]: entry["video_size_bytes"] for entry in manifest["entries"]}
    observed = {node["ref"]: node["size"] for node in snapshot_nodes if node["ref"] in expected}
    other = next(
        (node for node in snapshot_nodes if node["ref"] == "电影/Other/other.strm"), None
    )
    cloud_nodes = [node for event in events for node in event.get("nodes", [])]
    unmanaged = next((node for node in cloud_nodes if node["ref"] == UNMANAGED_REF), None)
    managed_forwarded = any(node["ref"] == MANAGED_REF for node in cloud_nodes)
    publication = metadata["publication"]
    pointer_path = fixture_root / "evidence/active.json"
    pointer = read_json(pointer_path)
    bundle_path = fixture_root / "evidence/generations" / f"{publication['generation']}.json"
    lock_checks = relay_result.get("publication_lock_checks", [])
    snapshot_paths = {
        "/agent/v1/snapshot/begin",
        "/agent/v1/snapshot/batch",
        "/agent/v1/snapshot/commit",
    }
    root_mount: dict[str, Any] = next(
        (mount for mount in server_inspect.get("Mounts", []) if mount.get("Destination") == "/fixture"),
        {},
    )
    status_mount: dict[str, Any] = next(
        (
            mount
            for mount in server_inspect.get("Mounts", [])
            if mount.get("Destination") == "/fixture/status"
        ),
        {},
    )
    ack_times_valid = all(
        isinstance(value.get("validated_at"), str)
        and datetime.fromisoformat(value["validated_at"]).tzinfo is not None
        for value in (loaded, capability)
    )
    report = {
        "production_agent_changed": False,
        "production_cloud_writes": 0,
        "production_sync_requested": False,
        "mode": relay_result.get("mode"),
        "snapshot_committed": relay_result.get("snapshot_committed") is True,
        "snapshot_batch_count": sum(
            event["path"] == "/agent/v1/snapshot/batch" for event in events
        ),
        "fixture_agent_snapshot_at": agent_state.get("lastSnapshotAt", 0),
        "protected_sizes_correct": observed == expected,
        "ordinary_snapshot_size_unchanged": bool(
            other
            and other["size"]
            == (fixture_root / "media/电影/Other/other.strm").stat().st_size
        ),
        "ordinary_incremental_forwarded": bool(
            unmanaged
            and unmanaged["size"] == (fixture_root / "media" / UNMANAGED_REF).stat().st_size
        ),
        "managed_unknown_blocked": blocked_change_seen and not managed_forwarded,
        "loaded_ack_matches_generation": (
            revision_fields(loaded) == revision_fields(publication)
            and loaded.get("ready") is True
            and loaded.get("scope_count") == len(expected)
        ),
        "active_pointer_matches_generation": (
            pointer.get("generation") == publication["generation"]
            and pointer.get("bundle_sha256") == publication["bundle_sha256"]
            and file_sha256(pointer_path) == publication["pointer_sha256"]
        ),
        "immutable_bundle_matches_generation": (
            bundle_path.is_file() and file_sha256(bundle_path) == publication["bundle_sha256"]
        ),
        "capability_matches_generation": (
            revision_fields(capability) == revision_fields(publication)
            and capability.get("mode") == "directory"
            and capability.get("identity_verified") is True
            and capability.get("scope_count") == len(expected)
        ),
        "ack_timestamps_valid": ack_times_valid,
        "publication_lock_held_for_snapshot": (
            bool(lock_checks)
            and snapshot_paths <= {check.get("path") for check in lock_checks}
            and all(check.get("blocked") is True for check in lock_checks)
        ),
        "server_network_mode": server_inspect["HostConfig"]["NetworkMode"],
        "agent_network_mode": agent_inspect["HostConfig"]["NetworkMode"],
        "published_ports": server_inspect["HostConfig"].get("PortBindings"),
        "evidence_mount_read_only": root_mount.get("RW") is False,
        "status_mount_writable": status_mount.get("RW") is True,
        "fixture_node_count": len(snapshot_nodes),
    }
    report["passed"] = all(
        [
            report["mode"] == "directory",
            report["snapshot_committed"],
            report["snapshot_batch_count"] >= 2,
            report["fixture_agent_snapshot_at"] > 0,
            report["protected_sizes_correct"],
            report["ordinary_snapshot_size_unchanged"],
            report["ordinary_incremental_forwarded"],
            report["managed_unknown_blocked"],
            report["loaded_ack_matches_generation"],
            report["capability_matches_generation"],
            report["active_pointer_matches_generation"],
            report["immutable_bundle_matches_generation"],
            report["ack_timestamps_valid"],
            report["publication_lock_held_for_snapshot"],
            report["server_network_mode"] == "none",
            str(report["agent_network_mode"]).startswith("container:"),
            not report["published_ports"],
            report["evidence_mount_read_only"],
            report["status_mount_writable"],
        ]
    )
    return report


def execute(args: argparse.Namespace) -> dict[str, Any]:
    work_dir = args.work_dir.absolute()
    fixture_code = args.fixture_code.absolute()
    if not work_dir.is_dir() or not fixture_code.is_file():
        raise RuntimeError("fixture_input_missing")
    fixture_root = work_dir / "directory-fixture"
    if fixture_root.exists():
        raise RuntimeError("fixture_root_already_exists")
    run_id = uuid.uuid4().hex[:12]
    server = f"mediaauto-size-relay-fixture-{run_id}"
    agent = f"mediaauto-size-agent-fixture-{run_id}"
    label_key = "org.mediaauto.size-directory-fixture"
    label = f"{label_key}={run_id}"
    for image in (args.relay_image, args.agent_image):
        run(["docker", "image", "inspect", image])
    common = [
        "--label",
        label,
        "--entrypoint",
        "python",
        "-e",
        "PYTHONPATH=/app",
        "-v",
        f"{fixture_code}:/fixture-code.py:ro",
    ]
    run(
        [
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            *common,
            "-v",
            f"{work_dir}:/work",
            args.relay_image,
            "/fixture-code.py",
            "prepare",
            "/work/directory-fixture",
            "--mode",
            "directory",
            "--protected-files",
            str(args.protected_files),
            "--scan-interval",
            args.scan_interval,
        ]
    )
    results_dir = fixture_root / "results"
    results_dir.mkdir(mode=0o700)
    created: list[str] = []
    report: dict[str, Any] = {"passed": False}
    failure = ""
    try:
        run(
            [
                "docker",
                "run",
                "-d",
                "--name",
                server,
                "--network",
                "none",
                "--read-only",
                "--tmpfs",
                "/tmp:size=8m",
                *common,
                "-v",
                f"{fixture_root}:/fixture:ro",
                "-v",
                f"{fixture_root / 'status'}:/fixture/status:rw",
                "-v",
                f"{results_dir}:/results:rw",
                "-v",
                f"{fixture_root / 'media'}:/media:ro",
                args.relay_image,
                "/fixture-code.py",
                "serve",
                "/fixture",
                "--mode",
                "directory",
                "--result-dir",
                "/results",
            ]
        )
        created.append(server)
        deadline = time.monotonic() + args.timeout
        wait_until(deadline, lambda: (results_dir / "result.json").exists(), "relay_not_ready")
        ready = health(server)
        if ready.get("ready") is not True:
            raise RuntimeError("relay_health_failed")
        run(
            [
                "docker",
                "run",
                "-d",
                "--name",
                agent,
                "--network",
                "container:" + server,
                "--label",
                label,
                "-e",
                "DRIVEMBY_URL=http://127.0.0.1:8099",
                "-v",
                f"{fixture_root / 'agent-data'}:/data",
                "-v",
                f"{fixture_root / 'media'}:/media:ro",
                args.agent_image,
            ]
        )
        created.append(agent)

        def snapshot_done() -> bool:
            result = read_json(results_dir / "result.json")
            state = read_json(fixture_root / "agent-data/state.json")
            return result.get("snapshot_committed") is True and state.get("lastSnapshotAt", 0) > 0

        wait_until(deadline, snapshot_done, "official_agent_snapshot_timeout")
        add_file(
            args.relay_image,
            fixture_code,
            fixture_root,
            ref=UNMANAGED_REF,
            drive_id="fixture-external-cloud",
            pickcode="ordinary-incremental",
        )

        def unmanaged_seen() -> bool:
            current = read_json(results_dir / "result.json")
            return any(
                node.get("ref") == UNMANAGED_REF
                for event in current["requests"]
                if event["path"] == "/agent/v1/changes"
                for node in event.get("nodes", [])
            )

        wait_until(deadline, unmanaged_seen, "ordinary_incremental_timeout")
        before = sum(
            request["path"] == "/agent/v1/changes" and request["status"] == 409
            for request in read_json(results_dir / "result.json")["relay_requests"]
        )
        add_file(
            args.relay_image,
            fixture_code,
            fixture_root,
            ref=MANAGED_REF,
            drive_id="fixture-cloud",
            pickcode="managed-incremental",
        )

        def managed_blocked() -> bool:
            current = read_json(results_dir / "result.json")
            after = sum(
                request["path"] == "/agent/v1/changes" and request["status"] == 409
                for request in current["relay_requests"]
            )
            return after > before

        wait_until(deadline, managed_blocked, "managed_incremental_not_blocked")
        relay_result = read_json(results_dir / "result.json")
        state = read_json(fixture_root / "agent-data/state.json")
        inspected = json.loads(run(["docker", "inspect", server, agent]))
        report = evaluate(
            fixture_root,
            relay_result,
            agent_state=state,
            server_inspect=inspected[0],
            agent_inspect=inspected[1],
            blocked_change_seen=True,
        )
        report["official_agent_image"] = args.agent_image
        report["relay_image"] = args.relay_image
    except Exception as exc:
        failure = str(exc) or type(exc).__name__
        report["failure"] = failure
    finally:
        for name in reversed(created):
            inspected = json.loads(run(["docker", "inspect", name]))[0]
            if inspected["Config"]["Labels"].get(label_key) != run_id:
                raise RuntimeError("fixture_container_label_mismatch")
            run(["docker", "rm", "-f", name])
        report["fixture_containers_removed"] = True
        (work_dir / "isolated-directory-result.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n"
        )
    if failure:
        raise RuntimeError(failure)
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-dir", required=True, type=Path)
    parser.add_argument("--relay-image", required=True)
    parser.add_argument("--agent-image", required=True)
    parser.add_argument(
        "--fixture-code", type=Path, default=Path(__file__).with_name("drivemby_size_relay_fixture.py")
    )
    parser.add_argument("--protected-files", type=int, default=5002)
    parser.add_argument("--scan-interval", default="1m0s")
    parser.add_argument("--timeout", type=float, default=240)
    args = parser.parse_args()
    if not 5001 <= args.protected_files <= 6000:
        parser.error("--protected-files must be between 5001 and 6000")
    if not 10 <= args.timeout <= 600:
        parser.error("--timeout must be between 10 and 600 seconds")
    os.umask(0o077)
    try:
        report = execute(args)
    except (RuntimeError, subprocess.CalledProcessError) as exc:
        print(json.dumps({"passed": False, "error": str(exc)}, ensure_ascii=False))
        raise SystemExit(1) from None
    print(json.dumps(report, ensure_ascii=False))
    if not report["passed"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
