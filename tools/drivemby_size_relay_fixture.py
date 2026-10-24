#!/usr/bin/env python3
"""Isolated fixture cloud for the official Agent. Only synthetic identities/files.

Uses the immutable publication layout and a
separate writable status directory. No real account, URL, or cloud call is used.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import fcntl
import gzip
import json
import os
from pathlib import Path
from typing import Any

import httpx

from app.contracts.strm import redirect_signature
from app.services.drivemby_size_relay import PolicySource, create_app, sha
from app.services.video_size_publication import SizePublicationStore


TOKEN = "offline-fixture-token-not-a-real-credential"
KEY = b"offline-fixture-signing-key-32bytes!"
MANAGED_DRIVE = "fixture-cloud"
UNMANAGED_DRIVE = "fixture-external-cloud"
MODES = ("directory",)


def stamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat()


def signed_raw(cloud: str, pickcode: str, drive: str) -> bytes:
    signature = redirect_signature(cloud, pickcode, drive, KEY)
    return (
        f"http://127.0.0.1:11580/redirect?path={cloud}&pickcode={pickcode}"
        f"&driveId={drive}&sig={signature}"
    ).encode()


def write_signed_file(media: Path, ref: str, drive: str, pickcode: str) -> dict[str, Any]:
    """Add one synthetic file for an incremental-scan fixture."""
    if not ref.endswith(".strm") or any(part in {"", ".", ".."} for part in ref.split("/")):
        raise ValueError("fixture_ref_invalid")
    target = media / ref
    target.parent.mkdir(parents=True, exist_ok=True)
    cloud = f"/FixtureIncremental/{pickcode}.mkv"
    raw = signed_raw(cloud, pickcode, drive)
    target.write_bytes(raw)
    mtime = int(datetime.now(timezone.utc).timestamp()) - 1
    os.utime(target, (mtime, mtime))
    return {
        "ref": ref,
        "name": target.name,
        "parentRef": ref.rsplit("/", 1)[0],
        "size": len(raw),
        "mtime": mtime,
        "isDir": False,
    }


def prepare(
    root: Path,
    extra_files: int = 0,
    protected_files: int = 4,
    *,
    mode: str = "directory",
    scan_interval: str = "15m0s",
) -> dict[str, Any]:
    if mode not in MODES:
        raise ValueError("fixture_mode_invalid")
    if not 0 <= extra_files <= 6000 or not 1 <= protected_files <= 6000:
        raise ValueError("fixture_file_limit")
    if not scan_interval or len(scan_interval) > 32:
        raise ValueError("fixture_scan_interval_invalid")
    root.mkdir(parents=True, exist_ok=True)
    media, agent = root / "media", root / "agent-data"
    media.mkdir()
    agent.mkdir()
    now = datetime.now(timezone.utc)
    mtime = int(now.timestamp()) - 10
    entries = []
    for i in range(protected_files):
        ref = f"电影/Fixture{i}/video.strm"
        file = media / ref
        file.parent.mkdir(parents=True)
        cloud, pickcode = f"/Fixture/{i}.mkv", f"fixture{i}"
        raw = signed_raw(cloud, pickcode, MANAGED_DRIVE)
        file.write_bytes(raw)
        os.utime(file, (mtime, mtime))
        entries.append(
            {
                "ref": ref,
                "strm_sha256": sha(raw),
                "cloud_identity_digest": sha((MANAGED_DRIVE + "\x00" + pickcode).encode()),
                "strm_size_bytes": len(raw),
                "video_size_bytes": 45_143_006_536 + i,
                "mtime": mtime,
            }
        )
    other = media / "电影/Other/other.strm"
    other.parent.mkdir(parents=True)
    other.write_text("http://127.0.0.1:1/never-played")
    if extra_files:
        bulk = media / "电影/zzbulk"
        bulk.mkdir()
        for i in range(extra_files):
            (bulk / f"fixture{i:05d}.strm").write_text("http://127.0.0.1:1/never-played")
    identity = {
        "agentId": "a" * 32,
        "token": TOKEN,
        "driveAccountId": "1234567",
        "fileSecret": "ZmFrZS1maWxlLXNlY3JldC1ub3QtcmVhbC0xMjM0NTY=",
        "email": "fixture@example.invalid",
    }
    config = {
        "version": 1,
        "drivembyUrl": "http://127.0.0.1:8099",
        "email": "fixture@example.invalid",
        "agentName": "Offline Size Fixture",
        "scanInterval": scan_interval,
        "mountModes": {},
        "hostFolders": [],
        "webdavSources": [],
        "disableAutoUpdate": True,
        "setupDone": True,
        "access": {"mode": "agent", "lines": []},
    }
    expires = now + timedelta(days=1)
    manifest = {
        "schema": 1,
        "enabled": True,
        "agent_id": identity["agentId"],
        "drive_account_id": str(identity["driveAccountId"]),
        "agent_token_sha256": sha(TOKEN.encode()),
        "observed_at": stamp(now),
        "expires_at": stamp(expires),
        "entries": entries,
    }
    for name, value in [
        ("agent-data/agent.json", identity),
        ("agent-data/config.json", config),
        ("manifest.json", manifest),
    ]:
        (root / name).write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
    (root / "key").write_bytes(KEY)
    publication = None
    evidence_dir, status_dir = root / "evidence", root / "status"
    evidence_dir.mkdir()
    status_dir.mkdir()
    times = {
        entry["ref"]: {"observed_at": stamp(now), "expires_at": stamp(expires)}
        for entry in entries
    }
    relay = {**manifest, "entry_times": times}
    evidence = {
        **relay,
        "complete": True,
        "scope": "full",
        "issues": [],
        "root": "/media",
        "root_id": "offline-fixture-root",
        "binding_version": 1,
        "job_id": "00000000-0000-0000-0000-000000000001",
        "account_context": {MANAGED_DRIVE: sha(b"offline-fixture-account-binding")},
    }
    store = SizePublicationStore(evidence_dir / "active.json")
    candidate = store.prepare(evidence, relay)
    store.activate(candidate, None, validate=lambda: None)
    publication = {
        "generation": candidate.generation,
        "bundle_sha256": candidate.bundle_sha256,
        "pointer_sha256": candidate.pointer_sha256,
    }
    metadata = {
        "fixture_prepared": True,
        "mode": mode,
        "protected_files": len(entries),
        "ordinary_files": 1 + extra_files,
        "publication": publication,
    }
    (root / "fixture.json").write_text(
        json.dumps(metadata, ensure_ascii=False, indent=2) + "\n"
    )
    print(json.dumps(metadata, ensure_ascii=False))
    return metadata


def exclusive_lock_blocked(path: Path) -> bool:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def build_fixture_app(
    root: Path,
    *,
    mode: str = "directory",
    media_root: Path = Path("/media"),
    result_dir: Path | None = None,
):
    """Build the relay and fake cloud so unit tests exercise the real ASGI path."""
    if mode not in MODES:
        raise ValueError("fixture_mode_invalid")
    source = PolicySource(root / "evidence", root / "status", media_root,
                          root / "agent-data/agent.json", root / "key")
    output = result_dir or root
    output.mkdir(parents=True, exist_ok=True)
    result: dict[str, Any] = {
        "fixture": True,
        "mode": mode,
        "requests": [],
        "relay_requests": [],
        "snapshot_committed": False,
        "publication_lock_checks": [],
    }
    snapshots = 0

    def save() -> None:
        tmp = output / "result.new"
        tmp.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
        tmp.replace(output / "result.json")

    def cloud(request: httpx.Request) -> httpx.Response:
        nonlocal snapshots
        assert request.url.host == "drivemby.com"
        raw = request.content
        if request.headers.get("content-encoding", "").strip().lower() == "gzip":
            raw = gzip.decompress(raw)
        body = json.loads(raw) if raw else {}
        path = request.url.path
        event: dict[str, Any] = {"path": path}
        response: dict[str, Any] = {"ok": True, "commands": []}
        if mode == "directory" and path.startswith("/agent/v1/snapshot/"):
            blocked = exclusive_lock_blocked(root / "evidence/.publish.lock")
            event["publication_exclusive_blocked"] = blocked
            result["publication_lock_checks"].append({"path": path, "blocked": blocked})
        if path == "/agent/v1/heartbeat":
            response["needSnapshot"] = snapshots == 0
        elif path == "/agent/v1/snapshot/begin":
            snapshots += 1
            response["epoch"] = snapshots
        elif path in {"/agent/v1/snapshot/batch", "/agent/v1/changes"}:
            nodes = body.get("items", body.get("upserts", []))
            event["nodes"] = [
                {"ref": n["ref"], "size": n.get("size"), "isDir": n.get("isDir")}
                for n in nodes
            ]
        elif path == "/agent/v1/snapshot/commit":
            result["snapshot_committed"] = True
            all_nodes = [
                n
                for previous in result["requests"]
                if previous["path"] == "/agent/v1/snapshot/batch"
                for n in previous.get("nodes", [])
            ]
            response.update(
                {
                    "nodeCount": len(all_nodes),
                    "videoCount": sum(not n["isDir"] for n in all_nodes),
                }
            )
        result["requests"].append(event)
        save()
        return httpx.Response(
            200,
            stream=httpx.ByteStream(json.dumps(response).encode()),
            headers={"Content-Type": "application/json"},
        )

    app = create_app(source, transport=httpx.MockTransport(cloud))

    @app.middleware("http")
    async def capture(request, call_next):
        response = await call_next(request)
        result["relay_requests"].append(
            {
                "path": request.url.path,
                "status": response.status_code,
                "header_names": sorted(request.headers.keys()),
                "content_encoding": request.headers.get("content-encoding", ""),
            }
        )
        save()
        return response

    save()
    return app, result


def serve(root: Path, *, mode: str = "directory", result_dir: Path | None = None) -> None:
    import uvicorn

    app, _ = build_fixture_app(root, mode=mode, result_dir=result_dir)
    uvicorn.run(app, host="127.0.0.1", port=8099, access_log=False, log_level="warning")


def main() -> None:
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["prepare", "serve", "add"])
    parser.add_argument("root", type=Path)
    parser.add_argument("--mode", choices=MODES, default="directory")
    parser.add_argument("--extra-files", type=int, default=0)
    parser.add_argument("--protected-files", type=int, default=4)
    parser.add_argument("--scan-interval", default="15m0s")
    parser.add_argument("--result-dir", type=Path)
    parser.add_argument("--ref")
    parser.add_argument("--drive-id")
    parser.add_argument("--pickcode")
    args = parser.parse_args()
    if args.command == "prepare":
        prepare(
            args.root,
            args.extra_files,
            args.protected_files,
            mode=args.mode,
            scan_interval=args.scan_interval,
        )
    elif args.command == "serve":
        serve(args.root, mode=args.mode, result_dir=args.result_dir)
    else:
        if not all(
            isinstance(value, str) and value for value in (args.ref, args.drive_id, args.pickcode)
        ):
            parser.error("add requires --ref, --drive-id and --pickcode")
        node = write_signed_file(args.root / "media", args.ref, args.drive_id, args.pickcode)
        print(json.dumps(node, ensure_ascii=False))


if __name__ == "__main__":
    main()
