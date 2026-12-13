"""Compare the 115 media folder against the local STRM tree.

The cloud folder is the authority here, not the database and not the disk.
Every video file under the configured ``targetDir`` should have exactly one
``.strm`` beside it locally; a local ``.strm`` with no video behind it is dead
weight that 播放器 still lists as a playable episode.  Rebuilding from the cloud
therefore repairs three things the existing sweep cannot: files this service
never wrote, files whose cloud path moved, and files that are simply missing.

Nothing here writes to the media tree — a plan is data.  Deciding to act on it
is the caller's job.
"""

from dataclasses import dataclass, field
from collections import deque
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Set

from app.services.organizer import VIDEO_EXTENSIONS
from app.services.pan115 import CloudFile
from app.services.strm import build_strm_url, parse_redirect_url
from app.services.filesystem_catalog.reader import CatalogReadError, FileRead, RootReader
from app.services.filesystem_catalog.scanner import filename_episode
from app.services.strm_orphans import orphan_fingerprint

# What the plan says should happen to one local path.
ACTION_IDENTICAL = "identical"   # already correct, leave it alone
ACTION_REWRITE = "rewrite"       # ours, but the URL changed
ACTION_TAKEOVER = "takeover"     # written by another tool, we would claim it
ACTION_CREATE = "create"         # no local file yet

ORPHAN_MISSING = "missing_cloud_file"  # our URL shape, cloud file is gone
ORPHAN_RELOCATED = "relocated"         # cloud file exists, under a new local name
ORPHAN_FOREIGN = "foreign"             # another tool's file, unknown target

# What a write run is allowed to touch.  Repairing a file this service wrote
# and claiming one another tool wrote are different decisions with different
# blast radii, so taking over is never part of the default set.
MAX_PLAN_EVIDENCE_BYTES = 64 * 1024 * 1024

APPLY_SAFE = frozenset({ACTION_REWRITE, ACTION_CREATE})
APPLY_TAKEOVER = frozenset({ACTION_REWRITE, ACTION_CREATE, ACTION_TAKEOVER})


@dataclass
class StrmPlanEntry:
    cloud_path: str
    local_path: Path
    content: str
    action: str
    expected: FileRead | None = None


@dataclass
class StrmPlan:
    entries: List[StrmPlanEntry] = field(default_factory=list)
    orphans: List[Dict[str, str]] = field(default_factory=list)
    # Two cloud videos that differ only by container map onto one .strm; acting
    # on either would silently drop the other, so they are reported, not chosen.
    conflicts: List[Dict[str, str]] = field(default_factory=list)
    skipped_no_pickcode: int = 0
    skipped_episode_mismatch: int = 0

    def counts(self) -> Dict[str, int]:
        tally = {
            ACTION_IDENTICAL: 0, ACTION_REWRITE: 0,
            ACTION_TAKEOVER: 0, ACTION_CREATE: 0,
        }
        for entry in self.entries:
            tally[entry.action] += 1
        tally["orphan"] = len(self.orphans)
        tally["conflict"] = len(self.conflicts)
        return tally


async def walk_cloud_entries(
    client: Any,
    root: str,
    *,
    on_directory: Optional[Callable[[int, str], Awaitable[None]]] = None,
    max_directories: int = 5000,
    excluded_roots: Optional[Set[str]] = None,
) -> List[CloudFile]:
    """Every file under ``root``, found by listing one directory at a time.

    115's own recursive export endpoint answers 200 with an empty body, so the
    walk is the only way to get the pickcodes this plan is built from.  Listing
    runs at read priority, well behind playback in the guard's queue.

    Directories are descended into but not returned; everything else comes back
    regardless of extension, because a caller sweeping the temp directory has
    to account for the subtitles and stray ``.txt`` files too.
    """
    pending = deque([root.rstrip("/") or "/"])
    excluded = {path.rstrip("/") for path in (excluded_roots or set())}
    seen: Set[str] = set()
    entries: List[CloudFile] = []
    visited = 0
    while pending:
        path = pending.popleft()
        if path in seen:
            continue
        seen.add(path)
        if visited >= max_directories:
            raise RuntimeError(f"云端目录超过 {max_directories} 个，已停止遍历")
        # strict: an empty listing must mean "empty", never "the call failed" —
        # the difference decides whether local files are called orphans.
        items = await client.list(path, strict=True)
        visited += 1
        for item in items:
            if item.is_directory:
                if item.path.rstrip("/") not in excluded:
                    pending.append(item.path)
            else:
                entries.append(item)
                if len(entries) > 100000:
                    raise RuntimeError("云端文件超过 100000 个，已停止遍历")
        if on_directory:
            await on_directory(visited, path)
    return entries


async def walk_cloud(
    client: Any,
    root: str,
    *,
    on_directory: Optional[Callable[[int, str], Awaitable[None]]] = None,
    max_directories: int = 5000,
) -> List[CloudFile]:
    """Every video file under ``root``."""
    entries = await walk_cloud_entries(
        client, root, on_directory=on_directory, max_directories=max_directories,
    )
    return [e for e in entries if Path(e.name).suffix.lower() in VIDEO_EXTENSIONS]


def _episode_folder_mismatch(relative: Path) -> bool:
    """A directory named like an episode video may also contain unrelated files."""
    for parent in relative.parents:
        if parent.suffix.lower() not in VIDEO_EXTENSIONS:
            continue
        try:
            coordinate = filename_episode(parent.stem)
        except CatalogReadError:
            # A multi-episode pack does not constrain its children to one episode.
            continue
        if coordinate is not None:
            try:
                if filename_episode(relative.stem) != coordinate:
                    return True
            except CatalogReadError:
                return True
    return False


