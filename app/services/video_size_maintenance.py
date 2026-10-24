"""Plan, merge, and commit-check incremental video-size evidence.

This module is intentionally pure with respect to application state.  It reads
one bounded media root, writes nothing, owns no provider client, and never
publishes a candidate.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from app.services.filesystem_catalog.reader import CatalogReadError, FileRead, RootReader
from app.services.strm_video_sizes import (
    MAX_INT64,
    MAX_LOCAL_ENTRIES,
    MAX_STRM_BYTES,
    MAX_STRM_FILES,
    parse_video_pointer,
)
from app.services.video_size_publication import SizePublicationError, entry_validity

RENEWAL_WINDOW = timedelta(days=7)
MAX_SOURCE_JOB_IDS = 100
ENTRY_FIELDS = {
    "ref",
    "strm_sha256",
    "cloud_identity_digest",
    "strm_size_bytes",
    "video_size_bytes",
    "mtime",
}


class VideoSizeMaintenanceError(ValueError):
    """A stable diagnostic code containing no URL or provider identifier."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class MaintenancePlan:
    root: str
    selected_refs: frozenset[str]
    retired_refs: frozenset[str]
    current_refs: frozenset[str]
    retained_entries: tuple[dict[str, Any], ...]
    retained_times: dict[str, dict[str, str]]
    source_job_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _CurrentFile:
    read: FileRead
    sha256: str
    cloud_identity_digest: str


@dataclass(frozen=True, slots=True)
class _Report:
    entries: dict[str, dict[str, Any]]
    times: dict[str, dict[str, str]]
    intervals: dict[str, tuple[float, float]]
    source_job_ids: tuple[str, ...]


def _safe_ref(ref: object) -> bool:
    if not isinstance(ref, str) or not ref or len(ref) > 4096:
        return False
    path = PurePosixPath(ref)
    return (
        path.suffix.lower() == ".strm"
        and not path.is_absolute()
        and ".." not in path.parts
        and bool(path.name)
        and "\x00" not in ref
        and "\\" not in ref
        and all(ord(char) >= 32 and ord(char) != 127 for char in ref)
        and str(path) == ref
    )


def _positive_int(value: object, minimum: int = 1) -> bool:
    return type(value) is int and minimum <= value <= MAX_INT64


