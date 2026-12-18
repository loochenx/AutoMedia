"""Offline full-vs-slim gate. Use a fresh directory for generated media, never a media library."""

import argparse
from dataclasses import asdict
from hashlib import sha256
import json
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile

from app.application.media_header_probe import MAX_HEADER_BYTES, _inspect
from app.application.verified_media_specs import parse_tracks

LIMIT = 1024 * 1024
AUDIO = ("AAC", "AC3", "DTS", "EAC3", "FLAC", "Opus", "TrueHD")
# name: codec, dynamic, depth, transfer, container, additional criterion
CASES = {
    "sdr.mp4": ("H.264", "SDR", 8, "bt709", "mov", ""),
    "pq.mkv": ("H.265", "HDR", 10, "smpte2084", "matroska", ""),
    "hlg.mkv": ("VP9", "HDR", 10, "arib-std-b67", "matroska", ""),
    "deep.mp4": ("AV1", "SDR", 12, "bt709", "mov", ""),
    "audio.mkv": ("H.264", "SDR", 8, "bt709", "matroska", "audio"),
    "cover.mp4": ("H.264", "SDR", 8, "bt709", "mov", "cover"),
    "dv.mp4": ("H.265", "DV", 10, "smpte2084", "mov", "dv"),
    "multi.mkv": (None, None, None, "", "matroska", "conflict"),
    "tail.mp4": (None, None, None, "", "mov", "reject"),
    "broken.mkv": (None, None, None, "", "matroska", "reject"),
}


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def ff(*args):
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-loglevel",
            "error",
            "-y",
            "-filter_threads",
            "1",
            "-filter_complex_threads",
            "1",
            *map(str, args),
        ],
        check=True,
        timeout=100,
    )


def boxes(data, start, end):
    while start < end:
        length, name = struct.unpack_from(">I4s", data, start)
        require(8 <= length <= end - start, f"unexpected ISO box {name!r}")
        yield start, length, name
        start += length


def add_dv_record(data):
    # Append an ISO-BMFF Dolby Vision configuration record to the existing HEVC
    # sample entry. This models container signalling ONLY, not Dolby RPU payloads.
    # Update faststart chunk offsets after growing the leading moov.
    pos, end = 0, len(data)
    parents = []
    layout = [
        (b"moov", 8),
        (b"trak", 8),
        (b"mdia", 8),
        (b"minf", 8),
        (b"stbl", 8),
        (b"stsd", 16),
        (b"hvc1", 86),
    ]
    for name, skip in layout:
        offset, size, _ = next(row for row in boxes(data, pos, end) if row[2] == name)
        parents.append((offset, size))
        pos, end = offset + skip, offset + size
    moov, moov_size = parents[0]
    mdat, _, _ = next(row for row in boxes(data, 0, len(data)) if row[2] == b"mdat")
    require(moov + moov_size <= mdat, "expected faststart DV fixture")
    stbl, stbl_size = parents[[name for name, _ in layout].index(b"stbl")]
    chunks, chunks_size, _ = next(
        row for row in boxes(data, stbl + 8, stbl + stbl_size) if row[2] == b"stco"
    )
    record = struct.pack(">I4s", 32, b"dvvC") + bytes([1, 0, 16, 53, 16]) + bytes(19)
    out = bytearray(data)
    count = struct.unpack_from(">I", out, chunks + 12)[0]
    require(16 + 4 * count == chunks_size, "unexpected chunk table")
    for index in range(count):
        entry = chunks + 16 + 4 * index
        old = struct.unpack_from(">I", out, entry)[0]
        require(old >= mdat + 8, "chunk does not reference fixture media data")
        struct.pack_into(">I", out, entry, old + len(record))
    out[end:end] = record
    for offset, size in parents:
        struct.pack_into(">I", out, offset, size + len(record))
    return bytes(out)


