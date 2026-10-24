#!/usr/bin/env python3
"""Build a read-only R4 identity repair preview from frozen local evidence.

The tool never opens the media root and never changes NFO, STRM, database, or
cloud state.  Its output is a proposal whose preconditions must be checked
again by a future, separately reviewed apply operation.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
from typing import Any


class PreviewError(ValueError):
    """A stable validation failure safe to show in an operator report."""


_SHA256 = re.compile(r"[0-9a-f]{64}")
_FOLDER_ID = re.compile(r"\{tmdb-(\d+)\}", re.IGNORECASE)
_EPISODE = re.compile(r"S\d{1,3}E\d{1,4}", re.IGNORECASE)
_SEASON = re.compile(r"Season\s+\d+", re.IGNORECASE)


def _object(value: Any, code: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise PreviewError(code)
    return value


def _list(value: Any, code: str) -> list[Any]:
    if not isinstance(value, list):
        raise PreviewError(code)
    return value


def _safe_ref(value: Any, suffix: str, code: str) -> str:
    if not isinstance(value, str):
        raise PreviewError(code)
    path = PurePosixPath(value)
    if path.is_absolute() or ".." in path.parts or not path.parts or path.suffix.lower() != suffix:
        raise PreviewError(code)
    return path.as_posix()


def _digest(value: Any, code: str) -> str:
    if not isinstance(value, str) or _SHA256.fullmatch(value) is None:
        raise PreviewError(code)
    return value


def _positive_ids(nfo: dict[str, Any], code: str) -> set[int]:
    values: list[Any] = [nfo.get("tmdbid")]
    for item in _list(nfo.get("uniqueids", []), code):
        row = _object(item, code)
        if str(row.get("type", "")).lower() == "tmdb":
            values.append(row.get("value"))
    result: set[int] = set()
    for value in values:
        if value is None or str(value).strip() == "":
            continue
        try:
            number = int(str(value))
        except ValueError as exc:
            raise PreviewError(code) from exc
        if number <= 0:
            raise PreviewError(code)
        result.add(number)
    if not result:
        raise PreviewError(code)
    return result


def _one_by_path(rows: list[Any], code: str, *, key: str = "path") -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for value in rows:
        row = _object(value, code)
        path = _safe_ref(row.get(key), ".strm", code)
        if path in result:
            raise PreviewError(code)
        result[path] = row
    return result


def build_preview(
    snapshot: dict[str, Any],
    ledger: dict[str, Any],
    *,
    snapshot_sha256: str,
    ledger_sha256: str,
    generated_at: str | None = None,
) -> dict[str, Any]:
    """Validate frozen inputs and return proposals without touching media files."""
    snapshot_root = _object(snapshot.get("root"), "snapshot_root_invalid")
    scan = _object(snapshot.get("scan"), "snapshot_scan_invalid")
    ledger_root = _object(ledger.get("root"), "ledger_root_invalid")
    ledger_snapshot = _object(ledger.get("snapshot"), "ledger_snapshot_invalid")
    ledger_scan = _object(ledger_snapshot.get("scan"), "ledger_snapshot_invalid")
    if ledger.get("schema_version") != 2:
        raise PreviewError("ledger_schema_unsupported")
    root_keys = ("id", "path", "binding_version", "published_scan_id")
    if any(snapshot_root.get(key) != ledger_root.get(key) for key in root_keys):
        raise PreviewError("root_binding_mismatch")
    if snapshot_root.get("path") != "/media" or snapshot_root.get("health") != "healthy":
        raise PreviewError("root_not_eligible")
    _digest(snapshot_root.get("marker_sha256"), "root_marker_invalid")
    if any(not isinstance(snapshot_root.get(key), int) for key in ("device", "inode", "change_seq")):
        raise PreviewError("root_binding_invalid")
    if scan.get("status") != "published" or snapshot_root.get("published_scan_id") != scan.get("id"):
        raise PreviewError("snapshot_not_published")
    if scan.get("root_id") != snapshot_root.get("id") or scan.get("binding_version") != snapshot_root.get("binding_version"):
        raise PreviewError("scan_binding_mismatch")
    frozen_scan = {
        "id": scan.get("id"),
        "status": scan.get("status"),
        "finished_at": scan.get("finished_at"),
        "strm_count": scan.get("strm_count"),
        "nfo_count": scan.get("nfo_count"),
    }
    if any(ledger_scan.get(key) != value for key, value in frozen_scan.items()):
        raise PreviewError("ledger_snapshot_stale")
    if ledger_snapshot.get("captured_at") != snapshot.get("captured_at"):
        raise PreviewError("ledger_snapshot_stale")

    issue_paths: list[str] = []
    for value in _list(snapshot.get("issues"), "snapshot_issues_invalid"):
        issue = _object(value, "snapshot_issues_invalid")
        if issue.get("reason") != "identity_conflict":
            continue
        issue_paths.append(_safe_ref(issue.get("path"), ".strm", "snapshot_issue_path_invalid"))
    if len(issue_paths) != len(set(issue_paths)) or not issue_paths:
        raise PreviewError("snapshot_issue_set_invalid")
    snapshot_entries = _one_by_path(_list(snapshot.get("entries"), "snapshot_entries_invalid"), "snapshot_entry_path_invalid")
    ledger_entries = _one_by_path(
        _list(ledger.get("entries"), "ledger_entries_invalid"),
        "ledger_entry_path_invalid",
        key="relative_path",
    )
    expected = set(issue_paths)
    if set(snapshot_entries) != expected or set(ledger_entries) != expected:
        raise PreviewError("conflict_path_set_mismatch")
    counts = _object(ledger.get("counts"), "ledger_counts_invalid")
    if counts.get("local_identity_conflicts") != len(expected):
        raise PreviewError("ledger_counts_mismatch")
    nfos = _object(snapshot.get("nfos"), "snapshot_nfos_invalid")

    proposals: list[dict[str, Any]] = []
    for ref in sorted(expected):
        path = PurePosixPath(ref)
        snap = snapshot_entries[ref]
        row = ledger_entries[ref]
        if row.get("root") != "/media" or row.get("classification") != "co_located_movie_and_tvshow_sidecars":
            raise PreviewError("ledger_entry_scope_mismatch")
        if snap.get("state") != "present" or snap.get("last_seen_scan_id") != scan.get("id"):
            raise PreviewError("asset_snapshot_stale")
        observation = _object(snap.get("observation"), "asset_observation_invalid")
        if observation.get("path") != ref or observation.get("status") != "unidentified" or observation.get("ownership") != "managed":
            raise PreviewError("asset_observation_mismatch")
        strm_sha = _digest(observation.get("sha256"), "asset_hash_invalid")
        fingerprint = _digest(snap.get("fingerprint"), "asset_fingerprint_invalid")
        fingerprint_fields = {key: value for key, value in observation.items() if key not in {"mtime_ns", "size"}}
        expected_fingerprint = hashlib.sha256(
            json.dumps(fingerprint_fields, sort_keys=True).encode()
        ).hexdigest()
        if fingerprint != expected_fingerprint:
            raise PreviewError("asset_observation_tampered")

        sibling_ref = path.with_suffix(".nfo").as_posix()
        movie_ref = (path.parent / "movie.nfo").as_posix()
        tvshow_ref = (path.parent / "tvshow.nfo").as_posix()
        expected_nfos = {sibling_ref, movie_ref, tvshow_ref}
        actual_refs = {
            _safe_ref(value, ".nfo", "nfo_cross_path")
            for value in _list(snap.get("nfo_refs"), "nfo_refs_invalid")
        }
        if actual_refs != expected_nfos:
            raise PreviewError("nfo_cross_path")
        evidence: dict[str, dict[str, Any]] = {}
        for label, nfo_ref, kind in (
            ("adjacent_movie", sibling_ref, "movie"),
            ("movie_sidecar", movie_ref, "movie"),
            ("tvshow_sidecar", tvshow_ref, "tvshow"),
        ):
            nfo = _object(nfos.get(nfo_ref), "nfo_evidence_missing")
            if nfo.get("error") or nfo.get("kind") != kind:
                raise PreviewError("nfo_kind_mismatch")
            evidence[label] = {
                "path": nfo_ref,
                "sha256": _digest(nfo.get("sha256"), "nfo_hash_invalid"),
                "kind": kind,
                "title": nfo.get("title"),
                "year": nfo.get("year"),
                "tmdb_ids": sorted(_positive_ids(nfo, "nfo_tmdb_id_invalid")),
            }
        if PurePosixPath(movie_ref).parent != path.parent or PurePosixPath(tvshow_ref).parent != path.parent:
            raise PreviewError("nfo_cross_path")

        folder_matches = _FOLDER_ID.findall(path.parent.name)
        folder_id = int(folder_matches[0]) if len(folder_matches) == 1 else None
        ledger_preview = _object(row.get("nfo_preview"), "ledger_nfo_preview_invalid")
        ledger_movie = _object(ledger_preview.get("movie"), "ledger_nfo_preview_invalid")
        ledger_tvshow = _object(ledger_preview.get("tvshow"), "ledger_nfo_preview_invalid")
        for preview, label in ((ledger_movie, "movie_sidecar"), (ledger_tvshow, "tvshow_sidecar")):
            frozen = evidence[label]
            if (
                preview.get("path") != frozen["path"]
                or preview.get("kind") != frozen["kind"]
                or preview.get("title") != frozen["title"]
                or str(preview.get("year")) != str(frozen["year"])
                or {int(value) for value in [preview.get("tmdbid"), *preview.get("uniqueid_tmdb", [])] if value}
                != set(frozen["tmdb_ids"])
            ):
                raise PreviewError("ledger_nfo_preview_mismatch")
        if ledger_preview.get("root_kind") != path.parts[0] or str(ledger_preview.get("folder_tmdb_id")) != str(folder_id):
            raise PreviewError("ledger_nfo_preview_mismatch")
        movie_ids = set(evidence["movie_sidecar"]["tmdb_ids"])
        adjacent_ids = set(evidence["adjacent_movie"]["tmdb_ids"])
        structural_movie_evidence = (
            path.parts[0] == "电影"
            and folder_id is not None
            and movie_ids == adjacent_ids == {folder_id}
            and all(
                value not in (None, "")
                for value in (
                    evidence["movie_sidecar"]["title"],
                    evidence["movie_sidecar"]["year"],
                    evidence["adjacent_movie"]["title"],
                    evidence["adjacent_movie"]["year"],
                    evidence["tvshow_sidecar"]["title"],
                    evidence["tvshow_sidecar"]["year"],
                )
            )
            and evidence["movie_sidecar"]["title"] == evidence["adjacent_movie"]["title"]
            and str(evidence["movie_sidecar"]["year"]) == str(evidence["adjacent_movie"]["year"])
            and _SEASON.fullmatch(path.parent.name) is None
            and _EPISODE.search(path.stem) is None
        )
        # A number shared by movie and TV namespaces is deliberately not used
        # as evidence that the records identify the same work.
        tv_semantics_differ = (
            evidence["tvshow_sidecar"]["title"] != evidence["movie_sidecar"]["title"]
            or str(evidence["tvshow_sidecar"]["year"]) != str(evidence["movie_sidecar"]["year"])
        )
        automatic = structural_movie_evidence and tv_semantics_differ
        disposition = "automatic_quarantine_candidate" if automatic else "manual_review"
        reason = "unrelated_tv_semantics_in_movie_directory" if automatic else "cross_type_semantics_ambiguous"
        quarantine_name = f"tvshow.nfo.r4-quarantine-{evidence['tvshow_sidecar']['sha256'][:12]}"
        directory_evidence_sha256 = hashlib.sha256(
            json.dumps(
                {
                    "directory": path.parent.as_posix(),
                    "strm": {"path": ref, "sha256": strm_sha, "fingerprint": fingerprint},
                    "nfos": {label: {"path": item["path"], "sha256": item["sha256"]} for label, item in evidence.items()},
                },
                sort_keys=True,
            ).encode()
        ).hexdigest()
        proposals.append(
            {
                "relative_path": ref,
                "relation": row.get("relation"),
                "disposition": disposition,
                "reason": reason,
                "identity_asserted": False,
                "namespace_note": "equal numeric TMDB values across movie and TV are not treated as the same identity",
                "frozen_preconditions": {
                    "root_id": snapshot_root.get("id"),
                    "root_path": snapshot_root.get("path"),
                    "binding_version": snapshot_root.get("binding_version"),
                    "published_scan_id": scan.get("id"),
                    "root_marker_sha256": snapshot_root.get("marker_sha256"),
                    "root_device": snapshot_root.get("device"),
                    "root_inode": snapshot_root.get("inode"),
                    "root_change_seq": snapshot_root.get("change_seq"),
                    "directory_evidence_sha256": directory_evidence_sha256,
                    "asset_version_id": snap.get("current_version_id"),
                    "asset_fingerprint": fingerprint,
                    "strm_sha256": strm_sha,
                    "strm_size": observation.get("size"),
                    "strm_mtime_ns": observation.get("mtime_ns"),
                    "nfos": evidence,
                },
                "proposal": {
                    "operation": "quarantine_sidecar" if automatic else "none_pending_review",
                    "source": tvshow_ref if automatic else None,
                    "destination": (path.parent / quarantine_name).as_posix() if automatic else None,
                    "expected_catalog_effect": "remove_mixed_type_trigger_then_rescan; identity remains unconfirmed until rescan and scope review" if automatic else "remain_isolated",
                    "cloud_association_change": False,
                    "rollback": {"operation": "restore_exact_bytes_to_original_path", "sha256": evidence["tvshow_sidecar"]["sha256"]} if automatic else None,
                },
            }
        )

    automatic_count = sum(row["disposition"] == "automatic_quarantine_candidate" for row in proposals)
    manual_count = len(proposals) - automatic_count
    return {
        "schema_version": 1,
        "kind": "r4_identity_repair_preview",
        "generated_at": generated_at or datetime.now(timezone.utc).isoformat(),
        "mode": "read_only_preview",
        "inputs": {"snapshot_sha256": snapshot_sha256, "ledger_sha256": ledger_sha256},
        "frozen_scope": {
            "root_id": snapshot_root.get("id"),
            "root_path": snapshot_root.get("path"),
            "binding_version": snapshot_root.get("binding_version"),
            "marker_sha256": snapshot_root.get("marker_sha256"),
            "device": snapshot_root.get("device"),
            "inode": snapshot_root.get("inode"),
            "change_seq": snapshot_root.get("change_seq"),
            "published_scan_id": scan.get("id"),
            "scan_finished_at": scan.get("finished_at"),
        },
        "counts": {"total": len(proposals), "automatic_quarantine_candidates": automatic_count, "manual_review": manual_count},
        "safety": {
            "applies_changes": False,
            "asserts_identity": False,
            "opens_media_root": False,
            "requires_fresh_precondition_check_before_any_future_apply": True,
        },
        "next_gate": "review 12 ambiguous cross-type rows and approve an exact quarantine scope; then revalidate root binding, scan, asset versions and every NFO/STRM hash before a separate apply",
        "proposals": proposals,
    }


def _read_json(path: Path) -> tuple[dict[str, Any], str]:
    if path.is_symlink() or not path.is_file():
        raise PreviewError("input_not_regular_file")
    raw = path.read_bytes()
    try:
        value = json.loads(raw)
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise PreviewError("input_json_invalid") from exc
    return _object(value, "input_json_invalid"), hashlib.sha256(raw).hexdigest()


def _write_private(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise PreviewError("output_symlink_refused")
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        os.chmod(path, 0o600)
    finally:
        if temporary.exists():
            temporary.unlink()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", type=Path, required=True)
    parser.add_argument("--ledger", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        snapshot, snapshot_sha = _read_json(args.snapshot)
        ledger, ledger_sha = _read_json(args.ledger)
        preview = build_preview(snapshot, ledger, snapshot_sha256=snapshot_sha, ledger_sha256=ledger_sha)
        _write_private(args.output, preview)
    except PreviewError as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