def _digest(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _identity(drive_id: str, pickcode: str) -> str:
    raw = (drive_id + "\x00" + pickcode).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _utc(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise VideoSizeMaintenanceError("maintenance_now_invalid")
    return value.astimezone(timezone.utc)


def _uuid(value: object) -> str:
    try:
        if not isinstance(value, str) or str(uuid.UUID(value)) != value:
            raise ValueError
        return value
    except ValueError:
        raise VideoSizeMaintenanceError("maintenance_source_jobs_invalid") from None


def _source_jobs(values: list[object], *, allow_trim: bool = False) -> tuple[str, ...]:
    if not allow_trim and len(values) > MAX_SOURCE_JOB_IDS:
        raise VideoSizeMaintenanceError("maintenance_source_jobs_invalid")
    result: list[str] = []
    for raw in values:
        value = _uuid(raw)
        if value in result:
            result.remove(value)
        result.append(value)
    return tuple(result[-MAX_SOURCE_JOB_IDS:])


def _report_source_jobs(value: dict[str, Any]) -> tuple[str, ...]:
    raw = value.get("source_job_ids", [])
    if not isinstance(raw, list) or len(raw) > MAX_SOURCE_JOB_IDS:
        raise VideoSizeMaintenanceError("maintenance_source_jobs_invalid")
    values: list[object] = list(raw)
    if value.get("job_id") is not None:
        values.append(value["job_id"])
    return _source_jobs(values, allow_trim=True)


def _copy_entry(value: dict[str, Any]) -> dict[str, Any]:
    return {field: value[field] for field in ENTRY_FIELDS}


def _validate_entry(value: object) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != ENTRY_FIELDS:
        raise VideoSizeMaintenanceError("maintenance_report_invalid")
    if (
        not _safe_ref(value.get("ref"))
        or not _digest(value.get("strm_sha256"))
        or not _digest(value.get("cloud_identity_digest"))
        or not _positive_int(value.get("strm_size_bytes"))
        or value["strm_size_bytes"] > MAX_STRM_BYTES
        or not _positive_int(value.get("video_size_bytes"))
        or value["video_size_bytes"] <= value["strm_size_bytes"]
        or not _positive_int(value.get("mtime"), 0)
    ):
        raise VideoSizeMaintenanceError("maintenance_report_invalid")
    return _copy_entry(value)


def _validate_report(
    value: object,
    root: str,
    *,
    require_full: bool,
    require_times: bool,
) -> _Report:
    try:
        issues = value.get("issues", []) if isinstance(value, dict) else None
        if (
            not isinstance(value, dict)
            or type(value.get("schema")) is not int
            or value.get("schema") != 1
            or value.get("root") != root
            or value.get("scope", "full") not in {"full", "selected"}
            or not isinstance(issues, list)
            or issues
        ):
            raise VideoSizeMaintenanceError("maintenance_report_invalid")
        if require_full and (
            value.get("scope", "full") != "full"
            or value.get("complete") is not True
            or value.get("scope_complete", True) is not True
            or value.get("selected_refs") is not None
        ):
            raise VideoSizeMaintenanceError("maintenance_report_invalid")
        raw_entries = value.get("entries")
        if not isinstance(raw_entries, list) or len(raw_entries) > MAX_STRM_FILES:
            raise VideoSizeMaintenanceError("maintenance_report_invalid")
        entries: dict[str, dict[str, Any]] = {}
        for raw_entry in raw_entries:
            entry = _validate_entry(raw_entry)
            ref = entry["ref"]
            if ref in entries:
                raise VideoSizeMaintenanceError("maintenance_report_invalid")
            entries[ref] = entry
        intervals = entry_validity(value, required=require_times)
        raw_times = value.get("entry_times")
        if raw_times is None:
            times = {
                ref: {
                    "observed_at": value["observed_at"],
                    "expires_at": value["expires_at"],
                }
                for ref in entries
            }
        else:
            times = {
                ref: {
                    "observed_at": raw_times[ref]["observed_at"],
                    "expires_at": raw_times[ref]["expires_at"],
                }
                for ref in entries
            }
        return _Report(entries, times, intervals, _report_source_jobs(value))
    except VideoSizeMaintenanceError:
        raise
    except (KeyError, TypeError, SizePublicationError):
        raise VideoSizeMaintenanceError("maintenance_report_invalid") from None


def _freeze_refs(value: set[str] | None, *, error: str = 'maintenance_retirements_invalid') -> frozenset[str]:
    if value is None:
        return frozenset()
    if not isinstance(value, set) or len(value) > MAX_STRM_FILES:
        raise VideoSizeMaintenanceError(error)
    frozen = frozenset(value)
    if any(not _safe_ref(ref) for ref in frozen):
        raise VideoSizeMaintenanceError(error)
    return frozen


def _read_current(
    root: Path, key: bytes, drive_ids: frozenset[str]
) -> dict[str, _CurrentFile]:
    current: dict[str, _CurrentFile] = {}
    try:
        with RootReader(root, max_entries=MAX_LOCAL_ENTRIES) as reader:
            issues: list[dict[str, str]] = []
            refs = [ref for ref in reader.files(issues) if ref.lower().endswith(".strm")]
            if issues or len(refs) > MAX_STRM_FILES or any(not _safe_ref(ref) for ref in refs):
                raise VideoSizeMaintenanceError("maintenance_scan_incomplete")
            for ref in refs:
                try:
                    read = reader.read(ref, MAX_STRM_BYTES)
                except CatalogReadError:
                    raise VideoSizeMaintenanceError("maintenance_scan_incomplete") from None
                try:
                    pointer = parse_video_pointer(read.data, key, drive_ids)
                except CatalogReadError:
                    raise VideoSizeMaintenanceError("maintenance_pointer_invalid") from None
                current[ref] = _CurrentFile(
                    read,
                    hashlib.sha256(read.data).hexdigest(),
                    _identity(pointer.drive_id, pointer.pickcode),
                )
            for ref, evidence in current.items():
                try:
                    read = reader.read(ref, MAX_STRM_BYTES)
                except CatalogReadError:
                    raise VideoSizeMaintenanceError("maintenance_scan_incomplete") from None
                if (
                    read.size != evidence.read.size
                    or read.mtime_ns != evidence.read.mtime_ns
                    or hashlib.sha256(read.data).hexdigest() != evidence.sha256
                ):
                    raise VideoSizeMaintenanceError("maintenance_scan_incomplete")
            if not reader.unchanged() or not reader.directories_unchanged():
                raise VideoSizeMaintenanceError("maintenance_scan_incomplete")
        return current
    except VideoSizeMaintenanceError:
        raise
    except (CatalogReadError, OSError):
        raise VideoSizeMaintenanceError("maintenance_scan_incomplete") from None


def _validate_inputs(root: Path, key: bytes, drive_ids: set[str]) -> frozenset[str]:
    if not isinstance(root, Path):
        raise TypeError("root_must_be_path")
    if not isinstance(key, bytes) or len(key) < 32:
        raise ValueError("invalid_signing_key")
    if not isinstance(drive_ids, set) or any(
        not isinstance(drive_id, str) or not drive_id for drive_id in drive_ids
    ):
        raise ValueError("invalid_drive_ids")
    return frozenset(drive_ids)


def plan_video_size_maintenance(
    root: Path,
    key: bytes,
    drive_ids: set[str],
    previous_report: dict[str, Any] | None,
    *,
    now: datetime,
    renew_all: bool = False,
    renew_refs: set[str] | None = None,
    confirmed_retirements: set[str] | None = None,
) -> MaintenancePlan:
    """Select only files whose trusted size evidence must be collected again."""

    frozen_drives = _validate_inputs(root, key, drive_ids)
    if type(renew_all) is not bool:
        raise ValueError("invalid_renew_all")
    checked_now = _utc(now).timestamp()
    confirmed = _freeze_refs(confirmed_retirements)
    forced = _freeze_refs(renew_refs, error='maintenance_renewals_invalid')
    root_name = str(root.absolute())
    if previous_report is None:
        previous = _Report({}, {}, {}, ())
    else:
        previous = _validate_report(
            previous_report,
            root_name,
            require_full=True,
            require_times=False,
        )
    current = _read_current(root, bytes(key), frozen_drives)
    current_refs = frozenset(current)
    if forced - current_refs:
        raise VideoSizeMaintenanceError('maintenance_renewal_target_missing')
    previous_refs = frozenset(previous.entries)
    retired = previous_refs - current_refs
    if retired - confirmed:
        raise VideoSizeMaintenanceError("maintenance_retirement_unconfirmed")
    if confirmed - retired:
        raise VideoSizeMaintenanceError("maintenance_retirements_invalid")
    if not current_refs:
        raise VideoSizeMaintenanceError("scope_empty")

    selected: set[str] = set()
    retained_entries: list[dict[str, Any]] = []
    retained_times: dict[str, dict[str, str]] = {}
    renewal_cutoff = checked_now + RENEWAL_WINDOW.total_seconds()
    for ref in sorted(current):
        evidence = current[ref]
        old = previous.entries.get(ref)
        if old is None:
            selected.add(ref)
            continue
        changed = any(
            (
                old["strm_sha256"] != evidence.sha256,
                old["strm_size_bytes"] != evidence.read.size,
                old["mtime"] != evidence.read.mtime_ns // 1_000_000_000,
                old["cloud_identity_digest"] != evidence.cloud_identity_digest,
            )
        )
        expires = previous.intervals.get(ref, (0.0, 0.0))[1]
        if renew_all or ref in forced or changed or expires <= renewal_cutoff:
            selected.add(ref)
        else:
            retained_entries.append(_copy_entry(old))
            retained_times[ref] = dict(previous.times[ref])

    return MaintenancePlan(
        root=root_name,
        selected_refs=frozenset(selected),
        retired_refs=frozenset(retired),
        current_refs=current_refs,
        retained_entries=tuple(retained_entries),
        retained_times=retained_times,
        source_job_ids=previous.source_job_ids,
    )


def _validate_context(context: object) -> dict[str, Any]:
    if not isinstance(context, dict):
        raise VideoSizeMaintenanceError("maintenance_context_invalid")
    required = {"root_id", "binding_version", "job_id", "account_context"}
    if not required <= set(context):
        raise VideoSizeMaintenanceError("maintenance_context_invalid")
    account = context["account_context"]
    if (
        not isinstance(context["root_id"], str)
        or not context["root_id"]
        or not _positive_int(context["binding_version"])
        or not isinstance(account, dict)
        or not account
        or any(
            not isinstance(name, str)
            or not name
            or not _digest(digest)
            for name, digest in account.items()
        )
    ):
        raise VideoSizeMaintenanceError("maintenance_context_invalid")
    try:
        job_id = _uuid(context["job_id"])
    except VideoSizeMaintenanceError:
        raise VideoSizeMaintenanceError("maintenance_context_invalid") from None
    return {
        "root_id": context["root_id"],
        "binding_version": context["binding_version"],
        "job_id": job_id,
        "account_context": dict(account),
    }


def _validate_plan(plan: object) -> MaintenancePlan:
    if not isinstance(plan, MaintenancePlan):
        raise VideoSizeMaintenanceError("maintenance_plan_invalid")
    ref_sets = (plan.selected_refs, plan.retired_refs, plan.current_refs)
    if (
        any(not isinstance(refs, frozenset) or len(refs) > MAX_STRM_FILES for refs in ref_sets)
        or any(not _safe_ref(ref) for refs in ref_sets for ref in refs)
        or not isinstance(plan.root, str)
        or not Path(plan.root).is_absolute()
        or ".." in Path(plan.root).parts
        or "\x00" in plan.root
        or plan.selected_refs - plan.current_refs
        or plan.retired_refs & plan.current_refs
        or not isinstance(plan.retained_entries, tuple)
        or not isinstance(plan.retained_times, dict)
        or not isinstance(plan.source_job_ids, tuple)
        or len(plan.source_job_ids) > MAX_SOURCE_JOB_IDS
    ):
        raise VideoSizeMaintenanceError("maintenance_plan_invalid")
    try:
        if _source_jobs(list(plan.source_job_ids)) != plan.source_job_ids:
            raise VideoSizeMaintenanceError("maintenance_plan_invalid")
    except VideoSizeMaintenanceError:
        raise VideoSizeMaintenanceError("maintenance_plan_invalid") from None
    return plan


def merge_video_size_report(
    plan: MaintenancePlan,
    collected_report: dict[str, Any] | None,
    *,
    context: dict[str, Any],
) -> dict[str, Any]:
    """Merge one exact collection result with retained, unexpired evidence."""

    plan = _validate_plan(plan)
    if not plan.current_refs:
        raise VideoSizeMaintenanceError("scope_empty")
    checked_context = _validate_context(context)
    retained_entries = {entry["ref"]: _validate_entry(entry) for entry in plan.retained_entries}
    if (
        len(retained_entries) != len(plan.retained_entries)
        or set(retained_entries) != set(plan.retained_times)
    ):
        raise VideoSizeMaintenanceError("maintenance_plan_invalid")
    if set(retained_entries) & set(plan.selected_refs):
        raise VideoSizeMaintenanceError("maintenance_plan_invalid")
    if (set(retained_entries) | set(plan.selected_refs)) != set(plan.current_refs):
        raise VideoSizeMaintenanceError("maintenance_plan_invalid")

    collected_entries: dict[str, dict[str, Any]] = {}
    collected_times: dict[str, dict[str, str]] = {}
    collected_sources: tuple[str, ...] = ()
    if collected_report is None:
        if plan.selected_refs:
            raise VideoSizeMaintenanceError("maintenance_collection_required")
    else:
        collected = _validate_report(
            collected_report,
            plan.root,
            require_full=False,
            require_times=True,
        )
        scope = collected_report.get("scope", "full")
        if collected_report.get("scope_complete") is not True:
            raise VideoSizeMaintenanceError("maintenance_collection_invalid")
        if scope == "selected":
            raw_selected = collected_report.get("selected_refs")
            if (
                not isinstance(raw_selected, list)
                or any(not _safe_ref(ref) for ref in raw_selected)
            ):
                raise VideoSizeMaintenanceError("maintenance_collection_invalid")
            selected_set = set(raw_selected)
            if (
                len(raw_selected) != len(selected_set)
                or selected_set != set(plan.selected_refs)
                or set(collected.entries) != set(plan.selected_refs)
                or collected_report.get("complete") is not False
            ):
                raise VideoSizeMaintenanceError("maintenance_collection_invalid")
        elif scope == "full":
            if (
                collected_report.get("complete") is not True
                or collected_report.get("selected_refs") is not None
                or set(collected.entries) != set(plan.current_refs)
            ):
                raise VideoSizeMaintenanceError("maintenance_collection_invalid")
            retained_entries = {}
        else:  # pragma: no cover - rejected by _validate_report
            raise VideoSizeMaintenanceError("maintenance_collection_invalid")
        collected_entries = collected.entries
        collected_times = collected.times
        collected_sources = collected.source_job_ids

    entries = {**retained_entries, **collected_entries}
    times = {**plan.retained_times, **collected_times}
    if set(entries) != set(plan.current_refs) or set(times) != set(plan.current_refs):
        raise VideoSizeMaintenanceError("maintenance_collection_invalid")
    if not entries:
        raise VideoSizeMaintenanceError("scope_empty")
    try:
        intervals = {
            ref: entry_validity(
                {
                    "observed_at": value["observed_at"],
                    "expires_at": value["expires_at"],
                    "entries": [{"ref": ref}],
                }
            )[ref]
            for ref, value in times.items()
        }
    except (KeyError, TypeError, SizePublicationError):
        raise VideoSizeMaintenanceError("maintenance_plan_invalid") from None
    observed = min(start for start, _end in intervals.values())
    expires = min(end for _start, end in intervals.values())
    source_job_ids = _source_jobs(
        [*plan.source_job_ids, *collected_sources, checked_context["job_id"]],
        allow_trim=True,
    )
    return {
        "schema": 1,
        "root": plan.root,
        "observed_at": datetime.fromtimestamp(observed, timezone.utc).isoformat(),
        "expires_at": datetime.fromtimestamp(expires, timezone.utc).isoformat(),
        "scope": "full",
        "scope_complete": True,
        "selected_refs": None,
        "complete": True,
        "entries": [entries[ref] for ref in sorted(entries)],
        "entry_times": {ref: dict(times[ref]) for ref in sorted(times)},
        "issues": [],
        "source_job_ids": list(source_job_ids),
        **checked_context,
    }


def validate_current_video_sizes(
    root: Path,
    key: bytes,
    drive_ids: set[str],
    report: dict[str, Any],
) -> None:
    """Fail unless a full report still exactly describes the bounded local root."""

    frozen_drives = _validate_inputs(root, key, drive_ids)
    root_name = str(root.absolute())
    parsed = _validate_report(report, root_name, require_full=True, require_times=False)
    current = _read_current(root, bytes(key), frozen_drives)
    if not current:
        raise VideoSizeMaintenanceError("scope_empty")
    if set(parsed.entries) != set(current):
        raise VideoSizeMaintenanceError("maintenance_current_changed")
    for ref, evidence in current.items():
        entry = parsed.entries[ref]
        if (
            entry["strm_sha256"] != evidence.sha256
            or entry["strm_size_bytes"] != evidence.read.size
            or entry["mtime"] != evidence.read.mtime_ns // 1_000_000_000
            or entry["cloud_identity_digest"] != evidence.cloud_identity_digest
        ):
            raise VideoSizeMaintenanceError("maintenance_current_changed")
