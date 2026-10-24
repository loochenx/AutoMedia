"""Bounded memoization of immutable JSON content, never inventory authority."""

from collections import OrderedDict
import json
import sys
from threading import Lock
from typing import NamedTuple


class ObservationProjection(NamedTuple):
    identity: tuple[str, int, int | None, int | None] | None
    status: str | None
    path: str | None
    metadata_json: str | None
    display_fields: tuple[tuple[str, str | int | float | bool | None], ...] | None


_LIMIT_BYTES = 32 * 1024 * 1024
_LIMIT_ENTRIES = 65536
_cache: OrderedDict[str, tuple[ObservationProjection, int]] = OrderedDict()
_cache_bytes = 0
_lock = Lock()
_EMPTY = ObservationProjection(None, None, None, None, None)


def _display_fields(metadata: object) -> tuple | None:
    if not isinstance(metadata, dict):
        return ()
    fields = tuple((key, metadata[key]) for key in (
        'title', 'poster_url', 'overview', 'production_year', 'runtime_minutes', 'episode_title'
    ) if key in metadata)
    return fields if all(type(value) in (str, int, float, bool, type(None)) for _, value in fields) else None


def _first_keys(pairs: list[tuple]) -> dict:
    # SQLite's JSON functions use the first duplicate object key.
    result: dict = {}
    for key, value in pairs:
        result.setdefault(key, value)
    return result


def _invalid_constant(value: str) -> None:
    raise ValueError(value)


def _identity(value: object) -> tuple[str, int, int | None, int | None] | None:
    if not isinstance(value, dict):
        return None
    kind, tmdb = value.get('kind'), value.get('tmdb_id')
    season, episode = value.get('season'), value.get('episode')
    if type(tmdb) is not int or not 0 < tmdb <= 2**63-1:
        return None
    if kind == 'movie' and season is None and episode is None:
        return kind, tmdb, None, None
    if (kind == 'tv' and type(season) is int and 0 <= season <= 2**63-1
            and type(episode) is int and 0 < episode <= 2**63-1):
        return kind, tmdb, season, episode
    return None


def project_observation(raw: str | bytes | None) -> ObservationProjection:
    global _cache_bytes
    if raw is None:
        return _EMPTY
    if isinstance(raw, bytes):
        try:
            raw = raw.decode('utf-8')
        except UnicodeDecodeError:
            return _EMPTY
    with _lock:
        cached = _cache.get(raw)
        if cached is not None:
            _cache.move_to_end(raw)
            return cached[0]
    try:
        value = json.loads(raw, object_pairs_hook=_first_keys, parse_constant=_invalid_constant)
        if not isinstance(value, dict):
            return _EMPTY
        status, path = value.get('status'), value.get('path')
        result = ObservationProjection(_identity(value.get('identity')),
            status if isinstance(status, str) else None, path if isinstance(path, str) else None,
            json.dumps(value.get('metadata'), allow_nan=False, separators=(',', ':')),
            _display_fields(value.get('metadata')))
    except (ValueError, TypeError, RecursionError):
        return _EMPTY
    cost = sys.getsizeof(raw) + sum(sys.getsizeof(field) for field in result) + 512
    cost += sum(sys.getsizeof(pair) + sys.getsizeof(pair[1]) for pair in result.display_fields or ())
    if cost > _LIMIT_BYTES:
        return result
    with _lock:
        existing = _cache.get(raw)
        if existing is not None:
            _cache.move_to_end(raw)
            return existing[0]
        while _cache and (_cache_bytes + cost > _LIMIT_BYTES or len(_cache) >= _LIMIT_ENTRIES):
            _, (_, previous_cost) = _cache.popitem(last=False)
            _cache_bytes -= previous_cost
        _cache[raw] = (result, cost)
        _cache_bytes += cost
    return result
