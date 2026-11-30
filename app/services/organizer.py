import os
import re
import unicodedata
from collections.abc import Awaitable, Callable
from pathlib import PurePosixPath
from typing import Any, Dict

from app.application.organizer_evidence import file_evidence, final_result
from app.config import DEFAULT_ORGANIZE_DEDUPE_RULE
from app.domain import VIDEO_EXTENSIONS
from app.services.pan115 import CloudFile, Pan115Client


__all__ = ["VIDEO_EXTENSIONS"]


_INVALID_COMPONENT_RE = re.compile(r"[\\/:*?\"<>|\x00-\x1f]+")
_YEAR_RE = re.compile(r"(?:19|20)\d{2}")
# "H.264" puts a dot between a letter and three digits, which is exactly the
# shape of a fractional frame rate: without help the leftmost match reads
# "H.265.60fps" as 265.60fps, and re-organizing a file corrupts the very name
# organizing had just given it.  Removing the codec before looking for a frame
# rate is simpler than a lookbehind that has to tell "H.265.60fps" from
# "1080p.23.976fps" -- the old one could not, and blocked "WEB-DL.25fps" as
# collateral.
_CODEC_DIGITS_RE = re.compile(r"(?<![A-Za-z0-9])[HXhx][ ._-]?26[3-6](?![0-9])", re.I)
_FPS_RE = re.compile(
    r"(?<![A-Za-z0-9])(?P<fps>\d{2,3}(?:[.,]\d+)?)\s*fps(?:$|[^a-z0-9])", re.I
)
_AUDIO_RE = re.compile(
    r"(?:^|[._\-\s])(?P<codec>truehd|e[ ._-]?ac[ ._-]?3|ddp|dd\+|ac[ ._-]?3|aac|flac|dts(?:[ ._-]?hd)?)(?:[._\-\s]*(?P<channels>\d(?:[._]\d+)?))?(?:$|[._\-\s])",
    re.I,
)
# Two releases of the same episode never share a filename -- the quality
# tokens differ -- so a whole-name comparison lets a second copy through.
# The season/episode pair is the only part that identifies the episode itself.
_EPISODE_RE = re.compile(r"(?:^|[^A-Za-z0-9])[Ss](\d{1,3})[Ee](\d{1,4})(?![0-9])")
# 播放器 keeps extras next to the feature in a movie folder.  They are not a
# second copy of the movie and must never lose a size comparison to one.
_MOVIE_EXTRA_RE = re.compile(
    r"-(trailer|sample|behindthescenes|deleted(?:scene)?s?|featurette|interview|scene|short|clip|other)$",
    re.I,
)


# Bit depth is not part of the name this module writes, so the axis only
# decides between two files that both spell it out.  The digits are guarded
# from the left so a release year or a resolution can never be read as one.
_BIT_DEPTH_RE = re.compile(r"(?<!\d)(8|10|12)\s*bits?(?![a-z0-9])", re.I)
_RESOLUTION_RANK = {"720p": 1, "1080p": 2, "2160p": 3}
_DYNAMIC_RANK = {"SDR": 1, "HDR": 2, "DV": 3}
_QUALITY_AXIS_NAMES = ("分辨率", "动态范围", "位深")
_SIZE_UNITS = ("B", "KB", "MB", "GB", "TB")


def _safe_component(value: Any) -> str:
    """Return a filesystem-safe single path component without changing CJK text."""

    # Keep title text readable while replacing only path-invalid characters.
    text = str(value or "").replace("\u200b", "").replace("\ufeff", "")
    text = _INVALID_COMPONENT_RE.sub(" ", text)
    text = re.sub(r"\s+", " ", text).strip().rstrip(".")
    return text[:180]


def _year_from(metadata: Dict[str, Any]) -> str:
    for key in ("release_date", "first_air_date", "year"):
        value = str(metadata.get(key) or "")
        match = _YEAR_RE.search(value)
        if match:
            return match.group(0)
    return ""


def identity_title(task: Dict[str, Any], metadata: Dict[str, Any]) -> str:
    title = _safe_component(metadata.get("title") or task.get("title"))
    if not title:
        raise ValueError("媒体标题无法生成安全目录名")
    year = _year_from(metadata)
    tmdb_id = str(metadata.get("tmdb_id") or task.get("tmdb_id") or "").strip()
    if tmdb_id and not re.fullmatch(r"\d+", tmdb_id):
        tmdb_id = ""
    suffix = f" ({year})" if year else ""
    if tmdb_id:
        suffix += f" {{tmdb-{tmdb_id}}}"
    return f"{title}{suffix}"