def generate(root, tmp):
    for name, encoder, pixel, transfer, settings in (
        ("sdr.mp4", "libx264", "yuv420p", "bt709", ["-preset", "ultrafast"]),
        (
            "pq.mkv",
            "libx265",
            "yuv420p10le",
            "smpte2084",
            ["-preset", "ultrafast", "-x265-params", "pools=none:frame-threads=1:log-level=error"],
        ),
        (
            "hlg.mkv",
            "libvpx-vp9",
            "yuv420p10le",
            "arib-std-b67",
            ["-deadline", "good", "-cpu-used", "6"],
        ),
        (
            "deep.mp4",
            "libaom-av1",
            "yuv420p12le",
            "bt709",
            ["-cpu-used", "8", "-strict", "experimental"],
        ),
    ):
        hdr = transfer != "bt709"
        primaries = "bt2020" if hdr else "bt709"
        matrix = "bt2020nc" if hdr else "bt709"
        ff(
            "-f",
            "lavfi",
            "-i",
            f"color=c=blue:s=1280x720:r=1,format={pixel},"
            f"setparams=color_primaries={primaries}:color_trc={transfer}:colorspace={matrix}",
            "-frames:v",
            1,
            "-threads",
            1,
            "-c:v",
            encoder,
            "-pix_fmt",
            pixel,
            "-color_trc",
            transfer,
            "-color_primaries",
            "bt2020" if hdr else "bt709",
            "-colorspace",
            "bt2020nc" if hdr else "bt709",
            *settings,
            *(["-movflags", "+faststart+write_colr"] if name.endswith(".mp4") else []),
            root / name,
        )
    audio_args = []
    for codec in ("aac", "ac3", "eac3", "truehd", "dca", "flac", "libopus"):
        path = tmp / (codec + ".mka")
        ff(
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=48000:cl=stereo",
            "-t",
            "0.15",
            "-c:a",
            codec,
            "-threads",
            1,
            "-strict",
            "experimental",
            path,
        )
        audio_args.extend(["-i", path])
    maps = [arg for idx in range(1, 8) for arg in ("-map", f"{idx}:a")]
    ff("-i", root / "sdr.mp4", *audio_args, "-map", "0:v", *maps, "-c", "copy", root / "audio.mkv")
    ff(
        "-i",
        root / "sdr.mp4",
        "-i",
        root / "pq.mkv",
        "-map",
        "0:v",
        "-map",
        "1:v",
        "-c",
        "copy",
        root / "multi.mkv",
    )
    ff("-f", "lavfi", "-i", "color=red:s=32x32", "-frames:v", 1, "-threads", 1, tmp / "art.jpg")
    ff(
        "-i",
        root / "sdr.mp4",
        "-i",
        tmp / "art.jpg",
        "-map",
        "0:v",
        "-map",
        "1:v",
        "-c",
        "copy",
        "-disposition:v:1",
        "attached_pic",
        "-movflags",
        "+faststart",
        root / "cover.mp4",
    )
    ff(
        "-i",
        root / "pq.mkv",
        "-map",
        "0:v",
        "-c",
        "copy",
        "-tag:v",
        "hvc1",
        "-movflags",
        "+faststart+write_colr",
        tmp / "base.mp4",
    )
    (root / "dv.mp4").write_bytes(add_dv_record((tmp / "base.mp4").read_bytes()))
    ff("-i", root / "sdr.mp4", "-map", "0:v", "-c", "copy", tmp / "tail-source.mp4")
    sdr = (tmp / "tail-source.mp4").read_bytes()
    offset, n, _ = next(row for row in boxes(sdr, 0, len(sdr)) if row[2] == b"moov")
    require(offset + n == len(sdr), "sdr.mp4 must have trailing moov")
    (root / "tail.mp4").write_bytes(
        sdr[:offset] + struct.pack(">I4s", LIMIT + 8, b"free") + bytes(LIMIT) + sdr[offset:]
    )
    # Control: full, seekable tail-moov file actually does carry H.264.
    control = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "stream=codec_name",
            "-of",
            "json",
            root / "tail.mp4",
        ],
        timeout=10,
    )
    require(json.loads(control)["streams"][0]["codec_name"] == "h264", "invalid tail-moov control")
    (root / "broken.mkv").write_bytes(b"\x1a\x45\xdf\xa3" + bytes(LIMIT))
    for name, (_, _, _, _, fmt, _) in CASES.items():
        path = root / name
        if path.stat().st_size <= LIMIT:
            # Append padding AFTER the complete samples. A large free box or
            # level-zero EBML Void, not extra video. Never read the full asset.
            pad = (
                struct.pack(">I4s", LIMIT + 8, b"free")
                if fmt == "mov"
                else b"\xec" + struct.pack(">I", 0x10000000 | LIMIT)
            )
            with path.open("ab") as fh:
                fh.write(pad + bytes(LIMIT))


