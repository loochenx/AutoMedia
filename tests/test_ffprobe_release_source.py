"""The release gate must fail closed, also for structurally valid tampering."""

from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import tarfile

import pytest

from tools.ffprobe_release_source import ARCHIVE, META, verify


@dataclass
class SourceFixture:
    members: dict[str, bytes]
    build_id: str

    def pack(self, archive: Path) -> str:
        with tarfile.open(archive, "w:gz") as tar:
            for name, body in self.members.items():
                info = tarfile.TarInfo("./" + name)
                info.size = len(body)
                tar.addfile(info, BytesIO(body))
        return f"{sha256(archive.read_bytes()).hexdigest()}  {ARCHIVE}\n"


@pytest.fixture
def source():
    version = "7:7.1.6-0+deb13u1"
    upstream = "ffmpeg_7.1.6.orig.tar.xz"
    debian = "ffmpeg_7.1.6-0+deb13u1.debian.tar.xz"
    dsc = "ffmpeg_7.1.6-0+deb13u1.dsc"
    files = {upstream: b"dummy tarball", debian: b"dummy packaging"}
    descriptors = "".join(
        f" {sha256(data).hexdigest()} {len(data)} {name}\n" for name, data in files.items()
    )
    files[dsc] = f"Source: ffmpeg\nVersion: {version}\nChecksums-Sha256:\n{descriptors}".encode()
    source_hashes = "".join(f"{sha256(data).hexdigest()}  {name}\n" for name, data in files.items())
    zeros = "0" * 64
    binaries = f"{zeros}  usr/local/bin/ffprobe\n"
    for lib in ("avcodec", "avformat", "avutil", "swresample"):
        binaries += f"{zeros}  usr/local/lib/lib{lib}.so.1.2\n"
    build_id = f"source=Debian ffmpeg {version}\nsuite=trixie\n{source_hashes}{binaries}"
    return SourceFixture(
        {
            **dict.fromkeys(META, b"placeholder"),
            **files,
            "BUILD-ID": build_id.encode(),
            "BUILD-ENV": (
                f"base=python:3.12-slim@sha256:{zeros}\narchitecture=amd64\nsource_version={version}\n"
            ).encode(),
            "SOURCE.SHA256": source_hashes.encode(),
            "debian-security_InRelease": b"signed build input (fixture)",
        },
        build_id,
    )


def test_release_gate_accepts_an_exact_envelope(tmp_path, source):
    archive = tmp_path / ARCHIVE
    assert verify(archive, source.pack(archive), source.build_id)[2] == "7:7.1.6-0+deb13u1"


@pytest.mark.parametrize(
    ("member", "value", "error"),
    [
        ("ffmpeg_7.1.6-0+deb13u1.debian.tar.xz", None, "incomplete Debian source"),
        ("ffmpeg_7.1.6.orig.tar.xz", b"not same data", "source member SHA256"),
        ("BUILD-ID", b"other image", "runtime does not match"),
        ("../escape", b"unsafe", "unexpected archive member"),
    ],
)
def test_release_gate_cannot_skip_source_even_with_a_new_archive_hash(
    tmp_path,
    source,
    member,
    value,
    error,
):
    if value is None:
        del source.members[member]
    else:
        source.members[member] = value
    archive = tmp_path / ARCHIVE
    with pytest.raises(ValueError, match=error):
        verify(archive, source.pack(archive), source.build_id)


def test_release_gate_rejects_wrong_archive_digest(tmp_path, source):
    archive = tmp_path / ARCHIVE
    source.pack(archive)
    with pytest.raises(ValueError, match="archive SHA256 mismatch"):
        verify(archive, f"{'0' * 64}  {ARCHIVE}\n", source.build_id)