def is_movie_extra(name: str) -> bool:
    """Whether this filename is a trailer, sample or other bonus feature.

    播放器 names extras by suffix, and an extra must never be mistaken for the
    feature itself -- neither as a rival worth deleting nor as the file that
    fills an empty movie folder.
    """
    return bool(_MOVIE_EXTRA_RE.search(os.path.splitext(name or "")[0]))


def _episode_of(name: str) -> tuple[int, int] | None:
    """Return the (season, episode) a filename claims, or None when it says nothing."""
    match = _EPISODE_RE.search(name)
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


def _quality_tokens(source_name: str) -> list[str]:
    """Extract known media attributes in the stable user-facing order."""

    source = unicodedata.normalize("NFKC", os.path.splitext(source_name or "")[0])
    lowered = source.lower()
    tokens: list[str] = []

    if re.search(r"(?:2160p|4k|uhd)", lowered):
        tokens.append("2160p")
    elif re.search(r"1080[pi]?|fhd", lowered):
        tokens.append("1080p")
    elif re.search(r"720[pi]?|(?<!\w)hd(?!\w)", lowered):
        tokens.append("720p")

    if re.search(r"dolby[ ._-]*vision|(?<!\w)dovi(?!\w)|(?<!\w)dv(?!\w)", lowered):
        tokens.append("DV")
    elif re.search(r"hdr10\+?|hdr[ ._-]*vivid|(?<!\w)hdr(?!\w)", lowered):
        tokens.append("HDR")
    elif re.search(r"(?<!\w)sdr(?!\w)", lowered):
        tokens.append("SDR")

    if re.search(r"(?:x264|avc|h[ ._-]?264)", lowered):
        tokens.append("H.264")
    elif re.search(r"(?:x265|hevc|h[ ._-]?265)", lowered):
        tokens.append("H.265")

    fps = _FPS_RE.search(_CODEC_DIGITS_RE.sub(" ", source))
    if fps:
        tokens.append(f"{fps.group('fps').replace(',', '.')}fps")

    audio = _AUDIO_RE.search(source)
    if audio:
        codec = re.sub(r"[ ._-]", "", audio.group("codec")).lower()
        codec_name = {
            "aac": "AAC",
            "ddp": "DDP",
            "dd+": "DDP",
            "ac3": "AC3",
            "eac3": "EAC3",
            "flac": "FLAC",
            "dts": "DTS",
            "dtshd": "DTS-HD",
            "truehd": "TrueHD",
        }.get(codec, codec.upper())
        channels = audio.group("channels")
        if channels:
            channels = channels.replace("_", ".")
            tokens.append(f"{codec_name} {channels}")
        else:
            tokens.append(codec_name)
    return tokens


def _quality_axes(name: str) -> tuple[int | None, ...]:
    """Rank one filename on resolution, dynamic range and bit depth.

    ``None`` on an axis means the name is silent about it, which is not the
    same as ranking last: an attribute only one of two names declares says
    nothing about which file is better.
    """
    tokens = _quality_tokens(name)
    depth = _BIT_DEPTH_RE.search(unicodedata.normalize("NFKC", name))
    return (
        next((_RESOLUTION_RANK[token] for token in tokens if token in _RESOLUTION_RANK), None),
        next((_DYNAMIC_RANK[token] for token in tokens if token in _DYNAMIC_RANK), None),
        int(depth.group(1)) if depth else None,
    )


def _quality_verdict(challenger: str, holder: str) -> tuple[int, str]:
    """Return the sign of the comparison and the axis that produced it.

    The axes are ordered rather than summed, because two releases usually
    differ on several at once and only the leading one should decide: 2160p
    SDR beats 1080p HDR, but 2160p HDR beats 2160p SDR.  Codec is deliberately
    not an axis -- H.265 only beats H.264 at the same bitrate, and file size
    already stands in for bitrate.

    The axis名 comes back with the sign because the event that reports a
    deletion has to say which attribute decided it; recomputing the ladder at
    the call site would be a second copy of the rule.
    """
    axes = zip(_QUALITY_AXIS_NAMES, _quality_axes(challenger), _quality_axes(holder), strict=False)
    for name, mine, theirs in axes:
        if mine is None or theirs is None or mine == theirs:
            continue
        return (1 if mine > theirs else -1), name
    return 0, ""


