"""Check exact LGPL corresponding source and installed binaries before promotion."""

import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tarfile
import tempfile

DOC = "/usr/share/doc/automedia-ffprobe"
ARCHIVE = "corresponding-source.tar.gz"
META = (
    "BUILD-ID",
    "BUILD-ENV",
    "TOOLCHAIN.tsv",
    "SOURCE.SHA256",
    "build.sh",
    "REBUILD.md",
    "COPYING.LGPLv2.1",
    "LICENSE.md",
    "debian-copyright",
    "configuration.txt",
    "component.cdx.json",
    "debian.sources",
)
SHA = r"[0-9a-f]{64}"
NAME = r"[a-zA-Z0-9][a-zA-Z0-9._+~:-]*"
BINARIES = r"usr/local/(?:bin/ffprobe|lib/lib(?:avcodec|avformat|avutil|swresample)\.so\.[.0-9]+)"
BASE = r"(?:docker\.io/library/)?python:3\.12-slim@sha256:" + SHA


def need(ok, message):
    if not ok:
        raise ValueError(message)


def sumtable(data, filename_pattern):
    matches = [re.fullmatch(rf"({SHA})  ({filename_pattern})", line) for line in data.splitlines()]
    need(matches and all(matches), "invalid SHA256 manifest")
    table = {m[2]: m[1] for m in matches}
    need(len(table) == len(matches), "duplicate SHA256 manifest entries")
    return table


def digest(file):
    return hashlib.file_digest(file, "sha256").hexdigest()


def verify(archive, checksum, build_id):
    expected = sumtable(checksum, re.escape(ARCHIVE))[ARCHIVE]
    with archive.open("rb") as file:
        need(digest(file) == expected, "corresponding source archive SHA256 mismatch")
    need(archive.stat().st_size <= 32 * 1024 * 1024, "unexpected source archive size")
    with tarfile.open(archive, "r:gz") as tar:
        entries = {}
        for entry in tar:
            if entry.name == "." and entry.isdir():
                continue
            name = entry.name.removeprefix("./")
            need(
                entry.isfile() and re.fullmatch(NAME, name) and name not in entries,
                "unexpected archive member",
            )
            entries[name] = entry
        need(all(name in entries and entries[name].size for name in META), "build metadata missing")
        need(any(name.endswith("_InRelease") for name in entries), "signed APT index proof missing")

        def read(name):
            need(name in entries and 0 < entries[name].size < 1024**2, f"invalid metadata: {name}")
            with tar.extractfile(entries[name]) as entry:
                return entry.read().decode()

        need(read("BUILD-ID") == build_id, "runtime does not match archived build")
        env = dict(line.split("=", 1) for line in read("BUILD-ENV").splitlines())
        need(re.fullmatch(BASE, env.get("base", "")), "unrecorded immutable build base")
        need(env.get("architecture") == "amd64", "unexpected build architecture")
        lines = build_id.splitlines()
        need(
            lines[:2] == [f"source=Debian ffmpeg {env.get('source_version')}", "suite=trixie"],
            "source identity differs from runtime",
        )
        source = sumtable(read("SOURCE.SHA256"), "ffmpeg_" + NAME)
        dscs = [name for name in source if name.endswith(".dsc")]
        need(len(dscs) == 1, "expected one Debian source descriptor")
        dsc = read(dscs[0])
        need(
            re.search(r"^Source: ffmpeg$", dsc, re.MULTILINE)
            and f"\nVersion: {env['source_version']}\n" in dsc,
            "Debian source descriptor identity mismatch",
        )
        checksums = re.search(r"^Checksums-Sha256:\n((?: .+\n)+)", dsc, re.MULTILINE)
        need(checksums, "descriptor missing SHA256 list")
        declared = {}
        for line in checksums[1].splitlines():
            match = re.fullmatch(rf" ({SHA}) (\d+) (ffmpeg_{NAME})", line)
            need(match and match[3] not in declared, "invalid Debian source metadata")
            name, size = match[3], int(match[2])
            need(name in entries and entries[name].size == size, "missing/incomplete Debian source")
            declared[name] = match[1]
        need(
            {n: h for n, h in source.items() if n != dscs[0]} == declared
            and any(".orig.tar." in n for n in declared)
            and any(".debian.tar." in n for n in declared),
            "missing upstream archive or Debian patches/packaging",
        )
        for name, want in source.items():
            need(name in entries, "missing Debian source member")
            with tar.extractfile(entries[name]) as file:
                need(digest(file) == want, "source member SHA256 mismatch")
        source_lines = [line for line in lines[2:] if "  ffmpeg_" in line]
        need(
            sumtable("\n".join(source_lines), "ffmpeg_" + NAME) == source, "source checksums differ"
        )
        binary_lines = [line for line in lines[2:] if "  usr/local/" in line]
        binaries = sumtable("\n".join(binary_lines), BINARIES)
        need("usr/local/bin/ffprobe" in binaries, "ffprobe binary not recorded")
        for lib in ("avcodec", "avformat", "avutil", "swresample"):
            need(
                any(n.startswith(f"usr/local/lib/lib{lib}.so.") for n in binaries),
                "shared FFmpeg library not recorded",
            )
        return expected, "\n".join(binary_lines) + "\n", env["source_version"]


def checked_image(image, work):
    work.mkdir()
    cid = subprocess.check_output(
        ["docker", "create", "--network", "none", "--entrypoint", "/not-executed", image],
        text=True,
    ).strip()
    try:
        for name in (ARCHIVE, "SOURCE-ARCHIVE.SHA256", "BUILD-ID"):
            subprocess.run(["docker", "cp", f"{cid}:{DOC}/{name}", work], check=True)
    finally:
        subprocess.run(["docker", "rm", "-v", cid], check=True, stdout=subprocess.DEVNULL)
    checksum, binary_sums, version = verify(
        work / ARCHIVE,
        (work / "SOURCE-ARCHIVE.SHA256").read_text(),
        (work / "BUILD-ID").read_text(),
    )
    subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            "--read-only",
            "--workdir",
            "/",
            "-i",
            "--entrypoint",
            "/usr/bin/sha256sum",
            image,
            "--strict",
            "--check",
            "-",
        ],
        input=binary_sums,
        text=True,
        check=True,
        stdout=subprocess.DEVNULL,
    )
    layers = subprocess.check_output(
        ["docker", "image", "inspect", "--format", "{{json .RootFS.Layers}}", image],
        text=True,
    ).strip()
    return checksum, version, layers


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("normal")
    cli.add_argument("hold")
    args = cli.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        normal = checked_image(args.normal, Path(tmp) / "normal")
        hold = checked_image(args.hold, Path(tmp) / "hold")
        need(normal == hold, "normal and hold do not share identical source and runtime layers")
    print(
        json.dumps(
            {
                "images": {"normal": args.normal, "hold": args.hold},
                "archive": f"{DOC}/{ARCHIVE}",
                "archive_sha256": normal[0],
                "debian_source_version": normal[1],
            },
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    main()
