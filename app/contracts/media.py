"""Pure media metadata helpers shared by application and presentation layers."""

import re
from typing import Any


TMDB_RELATIVE_POSTER = re.compile(
    r"^/[A-Za-z0-9_-]+\.(?:jpe?g|png|webp)$", re.IGNORECASE
)
TMDB_FOLDER_ID = re.compile(r"\{tmdb-(\d+)\}")
TMDB_POSTER_BASE_URL = "https://image.tmdb.org/t/p/w342"


def tmdb_id_from_folder(name: str) -> int | None:
    match = TMDB_FOLDER_ID.search(name)
    return int(match.group(1)) if match else None


def tmdb_poster_path(value: Any) -> str | None:
    """Store only a TMDB relative path, never a display URL or local proxy."""
    if not isinstance(value, str):
        return None
    poster = value.strip()
    return poster if poster and TMDB_RELATIVE_POSTER.fullmatch(poster) else None