def _verdict(rule: str, challenger: tuple[str, int], holder: tuple[str, int]) -> tuple[bool, str]:
    """Return whether ``challenger`` (name, size) displaces ``holder``, and why.

    A tie always goes to the holder.  Under the size rule that keeps the copy
    播放器 has already scanned and every .strm points at; under the quality rule
    it does the same once the attributes come out even.  ``"并列"`` is that
    last case: nothing separated the two files and the holder kept the spot by
    rule rather than by merit, which is worth saying out loud in the event.
    """
    if rule == "quality":
        delta, axis = _quality_verdict(challenger[0], holder[0])
        if delta:
            return delta > 0, axis
    if challenger[1] != holder[1]:
        return challenger[1] > holder[1], "体积"
    return False, "并列"


def _wins(rule: str, challenger: tuple[str, int], holder: tuple[str, int]) -> bool:
    return _verdict(rule, challenger, holder)[0]


def quality_summary(name: str) -> str:
    """Spell out what a filename claims on the quality axes, for the event text.

    Silence on an axis is dropped rather than guessed at -- the comparison
    treats it the same way, and a summary that invented "SDR" for every name
    that never said so would make two files look further apart than the rule
    considered them.
    """
    resolution, dynamic, depth = _quality_axes(name)
    parts = [
        next((token for token, rank in _RESOLUTION_RANK.items() if rank == resolution), ""),
        next((token for token, rank in _DYNAMIC_RANK.items() if rank == dynamic), ""),
        f"{depth}bit" if depth else "",
    ]
    return " · ".join(part for part in parts if part)


def size_label(size: int | None) -> str:
    """Same rounding the web UI uses, so one file never reads two sizes."""
    if not size or size <= 0:
        return "大小未知"
    value = float(size)
    unit = 0
    while value >= 1024 and unit < len(_SIZE_UNITS) - 1:
        value /= 1024
        unit += 1
    rendered = f"{value:.0f}" if value >= 10 or unit == 0 else f"{value:.1f}"
    return f"{rendered} {_SIZE_UNITS[unit]}"


def _decision_entry(name: str, size: int, origin: str) -> Dict[str, Any]:
    return {"name": name, "size": size, "origin": origin}


def decision_lines(decision: Dict[str, Any] | None) -> list[str]:
    """Turn one dedupe decision into the lines that go under the event headline.

    整理 deletes files, and the headline alone ("本次文件画质更好，已替换…")
    tells the person nothing they could check afterwards.  These lines name
    both sides, where each one sat, what it claimed, and which axis decided.
    """
    if not decision:
        return []
    lines = []
    for role, entry in (("留下", decision["kept"]), *(("删除", item) for item in decision["removed"])):
        origin = "媒体库" if entry["origin"] == "library" else "本次"
        quality = quality_summary(entry["name"])
        facts = " · ".join(part for part in (quality, size_label(entry["size"])) if part)
        lines.append(f"{role} {entry['name']}（{origin}）：{facts}")
    axis = decision.get("axis")
    if axis == "并列":
        lines.append("判定依据 两边分不出高下，按规则保留媒体库中已有的那份")
    elif axis:
        lines.append(f"判定依据 {axis}")
    return lines


class MediaNaming:
    """Build deterministic cloud folders and filenames for one pipeline task."""

    @classmethod
    def build(cls, cloud_file: CloudFile, task: Dict[str, Any], category: str, target_dir: str, metadata: Dict[str, Any] | None = None) -> Dict[str, str]:
        values = {**task, **(metadata or {})}
        identity = identity_title(task, values)
        base = "/" + (target_dir or "/Media").strip("/")
        safe_category = category if category in {"电影", "剧集", "动漫", "综艺"} else "剧集"
        extension = os.path.splitext(cloud_file.name)[1].lower()
        if extension not in VIDEO_EXTENSIONS:
            raise ValueError("任务文件不是支持的视频格式")

        target_folder = f"{base}/{safe_category}/{identity}"
        parts = [_safe_component(values.get("title") or task.get("title"))]
        year = _year_from(values)
        if year:
            parts.append(year)
        if task.get("media_kind") != "movie":
            season = int(task["season"])
            episode = int(task["episode"])
            target_folder += f"/Season {season}"
            parts.extend([f"S{season:02d}E{episode:02d}", f"第{episode}集"])
        parts.extend(_quality_tokens(cloud_file.name))
        new_name = ".".join(part for part in parts if part) + extension
        return {
            "targetFolder": target_folder,
            "fileName": new_name,
            "cloudPath": f"{target_folder}/{new_name}",
        }


