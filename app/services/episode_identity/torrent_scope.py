"""A local torrent manifest authorizes one exact original video in a whole download."""
from collections.abc import Sequence
from dataclasses import asdict, dataclass
import json
from pathlib import PurePosixPath
import sqlite3

from app.contracts.episode_identity import EpisodeIdentityError, digest
from app.contracts.episode_source import OriginalFileObservation
from app.contracts.torrent_manifest import TorrentEvidence, catalog_magnet_info_hash, magnet_info_hash

PREFIX = "torrent-scope-v1:"


def active_manifest_subscription(conn: sqlite3.Connection, identifier: str) -> sqlite3.Row | None:
    """Both evidence sources require a live, settled TV subscription."""
    return conn.execute("""SELECT tmdb_id FROM subscription WHERE id=? AND kind='tv' AND enabled=1
        AND archived_at IS NULL AND reconcile_token IS NULL""", (identifier,)).fetchone()


@dataclass(frozen=True)
class TorrentScope:
    evidence: TorrentEvidence
    url_digest: str

    def serialized(self) -> dict:
        return {"manifest": asdict(self.evidence), "urlDigest": self.url_digest}

    def fingerprint(self, origin_id: str) -> str:
        return digest([PREFIX, origin_id, self.serialized()])

    def verify_url(self, url: str, *, exact: bool) -> None:
        parser = magnet_info_hash if exact else catalog_magnet_info_hash
        try:
            matches_hash = parser(url).hex() == self.evidence.info_hash
        except ValueError:
            matches_hash = False
        if not matches_hash or (exact and digest(url) != self.url_digest):
            raise EpisodeIdentityError("identity_torrent_scope_changed")

    def layout_matches(self, files: Sequence[OriginalFileObservation]) -> bool:
        if len(files) != self.evidence.file_count or any(file.size is None for file in files):
            return False
        paths = sorted((f.original_relative_path, f.size) for f in files)
        # Whole package may retain or uniformly omit its torrent root. Do not
        # mix conventions for individual files, and do not ignore extras.
        return digest(paths) == self.evidence.layout_fingerprint or (
            "/" in self.evidence.main_path and
            digest([(self.evidence.name + "/" + path, size) for path, size in paths]) == self.evidence.layout_fingerprint
        )

    def permits(self, file: OriginalFileObservation) -> bool:
        path = PurePosixPath(self.evidence.main_path)
        # Some providers retain the torrent's top directory, others strip just
        # that directory. Never match on basename across arbitrary subfolders.
        paths = {str(path)}
        if len(path.parts) > 1 and path.parts[0] == self.evidence.name:
            paths.add("/".join(path.parts[1:]))
        return file.original_relative_path in paths and file.size == self.evidence.main_size


def from_origin(row: dict) -> TorrentScope | None:
    if row.get("provider") != "manual_identity" or not str(row.get("source_key", "")).startswith(PREFIX):
        return None
    result = _read(json.loads(row["metadata_json"]).get("torrentScope"))
    result.verify_url(row["share_url"], exact=False)
    return result


def _read(value: object) -> TorrentScope:
    try:
        if not isinstance(value, dict) or not isinstance(value["urlDigest"], str):
            raise ValueError()
        return TorrentScope(TorrentEvidence(**value["manifest"]), value["urlDigest"])
    except (KeyError, TypeError, ValueError):
        raise EpisodeIdentityError("identity_torrent_scope_changed") from None


def from_statement(row: sqlite3.Row) -> TorrentScope | None:
    # Marker is independent of the JSON. Dropping/mutating the approved scope
    # cannot silently transform a manifest-backed delivery into a legacy one.
    if not str(row["origin_source_key"]).startswith(PREFIX) or row["origin_provider"] != "manual_identity":
        return None
    result = _read(json.loads(row["original_json"]).get("torrentScope"))
    if result.fingerprint(row["origin_id"]) != row["source_sha256"]:
        raise EpisodeIdentityError("identity_torrent_scope_changed")
    return result
