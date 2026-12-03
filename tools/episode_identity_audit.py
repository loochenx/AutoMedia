"""Compare episode coordinates on a disposable SQLite copy; never run delivery."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from dataclasses import asdict
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import sys

from app.contracts.episode_identity import CoordinateQuery, EpisodeIdentityError, ResolutionStatus
from app.services.episode_identity import EpisodeResolver

_MAX_CASES = 200
_MAX_INPUT_BYTES = 1_048_576
_OPTIONAL = {'season', 'mode', 'source_tmdb_id', 'variant_id'}
_REQUIRED = {'id', 'series_id', 'episode', 'delivery_scope'}


def _label(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip()) and len(value) <= 256


def _parse_cases(cases: object) -> list[tuple[str, str, CoordinateQuery]]:
    if not isinstance(cases, list) or not 1 <= len(cases) <= _MAX_CASES:
        raise ValueError(f'expected 1–{_MAX_CASES} cases')
    result = []
    used = set()
    for index, row in enumerate(cases, 1):
        if (not isinstance(row, dict) or not _REQUIRED <= row.keys()
                or row.keys() - (_REQUIRED | _OPTIONAL)):
            raise ValueError(f'case {index}: missing or unknown fields')
        if not all(_label(row[key]) for key in ('id', 'series_id', 'delivery_scope')):
            raise ValueError(f'case {index}: expected nonempty id, series_id and delivery_scope')
        if row['id'] in used:
            raise ValueError(f'case {index}: duplicate id')
        used.add(row['id'])
        if type(row['episode']) is not int or row['episode'] < 1:
            raise ValueError(f'case {index}: expected a positive episode number')
        try:
            query = CoordinateQuery(
                series_id=row['series_id'],
                episodes=(row['episode'],),
                season=row.get('season'),
                mode=row.get('mode', 'auto'),
                source_tmdb_id=row.get('source_tmdb_id'),
                variant_id=row.get('variant_id'),
            )
        except EpisodeIdentityError as exc:
            raise ValueError(f'case {index}: {exc}') from exc
        result.append((row['id'], row['delivery_scope'], query))
    return result


def audit(database: Path, cases: object, *, now: datetime | None = None) -> dict:
    """Read one database snapshot and group verified coordinates, not actual reservations."""
    parsed = _parse_cases(cases)
    instant = now if now is not None else datetime.now(timezone.utc)
    conn = sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True)
    observations = []
    groups = defaultdict(list)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA query_only=ON')
        conn.execute('BEGIN')
        resolver = EpisodeResolver(conn)
        # Cache identical inputs for this snapshot; each distinct coordinate is evaluated
        # independently so partial or ambiguous results cannot borrow another case's proof.
        resolutions = {}
        for case_id, scope, query in parsed:
            if query not in resolutions:
                resolutions[query] = resolver.resolve_coordinates(query, now=instant)
            resolution = resolutions[query]
            source = asdict(query)
            source['episode'] = source.pop('episodes')[0]
            row = {
                'id': case_id, 'delivery_scope': scope, 'input': source,
                'status': resolution.status.value, 'reason': resolution.reason,
                'snapshot_id': resolution.snapshot_id,
                'revision': resolution.revision,
                'matches': [asdict(match) for match in resolution.matches],
                'canonical': None,
            }
            observations.append(row)
            if resolution.status != ResolutionStatus.RESOLVED or len(resolution.matches) != 1:
                continue
            match = resolution.matches[0]
            if (match.reason is not None or len(match.episode_ids) != 1 or match.output is None
                    or match.status not in (None, ResolutionStatus.RESOLVED)):
                continue
            row['canonical'] = {'episode_id': match.episode_ids[0], **asdict(match.output)}
            groups[(scope, match.episode_ids[0], match.output)].append((case_id, query))
    finally:
        conn.rollback()
        conn.close()
    candidates = [
        {'delivery_scope': scope, 'episode_id': episode_id, 'output': asdict(output),
         'case_ids': [case_id for case_id, _ in group]}
        for (scope, episode_id, output), group in groups.items()
        if len({query for _, query in group}) > 1
    ]
    return {
        'resolved_as_of': instant.isoformat(),
        'counts_by_status': dict(Counter(row['status'] for row in observations)),
        'cases': observations,
        'overlap_candidates': candidates,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database', type=Path, help='standalone SQLite backup, not the live database')
    parser.add_argument('cases', type=Path, help='JSON array of known episode coordinates')
    args = parser.parse_args(argv)
    try:
        with args.cases.open('rb') as stream:
            raw = stream.read(_MAX_INPUT_BYTES + 1)
        if len(raw) > _MAX_INPUT_BYTES:
            raise ValueError('case file exceeds 1 MiB')
        report = audit(args.database, json.loads(raw))
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f'episode identity audit: {exc}', file=sys.stderr)
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    sys.exit(main())