def inspect(path, spec):
    codec, dynamic, depth, transfer, _, flag = spec
    require(path.stat().st_size > LIMIT == MAX_HEADER_BYTES, "budget mismatch")
    with path.open("rb") as fh:
        prefix = fh.read(LIMIT)
    result = {"sha256_prefix": sha256(prefix).hexdigest()}
    try:
        raw = _inspect(prefix)
        tracks = parse_tracks(raw)
    except ValueError:
        if flag != "reject":
            raise
        return dict(result, status="unverified")
    require(flag != "reject", f"{path.name}: partial file must not yield evidence: {tracks}")
    require(
        (tracks.codec, tracks.dynamic, tracks.depth) == (codec, dynamic, depth),
        f"{path.name}: {tracks}; streams={raw.get('streams')}",
    )
    require(tracks.resolution == (None if flag == "conflict" else 720), f"{path.name}: resolution")
    require(tracks.audio == (AUDIO if flag == "audio" else ()), f"{path.name}: {tracks.audio}")
    require(
        tracks.conflicts == (("video_tracks",) if flag == "conflict" else ()),
        f"{path.name}: {tracks}; streams={raw.get('streams')}",
    )
    streams = raw["streams"]
    video = [
        s for s in streams if s["codec_type"] == "video" and not s["disposition"]["attached_pic"]
    ]
    covers = [s for s in streams if s["disposition"]["attached_pic"]]
    require(
        len(video) == (2 if flag == "conflict" else 1) and len(covers) == int(flag == "cover"),
        path.name,
    )
    if flag != "conflict":
        require(video[0].get("color_transfer") == transfer, f"{path.name}: {video}")
    # Compare the actual production query, not just the app's broad HDR class.
    return dict(result, status="probed", streams=streams, tracks=asdict(tracks))


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("role", choices=["reference", "candidate"])
    cli.add_argument("directory", type=Path)
    args = cli.parse_args()
    root = args.directory.resolve()
    require(shutil.which("ffprobe"), "ffprobe is mandatory")
    if args.role == "reference":
        require(shutil.which("ffmpeg"), "reference requires distro ffmpeg")
        root.mkdir(exist_ok=True)
        require(not any(root.iterdir()), "reference needs a fresh, empty fixtures directory")
        with tempfile.TemporaryDirectory() as tmp:
            generate(root, Path(tmp))
    records = {}
    failures = []
    for name, spec in CASES.items():
        try:
            records[name] = inspect(root / name, spec)
        except (RuntimeError, ValueError) as exc:
            print(f"{args.role}: FAIL {name}: {exc}", flush=True)
            failures.append(name)
            continue
        print(f"{args.role}: {name}: {records[name]['status']}", flush=True)
    require(not failures, f"failed mandatory cases: {failures}")
    manifest = root / "compat.json"
    records = json.loads(json.dumps(records))
    if args.role == "reference":
        manifest.write_text(json.dumps(records, indent=2) + "\n")
    else:
        expected = json.loads(manifest.read_text())
        require(set(expected) == set(records), "reference case matrix incomplete")
        for name, actual in records.items():
            require(actual == expected[name], f"{name} differs: {actual} != {expected[name]}")
    print(f"{args.role}: passed {len(CASES)} mandatory cases, zero skipped")


if __name__ == "__main__":
    main()
