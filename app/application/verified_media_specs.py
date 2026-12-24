"""Media quality evidence from inspected tracks, never release names or sizes."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from fractions import Fraction
from hashlib import sha256
import json
import re
from typing import Any, Literal

from app.application.acquisition import stamp
from app.application.upgrades import Policy, _cloud_fact, reached
from app.repositories import write_transaction


_CODECS = {"h264": "H.264", "hevc": "H.265", "av1": "AV1", "vp9": "VP9"}
_AUDIO = {
    "aac": "AAC",
    "ac3": "AC3",
    "eac3": "EAC3",
    "truehd": "TrueHD",
    "dts": "DTS",
    "flac": "FLAC",
    "opus": "Opus",
}
_SDR_TRANSFERS = {"bt709", "smpte170m", "bt470m", "bt470bg", "iec61966-2-1"}
_SDR_PRIMARIES = {"bt709", "smpte170m", "bt470m", "bt470bg"}
_HDR_TRANSFERS = {"smpte2084", "arib-std-b67"}
_DEPTH_NAMES = re.compile(r"^(?:yuvj?(?:420|422|444)p|gbrp)(?:(9|10|12|14|16)(?:le|be))?$")


@dataclass(frozen=True)
class Tracks:
    resolution: int | None
    dynamic: str | None
    depth: int | None
    codec: str | None
    audio: tuple[str, ...]
    conflicts: tuple[str, ...] = ()

    def as_values(self) -> dict:
        return {
            "resolution": self.resolution,
            "dynamic": self.dynamic,
            "depth": self.depth,
            "codec": self.codec,
            "audio": " / ".join(self.audio),
        }


def _int(value: Any) -> int | None:
    if type(value) is int and 0 < value <= 65536:
        return value
    if isinstance(value, str) and value.isascii() and len(value) <= 5 and value.isdecimal():
        return _int(int(value))
    return None


def _resolution(video: dict) -> int | None:
    # Both coded dimensions are required. Use the long edge to support
    # portrait/cropped releases without accepting a narrow upscaled strip.
    width, height = _int(video.get("width")), _int(video.get("height"))
    if not width or not height:
        return None
    long, short = max(width, height), min(width, height)
    if long >= 3800 and short >= 1500:
        return 2160
    if long >= 1900 and short >= 750:
        return 1080
    if long >= 1250 and short >= 530:
        return 720
    return None


def _dynamic(video: dict) -> tuple[str | None, bool]:
    facts = video.get("side_data_list") or []
    if not isinstance(facts, list):
        return None, True
    dv = any(
        isinstance(row, dict)
        and str(row.get("side_data_type", "")).casefold()
        in {
            "dovi configuration record",
            "dolby vision configuration record",
        }
        for row in facts
    )
    transfer = video.get("color_transfer")
    primaries = video.get("color_primaries")
    if (transfer is not None and not isinstance(transfer, str)) or (
        primaries is not None and not isinstance(primaries, str)
    ):
        return None, True
    if dv:
        # A Dolby Vision stream can carry a compatible HDR base layer, but
        # unambiguously SDR stream metadata is not accepted as DV evidence.
        return (None, True) if transfer in _SDR_TRANSFERS else ("DV", False)
    if transfer in _HDR_TRANSFERS:
        return (
            ("HDR", False) if primaries == "bt2020" else (None, bool(primaries in _SDR_PRIMARIES))
        )
    if transfer in _SDR_TRANSFERS:
        return ("SDR", False) if primaries in _SDR_PRIMARIES else (None, primaries == "bt2020")
    return None, False


def _depth(video: dict) -> tuple[int | None, bool]:
    raw = _int(video.get("bits_per_raw_sample"))
    pix = video.get("pix_fmt")
    pixel = _DEPTH_NAMES.fullmatch(pix) if isinstance(pix, str) else None
    from_format = int(pixel[1] or "8") if pixel else None
    if raw and from_format and raw != from_format:
        return None, True
    value = raw or from_format
    return (value if value in {8, 10, 12} else None), False


def parse_tracks(payload: object) -> Tracks:
    if not isinstance(payload, dict) or not isinstance(payload.get("streams"), list):
        raise ValueError("媒体轨道结果无效")
    streams = payload["streams"]
    if not 0 < len(streams) <= 64 or any(not isinstance(row, dict) for row in streams):
        raise ValueError("媒体轨道结果不完整或超过范围")
    videos = [
        row
        for row in streams
        if row.get("codec_type") == "video"
        and isinstance(row.get("disposition", {}), dict)
        and row.get("disposition", {}).get("attached_pic", 0) == 0
    ]
    audio = tuple(
        sorted(
            {
                _AUDIO[row["codec_name"]]
                for row in streams
                if row.get("codec_type") == "audio"
                and isinstance(row.get("codec_name"), str)
                and row["codec_name"] in _AUDIO
            }
        )
    )
    if len(videos) != 1:
        return Tracks(None, None, None, None, audio, ("video_tracks",))
    video = videos[0]
    result, color_conflict = _dynamic(video)
    depth, depth_conflict = _depth(video)
    issues = tuple(
        key for hit, key in ((color_conflict, "dynamic"), (depth_conflict, "depth")) if hit
    )
    codec = video.get("codec_name")
    return Tracks(
        _resolution(video),
        result,
        depth,
        _CODECS.get(codec) if isinstance(codec, str) else None,
        audio,
        issues,
    )


Decision = Literal[
    "upgrade", "satisfied", "unknown", "downgrade", "incompatible", "unchanged", "excluded"
]


def verified_compare(policy: Policy, old: Tracks, new: Tracks) -> Decision:
    """Only independently inspected formats can qualify for automatic replacement."""
    if old.conflicts or new.conflicts:
        return "unknown"
    required_audio = policy.audio.strip().casefold()
    actual_audio_old = {codec.casefold() for codec in old.audio}
    actual_audio_new = {codec.casefold() for codec in new.audio}
    visual_target = policy.model_copy(update={"audio": ""})
    if (
        reached(visual_target, old.as_values())
        or (
            required_audio
            and not any((policy.resolution, policy.dynamic, policy.depth, policy.codec))
        )
    ) and (not required_audio or required_audio in actual_audio_old):
        return "satisfied"
    if None in (old.resolution, old.dynamic, old.depth, new.resolution, new.dynamic, new.depth):
        return "unknown"
    if policy.codec and (not new.codec or not old.codec):
        return "unknown"
    if policy.codec and new.codec != policy.codec:
        return "excluded"
    if required_audio and (not actual_audio_new or not actual_audio_old):
        return "unknown"
    if required_audio and required_audio not in actual_audio_new:
        return "excluded"
    if policy.dynamic and new.dynamic not in policy.dynamic:
        return "excluded"
    if (new.resolution or 0) < (old.resolution or 0) or (new.depth or 0) < (old.depth or 0):
        return "downgrade"
    dynamic_lift = (
        old.dynamic == "SDR" and new.dynamic in {"HDR", "DV"} and new.dynamic in policy.dynamic
    )
    if old.dynamic != new.dynamic and not dynamic_lift:
        return "incompatible"
    explicit_improvement = any(
        (
            bool(
                policy.resolution
                and (old.resolution or 0) < policy.resolution
                and (new.resolution or 0) > (old.resolution or 0)
            ),
            bool(
                policy.depth
                and (old.depth or 0) < policy.depth
                and (new.depth or 0) > (old.depth or 0)
            ),
            dynamic_lift,
            bool(policy.codec and old.codec and old.codec != new.codec),
            bool(required_audio and actual_audio_old and required_audio not in actual_audio_old),
        )
    )
    return "upgrade" if explicit_improvement else "unchanged"


def current_fingerprint(conn, file_id: str) -> str | None:
    fact = _cloud_fact(conn, file_id)
    if fact is None or fact["size"] <= 0 or fact["state"] in {"unknown", "recycled"}:
        return None
    # Metadata must still match the file observed by the reader. Exclude local
    # lifecycle state, which can advance without changing the file on disk.
    immutable = {key: fact[key] for key in ("drive_id", "fid", "path", "size", "provider_sha256")}
    return sha256(_encoded(immutable).encode()).hexdigest()


def _encoded(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def record_inspected_tracks(conn, file_id: str, before_read: str, payload: dict) -> Tracks:
    """Internal writer for a trusted bounded media reader, not an API for claimed specs."""
    raw = _encoded(payload)
    if len(raw.encode()) > 128 * 1024:
        raise ValueError("媒体轨道证据超过范围")
    tracks = parse_tracks(payload)
    with write_transaction(conn):
        if not before_read or current_fingerprint(conn, file_id) != before_read:
            raise ValueError("文件已变化，未保存轨道证据")
        conn.execute(
            """INSERT INTO media_specs_evidence VALUES(?,?,?,'inspected_header_v1',?,?)
               ON CONFLICT DO NOTHING""",
            (
                file_id,
                before_read,
                sha256(raw.encode()).hexdigest(),
                _encoded(asdict(tracks)),
                stamp(),
            ),
        )
        dimensions = _coded_dimensions(payload, tracks)
        if dimensions:
            conn.execute(
                """INSERT INTO media_specs_evidence VALUES(?,?,?,'coded_dimensions_v1',?,?)
                   ON CONFLICT DO NOTHING""",
                (
                    file_id,
                    before_read,
                    sha256(raw.encode()).hexdigest(),
                    _encoded(dimensions),
                    stamp(),
                ),
            )
        # Supplement, do not rewrite, the existing coarse HDR/HLG observation.
        # Older binaries only consume inspected_header_v1. No new provider or
        # file read: preserve the precise proof when a separately authorized
        # inspection already supplied it.
        if _explicit_hdr10(payload, tracks):
            conn.execute(
                """INSERT INTO media_specs_evidence VALUES(?,?,?,'hdr10_static_v1',?,?)
                   ON CONFLICT DO NOTHING""",
                (
                    file_id,
                    before_read,
                    sha256(raw.encode()).hexdigest(),
                    '{"dynamic":"HDR10"}',
                    stamp(),
                ),
            )
    return tracks


def _coded_dimensions(payload: dict, tracks: Tracks) -> dict | None:
    """Exact coded dimensions from that same authorized inspection."""
    if tracks.conflicts:
        return None
    videos = [
        row
        for row in payload["streams"]
        if row.get("codec_type") == "video"
        and isinstance(row.get("disposition", {}), dict)
        and row.get("disposition", {}).get("attached_pic", 0) == 0
    ]
    if len(videos) != 1:
        return None
    width, height = _int(videos[0].get("width")), _int(videos[0].get("height"))
    if not width or not height:
        return None
    return dict(long=max(width, height), short=min(width, height))


def exact_dimensions(conn, file_id: str) -> tuple[int, int] | None:
    """No inference from coarse 720/1080/2160 buckets or filename."""
    fingerprint = current_fingerprint(conn, file_id)
    if not fingerprint:
        return None
    rows = conn.execute(
        """SELECT DISTINCT d.tracks_json FROM media_specs_evidence d
        JOIN media_specs_evidence h ON h.file_id=d.file_id AND h.fingerprint=d.fingerprint
          AND h.payload_sha256=d.payload_sha256 AND h.method='inspected_header_v1'
        WHERE d.file_id=? AND d.fingerprint=? AND d.method='coded_dimensions_v1' LIMIT 2""",
        (file_id, fingerprint),
    ).fetchall()
    if len(rows) != 1:
        return None
    try:
        dims = json.loads(rows[0][0])
        long, short = dims["long"], dims["short"]
        if type(long) is not int or type(short) is not int or not 0 < short <= long <= 65536:
            return None
        return long, short
    except (ValueError, TypeError, KeyError):
        return None


def _explicit_hdr10(payload: dict, tracks: Tracks) -> bool:
    if tracks.conflicts or tracks.dynamic != "HDR" or tracks.depth != 10:
        return False
    video: dict = next(
        (
            v
            for v in payload["streams"]
            if v.get("codec_type") == "video" and not v.get("disposition", {}).get("attached_pic")
        ),
        {},
    )
    # A generic HDR or PQ flag is not proof of HDR10: require BT.2020, PQ,
    # mastering primaries/luminance, no competing or dynamic HDR signaling.
    side = video.get("side_data_list") or []
    if not all(isinstance(v, dict) for v in side):
        return False
    if any(
        "dynamic" in str(v.get("side_data_type", "")).lower()
        or "hdr10+" in str(v.get("side_data_type", "")).lower()
        for v in side
    ):
        return False

    def valid_mastering(v):
        if v.get("side_data_type") != "Mastering display metadata":
            return False
        keys = (
            "red_x",
            "red_y",
            "green_x",
            "green_y",
            "blue_x",
            "blue_y",
            "white_point_x",
            "white_point_y",
            "min_luminance",
            "max_luminance",
        )
        if not all(re.fullmatch(r"[0-9]{1,10}/[1-9][0-9]{0,9}", str(v.get(k, ""))) for k in keys):
            return False
        values = {k: Fraction(v[k]) for k in keys}
        points = {(values[k + "_x"], values[k + "_y"]) for k in ("red", "green", "blue")}
        return (
            len(points) == 3
            and all(0 < values[k] < 1 for k in keys[:8])
            and 0 <= values["min_luminance"] < values["max_luminance"] <= 10000
        )

    return (
        video.get("color_transfer") == "smpte2084"
        and video.get("color_primaries") == "bt2020"
        and any(valid_mastering(v) for v in side)
    )


def existing_inspection(conn, file_id: str) -> Tracks | None:
    fingerprint = current_fingerprint(conn, file_id)
    if not fingerprint:
        return None
    observed = conn.execute(
        """SELECT DISTINCT tracks_json FROM media_specs_evidence
           WHERE file_id=? AND fingerprint=? AND method='inspected_header_v1' LIMIT 2""",
        (file_id, fingerprint),
    ).fetchall()
    if not observed:
        return None
    if len(observed) != 1:
        return Tracks(None, None, None, None, (), ("conflicting_inspections",))
    data = json.loads(observed[0][0])
    data["conflicts"] = tuple(data["conflicts"])
    data["audio"] = tuple(data["audio"])
    return Tracks(**data)
