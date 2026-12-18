"""Resolve a one-file television acquisition scope without a subscription task."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import PurePosixPath
import sqlite3

from app.contracts.episode_identity import Resolution
from app.domain import VIDEO_EXTENSIONS
from app.services.episode_identity.candidates import proofs_for_target
from app.services.episode_identity.files import resolve_original_files
from app.services.episode_identity.manual_sources import capture_share_files
from app.services.filesystem_catalog.query import CatalogQuery


@dataclass(frozen=True)
class EpisodeAcquisitionFile:
    fid: str
    name: str
    size: int
    episode_id: str
    declaration_id: str
    dependency_sha256: str


def exact_source_proof(
    conn: sqlite3.Connection, episode_id: str, origin_id: str, origin_sha256: str
) -> Resolution:
    """Require one unchanged proof; never guess from raw title season/offset."""
    with CatalogQuery(conn).snapshot():
        matches = [
            proof
            for proof in proofs_for_target(conn, episode_id, origin_id=origin_id)
            if proof.claim.source_sha256 == origin_sha256 and proof.claim.declaration_id
        ]
        if len(matches) != 1:
            raise ValueError("来源的分集编号未核实或已变化")
        return matches[0]


def exact_episode_file(
    conn: sqlite3.Connection,
    episode_id: str,
    origin_id: str,
    origin_sha256: str,
    manifest: dict,
) -> EpisodeAcquisitionFile:
    """No ambiguity, incomplete listing or out-of-scope file may issue permission."""
    files = manifest.get("files")
    if manifest.get("truncated") or not isinstance(files, list) or not files:
        raise ValueError("分享清单不完整")
    with CatalogQuery(conn).snapshot():
        proof = exact_source_proof(conn, episode_id, origin_id, origin_sha256)
        checks = resolve_original_files(conn, proof.claim, capture_share_files(files))
        videos = [
            v
            for v in checks
            if PurePosixPath(v.file.original_relative_path).suffix.lower() in VIDEO_EXTENSIONS
        ]
        if any(v.state != "resolved" or len(v.episode_ids) != 1 for v in videos):
            raise ValueError("分享包含无法唯一核实编号的视频")
        targets = [v.file for v in videos if v.episode_ids == (episode_id,)]
        if len(targets) != 1:
            raise ValueError("分享未找到唯一对应的分集文件")
        exact = targets[0]
        if exact.size is None or exact.size <= 0:
            raise ValueError("已选分集的文件大小未核实")
        assert proof.claim.declaration_id is not None
        # V1 uses the provider's file selection, never a directory ID. A
        # future receive pass must re-evaluate the complete manifest.
        return EpisodeAcquisitionFile(
            exact.file_id,
            PurePosixPath(exact.original_relative_path).name,
            exact.size,
            episode_id,
            proof.claim.declaration_id,
            proof.dependency_sha256,
        )
