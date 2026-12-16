"""Read-only comparison of journal-scoped STRM observations with an authoritative full scan.

This deliberately has no publication method. A scoped result alone never proves
the state of unobserved files, nor implies that a missing path is safe to delete.
"""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from time import perf_counter_ns

from app.contracts.assets import AssetObservation, FilesystemInventory
from app.services.filesystem_catalog.binding import verify_binding
from app.services.filesystem_catalog.reader import CatalogReadError, RootReader
from app.services.filesystem_catalog.scanner import FilesystemScanner


@dataclass(frozen=True, slots=True)
class ShadowResult:
    status: str
    reason: str | None = None
    changed: int = 0
    scoped_reads: int = 0
    full_reads: int = 0
    scoped_ns: int = 0
    full_ns: int = 0
    mismatches: int = 0


def _paths(changes: Iterable[str]) -> tuple[str, ...]:
    unique: set[str] = set()
    for raw in changes:
        path = PurePosixPath(raw)
        if (path.is_absolute() or str(path) != raw or ".." in path.parts or "\x00" in raw
                or len(path.parts) > 64 or path.suffix.lower() != ".strm"):
            # NFO changes can invalidate an arbitrary set of sibling assets.
            raise CatalogReadError("unbounded_shadow_scope")
        unique.add(raw)
        if len(unique) > 128:
            raise CatalogReadError("unbounded_shadow_scope")
    return tuple(sorted(unique))


def compare_strm_changes(
    root: Path, *, binding: dict, changes: Iterable[str],
    baseline: Mapping[str, AssetObservation],
    generation: Callable[[], object],
    signing_key: bytes | None,
    full_scan: Callable[[], FilesystemInventory] | None = None,
) -> ShadowResult:
    """Compare from a known prior view with one frozen post-change generation.

    The caller supplies journal-derived paths, the baseline view and a stable
    root/published-scan/binding/change-sequence fence. This function only reads.
    """
    try:
        paths = _paths(changes)
        if not paths:
            return ShadowResult("fallback", "no_shadow_scope")
        if not signing_key:
            return ShadowResult("fallback", "signing_key_unavailable")
        fence = generation()
        if fence is None:
            return ShadowResult("fallback", "generation_unavailable")
        started = perf_counter_ns()
        observations: dict[str, AssetObservation] = {}
        scanner = FilesystemScanner(root, signing_key=signing_key)
        with RootReader(root) as reader:
            verify_binding(reader, binding)
            for ref in paths:
                if reader.exists(ref):
                    value = scanner.observe_file(ref, binding=binding)
                    if value.ownership != "managed" or value.status != "verified" or value.identity is None:
                        return ShadowResult("fallback", "scoped_file_unverified")
                    observations[ref] = value
            verify_binding(reader, binding)
        scoped_ns = perf_counter_ns() - started
        if generation() != fence:
            return ShadowResult("fallback", "generation_changed")
        started = perf_counter_ns()
        full = full_scan() if full_scan else FilesystemScanner(root, signing_key=signing_key).scan()
        full_ns = perf_counter_ns() - started
        with RootReader(root) as reader:
            verify_binding(reader, binding)
        if generation() != fence:
            return ShadowResult("fallback", "generation_changed")
        if not full.complete or full.root != str(root.absolute()):
            return ShadowResult("fallback", "full_scan_unavailable")
    except CatalogReadError as exc:
        return ShadowResult("fallback", exc.reason)

    scoped = {ref: item for ref, item in baseline.items() if ref not in paths}
    scoped.update(observations)
    authoritative = {asset.path: asset for asset in full.assets}
    mismatch = sum(scoped.get(p) != authoritative.get(p) for p in scoped.keys() | authoritative.keys())
    return ShadowResult("different" if mismatch else "equivalent", changed=len(paths),
                        scoped_reads=len(observations), full_reads=len(full.assets),
                        scoped_ns=scoped_ns, full_ns=full_ns, mismatches=mismatch)
