"""Build a small, deterministic application payload and its runtime compatibility record."""
import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

LIMIT = 64 * 1024 * 1024
DIGEST = re.compile(r"[0-9a-f]{64}")
REVISION = re.compile(r"[0-9a-f]{40}")
BASE_FILES = {
    "Dockerfile", ".dockerignore", "compose.yaml", "requirements.txt",
    "app/db.py", "app/update_channel.py", "app/file_work.py", "app/version.py",
    "app/services/strm_video_sizes.py",
    "app/services/filesystem_catalog/__init__.py", "app/services/filesystem_catalog/reader.py",
}
PUBLISH_ONLY = {"tools/publish_beta.sh", "tools/publish_release_set.py",
                "tools/registry_tag_exists.sh", "tools/runtime_acceptance.py"}
# These HTTP transport models are loaded by the replaceable application, not the supervisor.
HTTP_CONTRACTS = {"app/contracts/api_responses.py", "app/contracts/api_console.py"}


def sha(data):
    return hashlib.sha256(data).hexdigest()


def code_path(name):
    path = PurePosixPath(name)
    return (str(path) == name and "\\" not in name and not path.is_absolute()
            and all(part not in {"..", "__pycache__"} and not part.startswith(".") for part in path.parts)
            and (name.startswith("app/") and name.endswith(".py") or name.startswith("WebFrontend/dist/")))


def fingerprints(files):
    return sha(json.dumps(files, sort_keys=True).encode())


def pack(source, destination, revision, version):
    backend, compatibility = {}, {}
    compatibility["python"] = sys.version
    compatibility["systemPackages"] = sha(subprocess.check_output(["dpkg-query", "-W"]))
    destination.mkdir(parents=True, exist_ok=True)
    payload = destination / "app-code.zip"
    paths = set()
    for directory in ("app", "WebFrontend/dist", "deploy", "tools"):
        paths.update(p for p in (source / directory).rglob("*") if p.is_file()
                     and "__pycache__" not in p.parts and not p.name.startswith("."))
    paths.update(source / name for name in BASE_FILES)
    with ZipFile(payload, "w") as archive:
        for path in sorted(paths):
            name = path.relative_to(source).as_posix()
            if name in PUBLISH_ONLY:
                continue
            if path.is_symlink():
                raise ValueError("code_package_symlink")
            data = path.read_bytes()
            if code_path(name):
                archive.writestr(ZipInfo(name), data, compress_type=ZIP_DEFLATED)
            if name == "app/version.py":
                data, count = re.subn(rb'(?m)^VERSION = "[0-9]+\.[0-9]+\.[0-9]+"$', b'VERSION = ""', data)
                if count != 1:
                    raise ValueError("code_version_format")
            digest = sha(data)
            if name.startswith("app/"):
                backend[name] = digest
            if (name in BASE_FILES or name in {"app/__init__.py", "app/services/__init__.py"}
                    or name.startswith(("deploy/", "tools/", "app/migrations/"))
                    or (name.startswith("app/contracts/") and name not in HTTP_CONTRACTS)
                    or name.startswith("app/") and not code_path(name)):
                compatibility[name] = digest
    record = dict(schema=1, revision=revision, version=version, backend=fingerprints(backend),
                  runtime=fingerprints(compatibility), package=sha(payload.read_bytes()),
                  index=sha((source / "WebFrontend/dist/index.html").read_bytes()))
    (destination / "code-release.json").write_text(json.dumps(record, sort_keys=True))


def validate(record):
    if (not isinstance(record, dict) or record.get("schema") != 1
            or not REVISION.fullmatch(str(record.get("revision")))
            or not re.fullmatch(r"v(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)(?:-beta\.[a-f0-9]{12})?", str(record.get("version")))
            or any(not DIGEST.fullmatch(str(record.get(key))) for key in ("backend", "runtime", "package", "index"))):
        raise ValueError("code_release_invalid")
    if "-beta." in record["version"] and record["version"].split("-beta.")[1] != record["revision"][:12]:
        raise ValueError("code_beta_revision_invalid")
    return record


def extract(payload, destination, record):
    if payload.stat().st_size > LIMIT or sha(payload.read_bytes()) != record["package"]:
        raise ValueError("code_package_digest")
    with ZipFile(payload) as archive:
        members = archive.infolist()
        names = {m.filename for m in members}
        if (len(members) > 10000 or len(names) != len(members)
                or not {"app/main.py", "app/version.py", "WebFrontend/dist/index.html"} <= names
                or sum(m.file_size for m in members) > LIMIT or not all(map(code_path, names))):
            raise ValueError("code_package_contents")
        for member in members:
            target = destination / member.filename
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as stream:
                stream.write(archive.read(member))
        if sha((destination / "WebFrontend/dist/index.html").read_bytes()) != record["index"]:
            raise ValueError("code_index_digest")
    (destination / "code-release.json").write_text(json.dumps(record))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    parser.add_argument("revision")
    parser.add_argument("version")
    args = parser.parse_args()
    pack(args.source, args.destination, args.revision, args.version)