def build_plan(
    cloud_files: List[CloudFile],
    *,
    target_root: str,
    local_root: Path,
    base_url: str,
    drive_id: str,
    orphan_root: Optional[Path] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
    max_evidence_bytes: int = MAX_PLAN_EVIDENCE_BYTES,
) -> StrmPlan:
    """Diff ``cloud_files`` against the local tree under ``local_root``.

    ``orphan_root`` narrows the orphan scan for a run that only walked part of
    the cloud folder.  It has to: a scoped walk knows nothing about the rest of
    the library, and scanning the whole tree would report every file outside
    the scope as having no cloud file behind it.
    """
    prefix = "/" + target_root.strip("/")
    resolved_root = local_root.resolve()
    plan = StrmPlan()
    expected: Dict[Path, str] = {}
    evidence_bytes = 0

    def account(size: int) -> None:
        nonlocal evidence_bytes
        evidence_bytes += size
        if evidence_bytes > max_evidence_bytes:
            raise CatalogReadError("plan_limit_exceeded")

    for item in cloud_files:
        if cancel_check and cancel_check():
            raise CatalogReadError("scan_cancelled")
        if not item.pickcode:
            # Without a pickcode the redirect cannot resolve the file, and a
            # .strm that 404s is worse than one that does not exist.
            plan.skipped_no_pickcode += 1
            continue
        if not item.path.startswith(prefix + "/"):
            continue
        relative = item.path[len(prefix):].lstrip("/")
        local_path = (local_root / relative).with_suffix(".strm")
        if resolved_root not in local_path.resolve().parents:
            continue
        if local_path in expected:
            plan.conflicts.append({
                "path": str(local_path),
                "cloudPath": item.path,
                "otherCloudPath": expected[local_path],
            })
            continue
        expected[local_path] = item.path
        # Retain the cloud mapping for orphan detection even when writes are blocked.
        if _episode_folder_mismatch(Path(relative)):
            plan.skipped_episode_mismatch += 1
            continue
        content = build_strm_url(base_url, item.path, item.pickcode, drive_id)
        action, observed = _classify_with_evidence(local_path, content)
        account(len(content.encode("utf-8")) + (observed.size if observed else 0)
                + len(str(local_path).encode("utf-8")) + len(item.path.encode("utf-8")))
        plan.entries.append(StrmPlanEntry(
            cloud_path=item.path,
            local_path=local_path,
            content=content,
            action=action, expected=observed,
        ))

    cloud_paths = set(expected.values())
    scan_root = orphan_root or local_root
    if not scan_root.is_dir():
        return plan
    for path in bounded_strm_files(scan_root, cancel_check=cancel_check):
        if path in expected:
            continue
        orphan = {"path": str(path), **_orphan_detail(path, cloud_paths, local_root)}
        account(sum(len(value.encode("utf-8")) for value in orphan.values()))
        plan.orphans.append(orphan)
    return plan


def bounded_strm_files(root: Path, *, cancel_check: Optional[Callable[[], bool]] = None,
                       max_entries: int = 100000) -> list[Path]:
    """Enumerate a complete bounded tree before a maintenance task writes."""
    issues: list[dict[str, str]] = []
    with RootReader(root.absolute(), max_entries=max_entries, cancel_check=cancel_check) as reader:
        refs = reader.files(issues)
    blocking = next((issue for issue in issues if issue["reason"] != "symlink_not_followed"), None)
    if blocking:
        raise CatalogReadError(blocking["reason"])
    return [root / ref for ref in sorted(refs) if Path(ref).suffix.lower() == ".strm"]


def _classify_with_evidence(local_path: Path, content: str) -> tuple[str, FileRead | None]:
    try:
        with RootReader(local_path.parent.absolute()) as reader:
            observed = reader.read(local_path.name, 65536)
    except (OSError, CatalogReadError):
        return (ACTION_CREATE if not local_path.exists() else ACTION_TAKEOVER), None
    try:
        current = observed.data.decode("utf-8").strip()
    except UnicodeDecodeError:
        return ACTION_TAKEOVER, observed
    if current == content:
        return ACTION_IDENTICAL, observed
    return (ACTION_REWRITE if parse_redirect_url(current) else ACTION_TAKEOVER), observed


def _orphan_detail(path: Path, cloud_paths: Set[str], root: Path) -> Dict[str, str]:
    """Say why a local file has no cloud file behind it, as far as we can tell.

    Only our own URL shape carries a cloud path we can check.  Another tool's
    .strm may well point at a working file outside our media folder, so it is
    reported as unverified rather than presented as safe to delete.
    """
    try:
        with RootReader(root.absolute()) as reader:
            observed = reader.read(path.relative_to(root).as_posix(), 65536)
        current = observed.data.decode("utf-8").strip()
    except (OSError, ValueError):
        return {"cloudPath": "", "reason": ORPHAN_FOREIGN}
    proof = {"fingerprint_json": orphan_fingerprint(observed)}
    params = parse_redirect_url(current)
    if not params:
        return {"cloudPath": "", "reason": ORPHAN_FOREIGN, **proof}
    cloud_path = params[0]
    # Still in the cloud set means the file is fine but now lives under a
    # different local name — the plan creates that one, so this copy is a
    # leftover and deleting it is the safest case of the three.
    return {
        "cloudPath": cloud_path,
        "reason": ORPHAN_RELOCATED if cloud_path in cloud_paths else ORPHAN_MISSING,
        **proof,
    }
