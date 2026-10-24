"""Checks for the read-only R4 identity repair preview."""
from __future__ import annotations

from copy import deepcopy
import hashlib
import importlib.util
import json
from pathlib import Path
import sys

import pytest


SPEC = importlib.util.spec_from_file_location(
    "asset_identity_repair_preview",
    Path(__file__).parents[1] / "tools" / "asset_identity_repair_preview.py",
)
assert SPEC and SPEC.loader
preview = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = preview
SPEC.loader.exec_module(preview)


def _hash(character: str) -> str:
    return character * 64


def _observation(ref: str, character: str) -> tuple[dict, str]:
    value = {
        "path": ref,
        "sha256": _hash(character),
        "size": 321,
        "mtime_ns": 123456,
        "status": "unidentified",
        "ownership": "managed",
        "identity": None,
        "identity_source": "",
    }
    fields = {key: item for key, item in value.items() if key not in {"mtime_ns", "size"}}
    fingerprint = hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()
    return value, fingerprint


def _nfo(kind: str, title: str, year: str, tmdb_id: int, character: str) -> dict:
    return {
        "sha256": _hash(character),
        "kind": kind,
        "title": title,
        "year": year,
        "tmdbid": str(tmdb_id),
        "season": "-1" if kind == "tvshow" else None,
        "episode": "-1" if kind == "tvshow" else None,
        "uniqueids": [{"type": "tmdb", "value": str(tmdb_id)}],
        "nested_tmdbids": [],
    }


@pytest.fixture()
def inputs():
    root_id = "root-1"
    scan_id = "scan-1"
    refs = [
        "电影/电影甲 (2020) {tmdb-101}/电影甲.2020.strm",
        "电影/电影乙 (2021) {tmdb-202}/电影乙.2021.strm",
    ]
    snapshot_entries = []
    nfos = {}
    ledger_entries = []
    for index, ref in enumerate(refs):
        path = preview.PurePosixPath(ref)
        tmdb_id = 101 if index == 0 else 202
        title = "电影甲" if index == 0 else "电影乙"
        year = "2020" if index == 0 else "2021"
        tv_title = "无关剧集" if index == 0 else title
        tv_year = "1999" if index == 0 else year
        adjacent = path.with_suffix(".nfo").as_posix()
        movie = (path.parent / "movie.nfo").as_posix()
        tvshow = (path.parent / "tvshow.nfo").as_posix()
        observation, fingerprint = _observation(ref, str(index + 1))
        snapshot_entries.append(
            {
                "id": f"asset-{index}",
                "path": ref,
                "state": "present",
                "current_version_id": f"version-{index}",
                "last_seen_scan_id": scan_id,
                "fingerprint": fingerprint,
                "created_at": "2026-10-16T00:00:00+00:00",
                "observation": observation,
                "nfo_refs": [adjacent, movie, tvshow],
            }
        )
        nfos[adjacent] = _nfo("movie", title, year, tmdb_id, chr(ord("a") + index * 3))
        nfos[movie] = _nfo("movie", title, year, tmdb_id, chr(ord("b") + index * 3))
        nfos[tvshow] = _nfo("tvshow", tv_title, tv_year, tmdb_id, chr(ord("c") + index * 3))
        ledger_entries.append(
            {
                "root": "/media",
                "relative_path": ref,
                "relation": "intersection" if index == 0 else "local_only",
                "classification": "co_located_movie_and_tvshow_sidecars",
                "nfo_preview": {
                    "root_kind": "电影",
                    "folder_tmdb_id": str(tmdb_id),
                    "movie": {
                        "path": movie,
                        "kind": "movie",
                        "tmdbid": str(tmdb_id),
                        "uniqueid_tmdb": [str(tmdb_id)],
                        "title": title,
                        "year": year,
                    },
                    "tvshow": {
                        "path": tvshow,
                        "kind": "tvshow",
                        "tmdbid": str(tmdb_id),
                        "uniqueid_tmdb": [str(tmdb_id)],
                        "title": tv_title,
                        "year": tv_year,
                        "season": "-1",
                        "episode": "-1",
                    },
                },
            }
        )
    finished_at = "2026-10-16T17:19:01+00:00"
    captured_at = "2026-10-16T17:31:40+00:00"
    root = {
        "id": root_id,
        "path": "/media",
        "binding_version": 1,
        "published_scan_id": scan_id,
        "health": "healthy",
        "marker_sha256": _hash("9"),
        "device": 63,
        "inode": 88141,
        "change_seq": 0,
    }
    scan = {
        "id": scan_id,
        "root_id": root_id,
        "binding_version": 1,
        "status": "published",
        "finished_at": finished_at,
        "strm_count": 2,
        "nfo_count": 6,
    }
    snapshot = {
        "captured_at": captured_at,
        "root": root,
        "scan": scan,
        "issues": [{"path": ref, "reason": "identity_conflict"} for ref in refs],
        "entries": snapshot_entries,
        "nfos": nfos,
    }
    ledger = {
        "schema_version": 2,
        "root": {key: root[key] for key in ("id", "path", "binding_version", "published_scan_id", "health")},
        "snapshot": {
            "captured_at": captured_at,
            "scan": {key: scan[key] for key in ("id", "status", "finished_at", "strm_count", "nfo_count")},
        },
        "counts": {"local_identity_conflicts": 2},
        "entries": ledger_entries,
    }
    return snapshot, ledger


