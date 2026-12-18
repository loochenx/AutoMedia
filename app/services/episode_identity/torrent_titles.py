"""Strict work identity for a single manually authorized torrent release."""
from collections.abc import Sequence
from pathlib import PurePosixPath

from app.contracts.torrent_manifest import TorrentEvidence
from app.services.share_pick import normalize
from .declarations import parse_declarations


def names_exact_work(torrent: TorrentEvidence, titles: Sequence[str]) -> bool:
    aliases = {normalized for title in titles if (normalized := normalize(title))}
    path = PurePosixPath(torrent.main_path)
    leaf = parse_declarations(path.name, file_name=True)
    if (len(leaf) != 1 or leaf[0].excluded or len(leaf[0].episodes) != 1
            or normalize(leaf[0].title) not in aliases):
        return False
    # A generic containing directory is not title evidence; a directory that
    # explicitly names an episode must agree independently with the main leaf.
    for part in path.parts[:-1]:
        parents = parse_declarations(part)
        if parents and (len(parents) != 1 or parents[0].excluded or parents[0].episodes != leaf[0].episodes
                        or parents[0].season is not None and parents[0].season != leaf[0].season
                        or normalize(parents[0].title) not in aliases):
            return False
    return True