class AutoOrganizer:
    """Task-scoped organizer. It never performs a recursive whole-drive scan."""

    @staticmethod
    def _occupant(
        items: list[CloudFile], new_name: str, recycled: set[str]
    ) -> CloudFile | None:
        """Return the file that really holds ``new_name`` in the destination.

        A row for a file this call has already recycled does not hold anything:
        115 keeps listing it for a moment, and reading that as an occupant
        aborts an organize whose new name happens to equal the name of the copy
        it just replaced -- the common case when two releases of one episode
        carry the same attributes.
        """
        return next(
            (item for item in items if item.name == new_name and item.id not in recycled),
            None,
        )

    @staticmethod
    def _same_media(
        items: list[CloudFile], task: Dict[str, Any], source_id: str
    ) -> list[CloudFile]:
        """Return the destination files that already hold this episode or movie.

        Matching is by the season/episode pair rather than by the whole
        filename, because two releases of one episode differ in their quality
        tokens: a name comparison alone lets the second copy in and the library
        ends up showing the episode twice.
        """
        wanted = None
        if task.get("media_kind") != "movie":
            wanted = (int(task["season"]), int(task["episode"]))
        rivals = []
        for item in items:
            if item.is_directory or item.id == source_id:
                continue
            if os.path.splitext(item.name)[1].lower() not in VIDEO_EXTENSIONS:
                continue
            if wanted is None:
                if is_movie_extra(item.name):
                    continue
                rivals.append(item)
            elif _episode_of(item.name) == wanted:
                rivals.append(item)
        return rivals

    @staticmethod
    async def _incoming_size(
        drive_client: Pan115Client, cloud_file: CloudFile, target_items: list[CloudFile]
    ) -> int:
        """Resolve the byte size of the file being organized.

        The pipeline carries a task's file id and path across restarts but not
        its size, so it has to be read back before anything is deleted on the
        strength of a comparison against it.
        """
        if cloud_file.size:
            return cloud_file.size
        for item in target_items:
            if item.id == cloud_file.id:
                return item.size
        parent = os.path.dirname(cloud_file.path) or "/"
        for item in await drive_client.list(parent, strict=True):
            if item.id == cloud_file.id:
                return item.size
        return 0

    @staticmethod
    async def _resume_intent(
        drive_client: Pan115Client,
        intent: Dict[str, Any],
        target_items: list[CloudFile],
        target_cid: str,
        side_effect_fence: Callable[[], None] | None,
    ) -> Dict[str, Any]:
        """Finish one journaled decision without recomputing or resubmitting it."""

        async def write(call: Callable[..., Awaitable[Any]], *args: Any) -> Any:
            if side_effect_fence is not None:
                side_effect_fence()
            value = await call(*args)
            if side_effect_fence is not None:
                side_effect_fence()
            return value

        source = intent["source"]
        target = intent["target"]
        if target["id"] in {item["id"] for item in intent["deletions"]}:
            raise ValueError("organizer_intent_invalid")
        source_parent = str(PurePosixPath(source["path"]).parent)
        source_items = (
            target_items if source_parent == intent["targetFolder"]
            else await drive_client.list(source_parent, strict=True)
        )
        observed = {item.id: item for item in [*target_items, *source_items]}

        def exact(item: CloudFile, evidence: Dict[str, Any]) -> bool:
            return file_evidence(item) == evidence

        target_item = next((item for item in target_items if item.id == target["id"]), None)
        named_target = next((item for item in target_items if item.name == target["name"]), None)
        if intent["keptExisting"] and (
            target_item is None or not exact(target_item, target)
        ):
            raise ValueError("organizer_target_changed")
        if named_target is not None and named_target.id != target["id"]:
            deletion = next(
                (item for item in intent["deletions"] if item["id"] == named_target.id),
                None,
            )
            if deletion is None or not exact(named_target, deletion):
                raise ValueError("organizer_target_changed")

        source_item = observed.get(source["id"])
        source_unchanged = False
        source_renamed = False
        if not intent["keptExisting"] and target_item is None:
            if source_item is None:
                raise ValueError("organizer_source_missing")
            renamed_path = f"{source_parent}/{target['name']}"
            source_unchanged = exact(source_item, source)
            source_renamed = file_evidence(source_item) == {
                **source, "name": target["name"], "path": renamed_path,
            }
            if not source_unchanged and not source_renamed:
                raise ValueError("organizer_source_changed")
        elif not intent["keptExisting"]:
            assert target_item is not None
            if not exact(target_item, target):
                raise ValueError("organizer_target_changed")

        for evidence in intent["deletions"]:
            item = observed.get(evidence["id"])
            if item is None:
                continue
            if not exact(item, evidence):
                raise ValueError("organizer_deletion_changed")
            parent_cid = target_cid if str(PurePosixPath(item.path).parent) == intent["targetFolder"] else None
            if parent_cid is None:
                await write(drive_client.delete_file_id, item.id)
            else:
                await write(drive_client.delete_file_id, item.id, parent_cid)

        if not intent["keptExisting"] and target_item is None:
            if source_unchanged and source["name"] != target["name"]:
                await write(drive_client.rename_file, source["id"], target["name"])
            await write(drive_client.move_file_id, source["id"], target_cid)
        drive_client.invalidate_directory_cache(target_cid)
        verified = await drive_client.list(intent["targetFolder"], strict=True, fresh=True)
        if not any(exact(item, target) for item in verified):
            raise ValueError("organizer_target_changed")
        return final_result(intent)

    async def organize_task_file(
        self,
        drive_client: Pan115Client,
        cloud_file: CloudFile,
        task: Dict[str, Any],
        category: str,
        target_dir: str = "/Media",
        metadata: Dict[str, Any] | None = None,
        rule: str = DEFAULT_ORGANIZE_DEDUPE_RULE,
        *,
        dry_run: bool = False,
        defer_move: bool = False,
        expected_plan: Dict[str, Any] | None = None,
        side_effect_fence: Callable[[], None] | None = None,
        prepared_intent: Dict[str, Any] | None = None,
        prepare_intent: Callable[[Dict[str, Any]], Dict[str, Any]] | None = None,
    ) -> Dict[str, Any]:
        """把一个 115 文件按标准目录改名并搬进媒体库。

        ``defer_move`` 只把最后那一次搬运交出去，改名、去重和冲突检查照旧在这里
        做完。同一个目标目录的一批任务这样可以共用一次 ``files/move``——写请求
        之间要隔 3 秒，一个整季包逐个搬就是 8 分钟纯等待。改名没法合并，115 的
        ``files/edit`` 一次只收一个文件。
        """
        naming = MediaNaming.build(cloud_file, task, category, target_dir, metadata)
        target_folder = naming["targetFolder"]
        new_name = naming["fileName"]

        async def write(call: Callable[..., Awaitable[Any]], *args: Any) -> Any:
            """Fence the task on both sides of one provider mutation."""
            if side_effect_fence is not None:
                side_effect_fence()
            value = await call(*args)
            if side_effect_fence is not None:
                side_effect_fence()
            return value

        if dry_run:
            # 预演一个字节都不许写，而 ensure_dir_id 会把整条目标路径建出来。
            # 目录不存在本身就是答案：库里没有这一集，正式跑的时候才去建。
            try:
                target_cid = await drive_client.get_dir_id(target_folder)
            except FileNotFoundError:
                target_cid = ""
            target_items = (
                await drive_client.list(target_folder, strict=True) if target_cid else []
            )
        else:
            target_cid = await write(drive_client.ensure_dir_id, target_folder)
            # The directory client only creates a path after an explicit
            # not-found response.  A malformed or unconfirmed lookup propagates
            # here and can never be mistaken for a missing directory.  `strict`
            # matters more here than anywhere else in this module: a listing
            # that silently came back empty would read as "no existing copy"
            # and let a duplicate through, and an empty one after a deletion
            # decision would be worse still.
            target_items = await drive_client.list(target_folder, strict=True)
        if prepared_intent is not None:
            if prepared_intent.get("targetFolder") != target_folder:
                raise ValueError("organizer_target_changed")
            return await self._resume_intent(
                drive_client, prepared_intent, target_items, target_cid, side_effect_fence,
            )
        conflict = next((item for item in target_items if item.name == new_name), None)
        if conflict and conflict.id == cloud_file.id:
            if prepare_intent is not None:
                raise ValueError("organizer_intent_missing")
            # A previous attempt already completed both rename and move.
            drive_client.invalidate_directory_cache(target_cid)
            return {
                "cloudPath": f"{target_folder}/{new_name}",
                "fileName": new_name,
                "targetFolder": target_folder,
            }

        rivals = self._same_media(target_items, task, cloud_file.id)
        removed: list[str] = []
        decision: Dict[str, Any] | None = None
        losers: list[CloudFile] = []
        best: CloudFile | None = None
        # 没有对手就没有比较，一路走到搬运——所以默认是「本次文件进库」。
        takes_over = True
        incoming_size = 0
        # 115 keeps showing a recycled file for a little while.  Every id this
        # call has just deleted is remembered so a ghost row cannot be mistaken
        # for a live file holding the destination name.
        recycled: set[str] = set()
        if rivals:
            incoming_size = await self._incoming_size(drive_client, cloud_file, target_items)
            if incoming_size <= 0:
                # Without a size there is no comparison, and without a
                # comparison there is nothing that justifies a deletion.
                raise FileExistsError(
                    f"目标已存在同集文件，且无法确定本次文件体积：{target_folder}/{new_name}"
                )
            # The incoming file is judged on the name it arrived with rather
            # than the one it is about to get: MediaNaming drops attributes it
            # has no token for, bit depth among them.
            incoming = (cloud_file.name, incoming_size)
            best = rivals[0]
            for rival in rivals[1:]:
                if _wins(rule, (rival.name, rival.size), (best.name, best.size)):
                    best = rival
            takes_over, axis = _verdict(rule, incoming, (best.name, best.size))
            # 判定和删除分成两步：先算完，再动手。预演正是在这两步之间返回，
            # 走的是同一段判定，所以「预演说会删这个」和「执行真的删了这个」
            # 不会分岔。
            #
            # A tie keeps the copy already in the library: it is the one 播放器
            # has scanned and the one the .strm files point at.
            losers = rivals if takes_over else [item for item in rivals if item.id != best.id]
            # Everything the caller needs to write a reviewable event: both
            # sides by name and size, and the axis that decided.  It is
            # assembled here because this is the only place that still has the
            # losing files -- a moment later they are in the recycle bin and
            # nothing but this record says how big they were.
            decision = {
                "rule": rule,
                "axis": axis,
                "kept": (
                    _decision_entry(cloud_file.name, incoming_size, "incoming")
                    if takes_over
                    else _decision_entry(best.name, best.size, "library")
                ),
                "removed": [
                    _decision_entry(item.name, item.size, "library") for item in losers
                ] + ([] if takes_over else [
                    _decision_entry(cloud_file.name, incoming_size, "incoming")
                ]),
            }
            removed = [item.path for item in losers]
            if not takes_over:
                removed.append(cloud_file.path)

        if expected_plan is not None:
            actual_cloud_path = best.path if not takes_over and best is not None else f"{target_folder}/{new_name}"
            if (removed != expected_plan.get("removed") or
                    decision != expected_plan.get("decision") or
                    actual_cloud_path != expected_plan.get("cloudPath") or
                    bool(not takes_over and best is not None) != bool(expected_plan.get("keptExisting"))):
                raise ValueError("去重结果已变化，请重新核对")

        if dry_run:
            # 预演到此为止。上面全是读操作，下面第一行就开始删。
            plan: Dict[str, Any] = {
                "dryRun": True,
                "cloudPath": f"{target_folder}/{new_name}",
                "fileName": new_name,
                "targetFolder": target_folder,
                "removed": removed,
                "decision": decision,
            }
            if not takes_over and best is not None:
                plan["cloudPath"] = best.path
                plan["fileName"] = best.name
                plan["keptExisting"] = True
            return plan

        if prepare_intent is not None:
            if incoming_size <= 0:
                incoming_size = await self._incoming_size(
                    drive_client, cloud_file, target_items,
                )
            if incoming_size <= 0:
                raise ValueError("organizer_source_missing")
            target_file = best if not takes_over and best is not None else cloud_file
            target_path = (
                best.path if not takes_over and best is not None
                else f"{target_folder}/{new_name}"
            )
            target_name = best.name if not takes_over and best is not None else new_name
            target_size = best.size if not takes_over and best is not None else incoming_size
            deletions = [file_evidence(item) for item in losers]
            if not takes_over:
                deletions.append(file_evidence(cloud_file, size=incoming_size))
            intent = prepare_intent({
                "schema": 1,
                "source": file_evidence(cloud_file, size=incoming_size),
                "target": file_evidence(
                    target_file, path=target_path, name=target_name, size=target_size,
                ),
                "targetFolder": target_folder,
                "rule": rule,
                "keptExisting": not takes_over,
                "decision": decision,
                "deletions": deletions,
                "removed": [item["path"] for item in deletions],
            })
            return await self._resume_intent(
                drive_client, intent, target_items, target_cid, side_effect_fence,
            )

        if not takes_over and best is not None:
            if side_effect_fence is not None and not all(
                isinstance(value, str) and value
                for value in (cloud_file.id, cloud_file.path, cloud_file.pickcode,
                              best.id, best.path, best.pickcode)
            ):
                raise ValueError("organizer_proof_incomplete")
            for loser in losers:
                await write(drive_client.delete_file_id, loser.id, target_cid)
            await write(drive_client.delete_file_id, cloud_file.id)
            drive_client.invalidate_directory_cache(target_cid)
            return {
                "cloudPath": best.path,
                "fileName": best.name,
                "targetFolder": target_folder,
                "cloudFileId": best.id,
                "pickcode": best.pickcode,
                "keptExisting": True,
                "removed": removed,
                "decision": decision,
                "organizerProof": {
                    "schema": 1,
                    "source": {
                        "id": cloud_file.id, "path": cloud_file.path,
                        "pickcode": cloud_file.pickcode,
                    },
                    "target": {
                        "id": best.id, "path": best.path, "pickcode": best.pickcode,
                    },
                    "targetFolder": target_folder,
                    "rule": rule,
                    "decision": decision,
                },
            }
        if rivals:
            for loser in losers:
                await write(drive_client.delete_file_id, loser.id, target_cid)
                recycled.add(loser.id)
            drive_client.invalidate_directory_cache(target_cid)
            target_items = [item for item in target_items if item.id not in recycled]
            conflict = self._occupant(target_items, new_name, recycled)

        if conflict:
            raise FileExistsError(f"目标文件已存在：{target_folder}/{new_name}")

        if cloud_file.name != new_name:
            await write(drive_client.rename_file, cloud_file.id, new_name)

        # A rename or a concurrent task must not allow us to blindly overwrite
        # the intended destination.  This is a single target-directory check,
        # never a recursive cloud-drive scan.
        drive_client.invalidate_directory_cache(target_cid)
        target_items = await drive_client.list(target_folder, strict=True)
        conflict = self._occupant(target_items, new_name, recycled)
        if conflict:
            if conflict.id != cloud_file.id:
                raise FileExistsError(f"目标文件已存在：{target_folder}/{new_name}")
            return {
                "cloudPath": f"{target_folder}/{new_name}",
                "fileName": new_name,
                "targetFolder": target_folder,
                "removed": removed,
                "decision": decision,
            }

        moved = {
            "cloudPath": f"{target_folder}/{new_name}",
            "fileName": new_name,
            "targetFolder": target_folder,
            "removed": removed,
            "decision": decision,
        }
        if defer_move:
            # 调用方拿一批同目标目录的任务合并搬运。到这里为止改名已经做完，
            # 文件带着最终的名字还留在临时目录里——``cloudPath`` 说的是它
            # **将要**在的地方，调用方必须先把 ``pendingMove`` 搬完再用它。
            moved["pendingMove"] = {
                "fileId": cloud_file.id,
                "targetCid": target_cid,
                # 改完名的文件还留在原目录里。调用方要拿这个路径把任务的
                # cloud_path 更新掉——「改完名、还没搬」中间崩一次，重跑时
                # 手里的旧名字就对不上盘里的文件了。
                "currentPath": f"{os.path.dirname(cloud_file.path)}/{new_name}",
            }
            return moved

        await write(drive_client.move_file_id, cloud_file.id, target_cid)
        # A following task must observe this move immediately when checking
        # for target-name conflicts, rather than reusing a pre-move listing.
        #
        # 只丢目录清单。路径到 cid 的映射（``dir-id:{path}``）不能跟着丢：
        # 往一个目录里搬文件改不了这个目录自己的 cid，丢了它下一集开头的
        # ensure_dir_id 必然落空，一整季就是每集多一次 115 读（1 秒）。
        drive_client.invalidate_directory_cache(target_cid)
        return moved