def build(snapshot, ledger):
    return preview.build_preview(
        snapshot,
        ledger,
        snapshot_sha256=_hash("7"),
        ledger_sha256=_hash("8"),
        generated_at="2026-10-18T00:00:00+00:00",
    )


def test_preview_separates_provable_quarantine_candidate_from_ambiguous_cross_type_row(inputs):
    result = build(*inputs)
    assert result["counts"] == {"total": 2, "automatic_quarantine_candidates": 1, "manual_review": 1}
    automatic = next(row for row in result["proposals"] if row["disposition"] == "automatic_quarantine_candidate")
    manual = next(row for row in result["proposals"] if row["disposition"] == "manual_review")
    assert automatic["disposition"] == "automatic_quarantine_candidate"
    assert automatic["identity_asserted"] is False
    assert automatic["proposal"]["operation"] == "quarantine_sidecar"
    assert automatic["proposal"]["cloud_association_change"] is False
    assert manual["disposition"] == "manual_review"
    assert manual["proposal"]["operation"] == "none_pending_review"


def test_tampered_asset_observation_is_rejected(inputs):
    snapshot, ledger = deepcopy(inputs)
    snapshot["entries"][0]["observation"]["sha256"] = _hash("f")
    with pytest.raises(preview.PreviewError, match="asset_observation_tampered"):
        build(snapshot, ledger)


def test_missing_nfo_evidence_is_rejected(inputs):
    snapshot, ledger = deepcopy(inputs)
    snapshot["nfos"].pop(snapshot["entries"][0]["nfo_refs"][1])
    with pytest.raises(preview.PreviewError, match="nfo_evidence_missing"):
        build(snapshot, ledger)


def test_cross_path_nfo_reference_is_rejected(inputs):
    snapshot, ledger = deepcopy(inputs)
    snapshot["entries"][0]["nfo_refs"][2] = "电影/另一个目录/tvshow.nfo"
    with pytest.raises(preview.PreviewError, match="nfo_cross_path"):
        build(snapshot, ledger)


@pytest.mark.parametrize(
    ("mutation", "code"),
    [
        (lambda snapshot, ledger: ledger["root"].update({"binding_version": 2}), "root_binding_mismatch"),
        (lambda snapshot, ledger: ledger["snapshot"]["scan"].update({"id": "older-scan"}), "ledger_snapshot_stale"),
        (lambda snapshot, ledger: snapshot["entries"][0].update({"last_seen_scan_id": "older-scan"}), "asset_snapshot_stale"),
    ],
)
def test_old_or_cross_binding_snapshot_is_rejected(inputs, mutation, code):
    snapshot, ledger = deepcopy(inputs)
    mutation(snapshot, ledger)
    with pytest.raises(preview.PreviewError, match=code):
        build(snapshot, ledger)


def test_ledger_semantic_preview_tampering_is_rejected(inputs):
    snapshot, ledger = deepcopy(inputs)
    ledger["entries"][0]["nfo_preview"]["movie"]["title"] = "被篡改"
    with pytest.raises(preview.PreviewError, match="ledger_nfo_preview_mismatch"):
        build(snapshot, ledger)
