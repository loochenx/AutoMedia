"""Narrow, manually approved HEAD evidence for missing size metadata.

The first request always targets AutoMedia's loopback ``/redirect`` endpoint,
so direct-link creation still runs through the existing account coordinator.
This module owns no provider client, never reads a response body, and never
persists URLs, pickcodes, signatures, credentials, or tokens.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import stat
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

from app.file_work import file_io
from app.services.filesystem_catalog.reader import CatalogReadError, RootReader
from app.services.strm_video_sizes import (
    EVIDENCE_TTL,
    MAX_INT64,
    MAX_STRM_BYTES,
    parse_video_pointer,
)

MAX_ALLOWLIST_BYTES = 64 * 1024
MAX_EXCEPTIONS = 4
HEAD_TIMEOUT_SECONDS = 15.0
HEAD_USER_AGENT = "AutoMedia-Video-Size-HEAD/1.0"
_DIGEST = re.compile(r"[0-9a-f]{64}")


class VideoSizeHeadExceptionError(ValueError):
    """A stable failure code that contains no request or provider secret."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class _HeadFailure(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _pairs(values: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in values:
        if key in result:
            raise VideoSizeHeadExceptionError("head_allowlist_invalid")
        result[key] = value
    return result


def _decode(raw: bytes) -> Any:
    try:
        return json.loads(
            raw,
            object_pairs_hook=_pairs,
            parse_constant=lambda _value: (_ for _ in ()).throw(ValueError()),
        )
    except VideoSizeHeadExceptionError:
        raise
    except (ValueError, UnicodeError, RecursionError):
        raise VideoSizeHeadExceptionError("head_allowlist_invalid") from None


def _valid_digest(value: Any) -> bool:
    return isinstance(value, str) and _DIGEST.fullmatch(value) is not None


