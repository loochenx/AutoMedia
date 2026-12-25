"""Compare fresh application starts from a verified release cold backup.

Only private snapshot containers are created/removed. Production companions are
sampled read-only. Host page caches are unchanged; this measures cold application
caches followed by warm requests, not a cold disk. Run after nas_release verify.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import time
import uuid
from datetime import datetime, timezone
from typing import Callable

if __package__:
    from . import nas_refactor_probe as probe
    from .nas_release import isolated_probe_env, validate_image_role
else:
    import nas_refactor_probe as probe
    from nas_release import isolated_probe_env, validate_image_role

LABEL = "automedia.performance.snapshot"
READY = ("import json,urllib.request; "
         "assert json.load(urllib.request.urlopen('http://127.0.0.1:1158/readyz',timeout=2))['ready']")


def write_json(path: Path, value: dict) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
    temporary.replace(path)


def snapshot_sha256(root: Path) -> str:
    """Hash file contents and relative link targets without following links."""
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        if path.is_symlink():
            item = [relative, "symlink", os.readlink(path)]
        elif path.is_file():
            content = hashlib.sha256()
            with path.open("rb") as source:
                for chunk in iter(lambda: source.read(1024 * 1024), b""):
                    content.update(chunk)
            item = [relative, "file", path.stat().st_size, content.hexdigest()]
        elif path.is_dir():
            item = [relative, "directory"]
        else:
            raise ValueError("snapshot_contains_special_file")
        digest.update(json.dumps(item, ensure_ascii=False).encode())
        digest.update(b"\n")
    return digest.hexdigest()


def validate_backup(backup: Path, media: Path) -> tuple[Path, Path]:
    control = json.loads((backup / "release.json").read_text())
    state = json.loads((backup / "state.json").read_text())
    if not state.get("verified") or state.get("switch_started"):
        raise ValueError("verified_pre_cutover_backup_required")
    source = backup / "data"
    if source.is_symlink() or not (source / "automedia.sqlite").is_file():
        raise ValueError("cold_database_snapshot_required")
    production = Path(control["root"]).resolve()
    if source.resolve().is_relative_to(production):
        raise ValueError("production_data_cannot_be_probe_snapshot")
    environment = backup / "source/.env"
    if environment.is_symlink() or not environment.is_file():
        raise ValueError("frozen_environment_required")
    if not (backup / "nas_offline_boot.py").is_file() or not media.is_dir():
        raise ValueError("fixture_and_media_directory_required")
    for path in (backup, source, environment, media):
        if any(value in str(path) for value in (",", "\n", "\r")):
            raise ValueError("docker_bind_path_invalid")
    return source, environment


def safe_error_code(exc: BaseException) -> str:
    value = str(exc)
    return value if value and len(value) <= 100 and all(char.islower() or char.isdigit() or char == "_" for char in value) else type(exc).__name__


def ratio(candidate: int | float, previous: int | float) -> float | None:
    return candidate / previous if previous > 0 else None


def compare_runs(runs: list[dict], *, threshold: float = 1.05) -> dict:
    """Each pair has independent application starts on the same input bytes."""
    pairs = []
    identity_valid = True
    evidence_valid = True
    for number in (1, 2):
        pair = {item["role"]: item["measurement"] for item in runs if item["pair"] == number}
        if set(pair) != {"old", "candidate"}:
            raise ValueError("two_complete_pairs_required")
        old, new = pair["old"], pair["candidate"]
        if any(len(value["rounds"]) != 2 for value in (old, new)):
            raise ValueError("cold_and_warm_rounds_required")
        identity_valid &= old["counts"] == new["counts"] and old["signingKeySha256"] == new["signingKeySha256"]
        evidence_valid &= all(value["counterValid"] and not value["restartedDuringProbe"]
                              and all(row["protocolErrors"] == 0 for row in value["rounds"])
                              for value in (old, new))
        rounds = []
        for previous, current in zip(old["rounds"], new["rounds"], strict=True):
            paths = {path: {"firstRequestRatio": ratio(current["paths"][path]["first_ms"], previous["paths"][path]["first_ms"]),
                            "p95Ratio": ratio(current["paths"][path]["p95_ms"], previous["paths"][path]["p95_ms"])}
                     for path in probe.PATHS}
            rounds.append({"cacheState": current["cacheState"], "paths": paths,
                           "rssRatio": ratio(current["rssAfterBytes"], previous["rssAfterBytes"]),
                           "cpuRatio": ratio(current["cpuSeconds"], previous["cpuSeconds"])})
        pairs.append({"pair": number, "rounds": rounds})
    companion_generations = [
        {service["name"]: tuple(service.get(field) for field in ("image", "pid", "startedAt", "restartCount"))
         for service in item["measurement"]["services"]
         if service["name"] != item["measurement"]["mainContainer"]}
        for item in runs
    ]
    companions_unchanged = all(value == companion_generations[0] for value in companion_generations)
    evidence_valid &= companions_unchanged
    regressions = []
    for index in range(len(pairs[0]["rounds"])):
        for path in probe.PATHS:
            values = [pair["rounds"][index]["paths"][path]["p95Ratio"] for pair in pairs]
            if all(value is not None and value > threshold for value in values):
                regressions.append({"metric": "p95", "path": path, "round": index + 1, "ratios": values})
        values = [pair["rounds"][index]["rssRatio"] for pair in pairs]
        if all(value is not None and value > threshold for value in values):
            regressions.append({"metric": "rss", "round": index + 1, "ratios": values})
    return {"pairs": pairs, "thresholdRatio": threshold, "identityPreserved": identity_valid,
            "counterAndProtocolEvidenceValid": evidence_valid, "companionServicesUnchanged": companions_unchanged,
            "consecutivePairRegressions": regressions,
            "passed": identity_valid and evidence_valid and not regressions}


class ColdComparison:
    def __init__(self, args: argparse.Namespace, *, run: Callable = subprocess.run,
                 measure: Callable = probe.measure, sleep: Callable = time.sleep):
        self.args, self.run, self.measure, self.sleep = args, run, measure, sleep
        self.backup = args.release_backup.resolve()
        self.media = args.media_root.resolve()
        self.token = uuid.uuid4().hex[:12]
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        self.evidence = self.backup / f"cold-performance-{stamp}-{self.token}"
        self.containers: list[str] = []

    def docker(self, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
        return self.run(["docker", *args], check=True, capture_output=True, text=True, **({"env": env} if env else {}))

    def cleanup(self, name: str) -> None:
        try:
            info = json.loads(self.docker("inspect", name).stdout)[0]
        except subprocess.CalledProcessError:
            return
        if (info["Config"].get("Labels") or {}).get(LABEL) != self.token:
            raise RuntimeError("refusing_to_remove_container_without_ownership_label")
        self.docker("rm", "--force", name)

    def sample(self, role: str, pair: int, image: str, source: Path, environment: Path,
               source_sha: str, companions: list[str]) -> dict:
        directory = self.evidence / f"{role}-{pair}"
        directory.mkdir(mode=0o700)
        private = directory / "data"
        shutil.copytree(source, private, symlinks=True)
        if snapshot_sha256(private) != source_sha:
            raise RuntimeError("private_snapshot_copy_mismatch")
        name = f"automedia-cold-{self.token}-{role}-{pair}"
        self.containers.append(name)
        try:
            self.docker("run", "--detach", "--name", name, "--label", f"{LABEL}={self.token}",
                        "--network", "none", "--read-only", "--no-healthcheck", "--restart", "no",
                        "--cap-drop", "ALL", "--security-opt", "no-new-privileges:true",
                        "--tmpfs", "/tmp:rw,nosuid,nodev,size=512m", "--env-file", str(environment),
                        "--env", "AUTOMEDIA_DISABLE_WORKER=true", "--env", "AUTOMEDIA_DATA_DIR=/data",
                        "--env", "PYTHONPATH=/app", "--env", "AUTOMEDIA_ADMIN_USERNAME", "--env", "AUTOMEDIA_ADMIN_PASSWORD",
                        "--env", "AUTOMEDIA_PROBE_COPY=" + private.relative_to(self.backup).as_posix(),
                        "--env", "AUTOMEDIA_COOKIE_SECURE=false",  # strictly network-none loopback
                        "--mount", f"type=bind,source={private},target=/data",
                        "--mount", f"type=bind,source={self.media},target=/media,readonly",
                        "--mount", f"type=bind,source={self.backup},target=/release,readonly",
                        "--entrypoint", "python", image, "/release/nas_offline_boot.py", env=isolated_probe_env())
            ready = False
            for _ in range(45):
                try:
                    self.docker("exec", name, "python", "-c", READY)
                    ready = True
                    break
                except subprocess.CalledProcessError:
                    self.sleep(1)
            if not ready:
                raise RuntimeError("private_container_not_ready")
            measurement = self.measure(argparse.Namespace(
                main_container=name, services=",".join([name, *companions]), cache_state="cold",
                warmup_requests=1, rounds=2, requests_per_path=self.args.requests_per_path,
                sleep_ms=self.args.sleep_ms,
            ))
            result = {"role": role, "pair": pair, "image": image, "container": name,
                      "privateData": str(private), "inputSnapshotSha256": source_sha,
                      "measurement": measurement}
            write_json(directory / "result.json", result)
            return result
        finally:
            try:
                logs = self.docker("logs", name)
                (directory / "container.log").write_text(logs.stdout + logs.stderr)
            except subprocess.CalledProcessError:
                pass
            self.cleanup(name)

    def execute(self) -> dict:
        source, environment = validate_backup(self.backup, self.media)
        companions = self.args.companion_services.split(",") if self.args.companion_services else []
        for name in companions:
            probe.validate_names(name, [name])
        if len(companions) != len(set(companions)):
            raise ValueError("companion_names_must_be_unique")
        infos = json.loads(self.docker("image", "inspect", self.args.old_image, self.args.candidate_image).stdout)
        if len(infos) != 2:
            raise RuntimeError("two_images_required")
        for info in infos:
            validate_image_role(info, hold=False)
        images = {role: value["Id"] for role, value in zip(("old", "candidate"), infos, strict=True)}
        self.evidence.mkdir(mode=0o700)
        source_sha = snapshot_sha256(source)
        marker = {"kind": "automedia-private-cold-comparison-v1", "token": self.token,
                  "releaseBackup": str(self.backup), "sourceData": str(source),
                  "sourceSnapshotSha256": source_sha, "images": images, "companions": companions,
                  "systemCacheAction": "unchanged", "status": "running"}
        write_json(self.evidence / "comparison.json", marker)
        runs: list[dict] = []
        try:
            for pair, roles in ((1, ("old", "candidate")), (2, ("candidate", "old"))):
                for role in roles:
                    runs.append(self.sample(role, pair, images[role], source, environment, source_sha, companions))
            unchanged = snapshot_sha256(source) == source_sha
            comparison = compare_runs(runs)
            result = {**marker, "status": "completed", "runs": runs, "comparison": comparison,
                      "sourceSnapshotUnchanged": unchanged,
                      "metricScope": "isolated main plus unchanged companion process counters" if companions else "isolated main only",
                      "passed": comparison["passed"] and unchanged, "evidenceDirectory": str(self.evidence)}
            write_json(self.evidence / "comparison.json", result)
            return result
        except BaseException as exc:
            write_json(self.evidence / "comparison.json", {**marker, "status": "failed",
                       "errorType": type(exc).__name__, "errorCode": safe_error_code(exc), "completedRuns": len(runs)})
            raise
        finally:
            for name in self.containers:
                self.cleanup(name)


def main() -> None:
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release-backup", type=Path, required=True)
    parser.add_argument("--old-image", required=True)
    parser.add_argument("--candidate-image", required=True)
    parser.add_argument("--media-root", type=Path, required=True)
    parser.add_argument("--companion-services", default=",".join(probe.SERVICES[1:]))
    parser.add_argument("--requests-per-path", type=probe.bounded_int(1, 1000), default=50)
    parser.add_argument("--sleep-ms", type=probe.bounded_int(0, 1000), default=10)
    args = parser.parse_args()
    try:
        result = ColdComparison(args).execute()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        parser.exit(1, "cold_comparison_failed: " + safe_error_code(exc) + "\n")
    print(json.dumps(result, indent=2))
    if not result["passed"]:
        parser.exit(1, "cold_comparison_gate_failed\n")


if __name__ == "__main__":
    main()