def _valid_ref(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    path = PurePosixPath(value)
    return (
        bool(value)
        and not path.is_absolute()
        and bool(path.name)
        and path.suffix.lower() == ".strm"
        and str(path) == value
        and ".." not in path.parts
        and "\\" not in value
        and "\x00" not in value
        and not any(ord(char) < 32 or ord(char) == 127 for char in value)
    )


def _valid_context(value: Any) -> bool:
    return (
        isinstance(value, dict)
        and bool(value)
        and all(
            isinstance(key, str) and bool(key) and _valid_digest(item)
            for key, item in value.items()
        )
    )


def _read_allowlist(path: Path) -> dict[str, Any]:
    if not isinstance(path, Path):
        raise TypeError("allowlist_path_must_be_path")
    try:
        info = path.lstat()
    except FileNotFoundError:
        raise VideoSizeHeadExceptionError("head_exception_disabled") from None
    except OSError:
        raise VideoSizeHeadExceptionError("head_allowlist_unavailable") from None
    if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
        raise VideoSizeHeadExceptionError("head_allowlist_not_private")
    try:
        with RootReader(path.absolute().parent) as reader:
            raw = reader.read(path.name, MAX_ALLOWLIST_BYTES).data
    except CatalogReadError:
        raise VideoSizeHeadExceptionError("head_allowlist_unavailable") from None
    value = _decode(raw)
    expected = {
        "schema",
        "root_id",
        "binding_version",
        "account_context",
        "agent_binding_digest",
        "entries",
    }
    if (
        not isinstance(value, dict)
        or set(value) != expected
        or type(value.get("schema")) is not int
        or value.get("schema") != 1
    ):
        raise VideoSizeHeadExceptionError("head_allowlist_invalid")
    if (
        not isinstance(value.get("root_id"), str)
        or not value["root_id"]
        or type(value.get("binding_version")) is not int
        or value["binding_version"] < 1
        or not _valid_context(value.get("account_context"))
        or not _valid_digest(value.get("agent_binding_digest"))
    ):
        raise VideoSizeHeadExceptionError("head_allowlist_invalid")
    entries = value.get("entries")
    if not isinstance(entries, list) or not 1 <= len(entries) <= MAX_EXCEPTIONS:
        raise VideoSizeHeadExceptionError("head_allowlist_invalid")
    seen: set[str] = set()
    for entry in entries:
        if (
            not isinstance(entry, dict)
            or set(entry) != {"ref", "strm_sha256", "cloud_identity_digest"}
            or not _valid_ref(entry.get("ref"))
            or entry["ref"] in seen
            or not _valid_digest(entry.get("strm_sha256"))
            or not _valid_digest(entry.get("cloud_identity_digest"))
        ):
            raise VideoSizeHeadExceptionError("head_allowlist_invalid")
        seen.add(entry["ref"])
    return value


def _validate_report(
    root: Path, report: dict[str, Any], allowlist: dict[str, Any]
) -> dict[str, list[str]]:
    if not isinstance(report, dict):
        raise VideoSizeHeadExceptionError("head_report_invalid")
    if (
        type(report.get("schema")) is not int
        or report.get("schema") != 1
        or report.get("complete") is not False
        or report.get("scope_complete") is not False
        or report.get("root") != str(root.absolute())
        or report.get("root_id") != allowlist["root_id"]
        or report.get("binding_version") != allowlist["binding_version"]
        or report.get("account_context") != allowlist["account_context"]
        or report.get("agent_binding_digest") != allowlist["agent_binding_digest"]
    ):
        raise VideoSizeHeadExceptionError("head_report_context_mismatch")
    if not _valid_context(report.get("account_context")):
        raise VideoSizeHeadExceptionError("head_report_invalid")
    issues = report.get("issues")
    entries = report.get("entries")
    entry_times = report.get("entry_times")
    if not isinstance(issues, list) or not isinstance(entries, list) or not isinstance(entry_times, dict):
        raise VideoSizeHeadExceptionError("head_report_invalid")
    existing_refs = {
        entry.get("ref")
        for entry in entries
        if isinstance(entry, dict) and isinstance(entry.get("ref"), str)
    }
    reasons: dict[str, list[str]] = {}
    for issue in issues:
        if (
            not isinstance(issue, dict)
            or set(issue) != {"ref", "reason"}
            or not isinstance(issue.get("ref"), str)
            or not isinstance(issue.get("reason"), str)
        ):
            raise VideoSizeHeadExceptionError("head_report_invalid")
        if issue["ref"] == ".":
            raise VideoSizeHeadExceptionError("head_report_root_unstable")
        reasons.setdefault(issue["ref"], []).append(issue["reason"])
    for item in allowlist["entries"]:
        ref = item["ref"]
        if ref in existing_refs or ref in entry_times:
            raise VideoSizeHeadExceptionError("head_report_already_has_evidence")
        if reasons.get(ref) != ["source_file_missing"]:
            raise VideoSizeHeadExceptionError("head_exception_reason_not_allowed")
    return reasons


def _validate_inputs(root: Path, key: bytes, drive_ids: set[str]) -> tuple[bytes, frozenset[str]]:
    if not isinstance(root, Path):
        raise TypeError("root_must_be_path")
    if not isinstance(key, bytes) or len(key) < 32:
        raise ValueError("invalid_signing_key")
    if (
        not isinstance(drive_ids, set)
        or not drive_ids
        or any(not isinstance(item, str) or not item for item in drive_ids)
    ):
        raise ValueError("invalid_drive_ids")
    return bytes(key), frozenset(drive_ids)


def _redirect_origin(value: str) -> str:
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        raise VideoSizeHeadExceptionError("head_redirect_base_invalid") from None
    if (
        parts.scheme != "http"
        or parts.hostname != "127.0.0.1"
        or port != 11580
        or parts.username
        or parts.password
        or parts.path not in {"", "/"}
        or parts.query
        or parts.fragment
    ):
        raise VideoSizeHeadExceptionError("head_redirect_base_invalid")
    return "http://127.0.0.1:11580"


def _local_redirect_url(raw: bytes, base: str) -> str:
    # parse_video_pointer has already authenticated and structurally validated
    # all four fields. Re-encoding targets only the fixed loopback origin.
    try:
        parts = urlsplit(raw.decode("utf-8-sig").strip())
        query = parse_qs(parts.query, keep_blank_values=True)
        encoded = urlencode(
            [
                ("path", query["path"][0]),
                ("pickcode", query["pickcode"][0]),
                ("driveId", query["driveId"][0]),
                ("sig", query["sig"][0]),
            ]
        )
    except (KeyError, IndexError, UnicodeError, ValueError):
        raise VideoSizeHeadExceptionError("head_strm_invalid") from None
    return f"{base}/redirect?{encoded}"


def _cdn_url(location: str) -> str:
    try:
        parts = urlsplit(location)
        port = parts.port
        host = parts.hostname
    except ValueError:
        raise _HeadFailure("head_cdn_location_invalid") from None
    if (
        parts.scheme != "https"
        or not host
        or parts.username
        or parts.password
        or parts.fragment
        or port not in {None, 443}
    ):
        raise _HeadFailure("head_cdn_location_invalid")
    if host.lower() == "localhost" or host.lower().endswith(".localhost"):
        raise _HeadFailure("head_cdn_location_invalid")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        if not address.is_global:
            raise _HeadFailure("head_cdn_location_invalid")
    return location


def _single_header(response: httpx.Response, name: str) -> str | None:
    values = response.headers.get_list(name)
    if not values:
        return None
    if len(values) != 1:
        raise _HeadFailure("head_cdn_headers_invalid")
    return values[0].strip()


async def _probe_size(client: httpx.AsyncClient, local_url: str) -> int:
    headers = {"User-Agent": HEAD_USER_AGENT, "Accept-Encoding": "identity"}
    try:
        async with client.stream("HEAD", local_url, headers=headers) as response:
            if response.status_code not in {302, 303, 307, 308}:
                raise _HeadFailure("head_redirect_status_invalid")
            location = _single_header(response, "location")
            if location is None:
                raise _HeadFailure("head_redirect_location_missing")
            direct_url = _cdn_url(location)
        async with client.stream("HEAD", direct_url, headers=headers) as response:
            if response.status_code != 200:
                raise _HeadFailure("head_cdn_status_invalid")
            encoding = _single_header(response, "content-encoding")
            if encoding is not None and encoding.lower() != "identity":
                raise _HeadFailure("head_cdn_encoding_invalid")
            content_type = _single_header(response, "content-type")
            if content_type is not None:
                media_type = content_type.split(";", 1)[0].strip().lower()
                if (
                    media_type.startswith("text/")
                    or media_type == "application/json"
                    or media_type.endswith("+json")
                ):
                    raise _HeadFailure("head_cdn_content_type_invalid")
            length = _single_header(response, "content-length")
            if length is None or not re.fullmatch(r"[0-9]+", length):
                raise _HeadFailure("head_cdn_length_invalid")
            size = int(length)
            if not MAX_STRM_BYTES < size <= MAX_INT64:
                raise _HeadFailure("head_cdn_length_invalid")
            return size
    except _HeadFailure:
        raise
    except httpx.TimeoutException:
        raise _HeadFailure("head_request_timeout") from None
    except (httpx.RequestError, httpx.HTTPError):
        raise _HeadFailure("head_request_failed") from None


def _identity_digest(drive_id: str, pickcode: str) -> str:
    return _sha256((drive_id + "\x00" + pickcode).encode("utf-8"))


def merge_head_supplement(
    report: dict[str, Any], supplement: dict[str, Any], *, now: datetime
) -> dict[str, Any]:
    """Copy a partial collection and add only fresh successful HEAD evidence."""

    try:
        if (
            not isinstance(report, dict)
            or report.get("scope") != "selected"
            or report.get("complete") is not False
            or not isinstance(report.get("selected_refs"), list)
            or not isinstance(report.get("entries"), list)
            or not isinstance(report.get("entry_times"), dict)
            or not isinstance(report.get("issues"), list)
            or not isinstance(supplement, dict)
            or set(supplement) != {"entries", "entry_times", "audits"}
            or not isinstance(supplement["entries"], list)
            or not isinstance(supplement["entry_times"], dict)
            or not isinstance(supplement["audits"], list)
            or not isinstance(now, datetime)
            or now.tzinfo is None
        ):
            raise ValueError
        selected = report["selected_refs"]
        if len(selected) != len(set(selected)) or any(not _valid_ref(ref) for ref in selected):
            raise ValueError
        entries = {
            entry["ref"]: deepcopy(entry)
            for entry in report["entries"]
            if isinstance(entry, dict) and _valid_ref(entry.get("ref"))
        }
        if len(entries) != len(report["entries"]):
            raise ValueError
        times = deepcopy(report["entry_times"])
        reasons: dict[str, list[str]] = {}
        for issue in report["issues"]:
            if (
                not isinstance(issue, dict)
                or set(issue) != {"ref", "reason"}
                or not isinstance(issue.get("ref"), str)
                or not isinstance(issue.get("reason"), str)
            ):
                raise ValueError
            reasons.setdefault(issue["ref"], []).append(issue["reason"])

        supplemental_entries: dict[str, dict[str, Any]] = {}
        expected_fields = {
            "ref",
            "strm_sha256",
            "cloud_identity_digest",
            "strm_size_bytes",
            "video_size_bytes",
            "mtime",
        }
        for entry in supplement["entries"]:
            if (
                not isinstance(entry, dict)
                or set(entry) != expected_fields
                or not _valid_ref(entry.get("ref"))
                or entry["ref"] in supplemental_entries
                or not _valid_digest(entry.get("strm_sha256"))
                or not _valid_digest(entry.get("cloud_identity_digest"))
                or type(entry.get("strm_size_bytes")) is not int
                or not 0 < entry["strm_size_bytes"] <= MAX_STRM_BYTES
                or type(entry.get("video_size_bytes")) is not int
                or not MAX_STRM_BYTES < entry["video_size_bytes"] <= MAX_INT64
                or type(entry.get("mtime")) is not int
                or entry["mtime"] < 0
            ):
                raise ValueError
            supplemental_entries[entry["ref"]] = deepcopy(entry)
        if set(supplement["entry_times"]) != set(supplemental_entries):
            raise ValueError

        audit_by_ref: dict[str, dict[str, str]] = {}
        for audit in supplement["audits"]:
            if not isinstance(audit, dict) or not _valid_ref(audit.get("ref")):
                raise ValueError
            ref = audit["ref"]
            if ref in audit_by_ref:
                raise ValueError
            if audit.get("result") == "supplemented":
                if (
                    set(audit) != {"ref", "result", "reason", "observed_at"}
                    or audit.get("reason") != "head_verified"
                    or ref not in supplemental_entries
                ):
                    raise ValueError
            elif audit.get("result") == "missing":
                if (
                    set(audit) != {"ref", "result", "reason"}
                    or not isinstance(audit.get("reason"), str)
                    or re.fullmatch(r"head_[a-z0-9_]{1,80}", audit["reason"]) is None
                    or ref in supplemental_entries
                ):
                    raise ValueError
            else:
                raise ValueError
            if ref not in set(selected) or reasons.get(ref) != ["source_file_missing"]:
                raise ValueError
            audit_by_ref[ref] = deepcopy(audit)

        checked_now = now.astimezone(timezone.utc).timestamp()
        for ref, entry in supplemental_entries.items():
            if ref not in set(selected) or ref in entries or reasons.get(ref) != ["source_file_missing"]:
                raise ValueError
            raw_time = supplement["entry_times"][ref]
            if not isinstance(raw_time, dict) or set(raw_time) != {"observed_at", "expires_at"}:
                raise ValueError
            observed = datetime.fromisoformat(raw_time["observed_at"])
            expires = datetime.fromisoformat(raw_time["expires_at"])
            if observed.tzinfo is None or expires.tzinfo is None:
                raise ValueError
            observed_ts = observed.astimezone(timezone.utc).timestamp()
            expires_ts = expires.astimezone(timezone.utc).timestamp()
            if (
                not 0 < expires_ts - observed_ts <= EVIDENCE_TTL.total_seconds()
                or not observed_ts - 300 <= checked_now < expires_ts
                or audit_by_ref[ref].get("observed_at") != raw_time["observed_at"]
            ):
                raise ValueError
            entries[ref] = entry
            times[ref] = deepcopy(raw_time)

        successful = set(supplemental_entries)
        remaining_issues = [
            deepcopy(issue)
            for issue in report["issues"]
            if not (issue["ref"] in successful and issue["reason"] == "source_file_missing")
        ]
        complete_scope = not remaining_issues and set(entries) == set(selected)
        result = deepcopy(report)
        result["entries"] = [entries[ref] for ref in sorted(entries)]
        result["entry_times"] = {ref: times[ref] for ref in sorted(entries)}
        result["issues"] = remaining_issues
        result["scope_complete"] = complete_scope
        result["complete"] = False
        if isinstance(result.get("counts"), dict):
            result["counts"]["entries"] = len(entries)
            result["counts"]["issues"] = len(remaining_issues)
        return result
    except (KeyError, TypeError, ValueError, OverflowError):
        raise VideoSizeHeadExceptionError("head_supplement_invalid") from None


async def supplement_missing_sizes(
    root: Path,
    key: bytes,
    drive_ids: set[str],
    report: dict[str, Any],
    allowlist_path: Path,
    redirect_base: str = "http://127.0.0.1:11580",
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    """Return supplemental evidence without changing ``report`` or media.

    Invalid configuration, context, identity, or local-file state raises
    :class:`VideoSizeHeadExceptionError`. Network and remote-protocol failures
    are represented as redacted audit rows and produce no evidence entry.
    """

    frozen_key, frozen_drives = _validate_inputs(root, key, drive_ids)
    base = _redirect_origin(redirect_base)
    allowlist = await file_io(_read_allowlist, allowlist_path)
    if isinstance(report, dict) and report.get("scope") == "selected" and "selected_refs" in report:
        refs = report.get("selected_refs")
        if not isinstance(refs, list) or any(not _valid_ref(ref) for ref in refs):
            raise VideoSizeHeadExceptionError("head_report_invalid")
        selected = set(refs)
        allowlist = {**allowlist, "entries": [entry for entry in allowlist["entries"] if entry["ref"] in selected]}
    _validate_report(root, report, allowlist)
    if not set(allowlist["account_context"]).issubset(frozen_drives):
        raise VideoSizeHeadExceptionError("head_account_context_mismatch")

    result_entries: dict[str, dict[str, Any]] = {}
    entry_times: dict[str, dict[str, str]] = {}
    audits: list[dict[str, str]] = []
    initial: dict[str, tuple[bytes, int, int, str, str]] = {}

    try:
        with RootReader(root) as reader:
            if not reader.unchanged():
                raise VideoSizeHeadExceptionError("head_root_changed")
            for allowed in sorted(allowlist["entries"], key=lambda item: item["ref"]):
                ref = allowed["ref"]
                try:
                    current = await file_io(reader.read, ref, MAX_STRM_BYTES)
                    digest = _sha256(current.data)
                    pointer = parse_video_pointer(current.data, frozen_key, frozen_drives)
                except CatalogReadError:
                    raise VideoSizeHeadExceptionError("head_strm_invalid") from None
                identity = _identity_digest(pointer.drive_id, pointer.pickcode)
                if digest != allowed["strm_sha256"]:
                    raise VideoSizeHeadExceptionError("head_strm_hash_mismatch")
                if identity != allowed["cloud_identity_digest"]:
                    raise VideoSizeHeadExceptionError("head_cloud_identity_mismatch")
                if pointer.drive_id not in allowlist["account_context"]:
                    raise VideoSizeHeadExceptionError("head_account_context_mismatch")
                initial[ref] = (
                    current.data,
                    current.size,
                    current.mtime_ns,
                    digest,
                    identity,
                )

            timeout = httpx.Timeout(HEAD_TIMEOUT_SECONDS)
            async with httpx.AsyncClient(
                trust_env=False,
                follow_redirects=False,
                timeout=timeout,
                transport=transport,
            ) as client:
                for allowed in sorted(allowlist["entries"], key=lambda item: item["ref"]):
                    ref = allowed["ref"]
                    raw, strm_size, _mtime_ns, digest, identity = initial[ref]
                    try:
                        video_size = await _probe_size(client, _local_redirect_url(raw, base))
                        if video_size <= strm_size:
                            raise _HeadFailure("head_cdn_length_invalid")
                    except _HeadFailure as exc:
                        audits.append(
                            {"ref": ref, "result": "missing", "reason": exc.code}
                        )
                        continue

                    try:
                        after = await file_io(reader.read, ref, MAX_STRM_BYTES)
                        after_pointer = parse_video_pointer(
                            after.data, frozen_key, frozen_drives
                        )
                    except CatalogReadError:
                        raise VideoSizeHeadExceptionError("head_strm_changed") from None
                    unchanged = (
                        after.size == strm_size
                        and after.mtime_ns == initial[ref][2]
                        and _sha256(after.data) == digest
                        and _identity_digest(
                            after_pointer.drive_id, after_pointer.pickcode
                        )
                        == identity
                    )
                    if not unchanged:
                        raise VideoSizeHeadExceptionError("head_strm_changed")
                    observed = _utcnow()
                    observed_text = observed.isoformat()
                    expires_text = (observed + EVIDENCE_TTL).isoformat()
                    result_entries[ref] = {
                        "ref": ref,
                        "strm_sha256": digest,
                        "cloud_identity_digest": identity,
                        "strm_size_bytes": strm_size,
                        "video_size_bytes": video_size,
                        "mtime": after.mtime_ns // 1_000_000_000,
                    }
                    entry_times[ref] = {
                        "observed_at": observed_text,
                        "expires_at": expires_text,
                    }
                    audits.append(
                        {
                            "ref": ref,
                            "result": "supplemented",
                            "reason": "head_verified",
                            "observed_at": observed_text,
                        }
                    )
            if not reader.unchanged():
                raise VideoSizeHeadExceptionError("head_root_changed")
    except VideoSizeHeadExceptionError:
        raise
    except CatalogReadError:
        raise VideoSizeHeadExceptionError("head_root_unavailable") from None

    return {
        "entries": [result_entries[ref] for ref in sorted(result_entries)],
        "entry_times": {ref: entry_times[ref] for ref in sorted(entry_times)},
        "audits": audits,
    }
