"""Compare episode coordinates on a disposable SQLite copy; never run delivery."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import sys
from typing import Iterator

from app.application.pipeline_delivery_context import (
    FrozenDeliveryContextV2, validate_episode_binding,
)
from app.contracts.delivery_reservation import DEFAULT_VERSION_INTENT
from app.contracts.episode_identity import CoordinateQuery, EpisodeIdentityError, ResolutionStatus, digest
from app.services.episode_eligibility import ACTIVE_SUBSCRIPTION_SQL, PRE_TRANSFER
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


@contextmanager
def _snapshot(database: Path) -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(database.resolve().as_uri() + '?mode=ro', uri=True)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA query_only=ON')
        conn.execute('BEGIN')
        yield conn
    finally:
        conn.rollback()
        conn.close()


def _audit_snapshot(conn: sqlite3.Connection, parsed: list[tuple[str, str, CoordinateQuery]],
                    instant: datetime) -> dict:
    observations = []
    groups = defaultdict(list)
    resolver = EpisodeResolver(conn)
    # Each distinct coordinate is evaluated independently so partial or ambiguous
    # results cannot borrow another case's evidence.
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


def audit(database: Path, cases: object, *, now: datetime | None = None) -> dict:
    """Read one database snapshot and group verified coordinates, not actual reservations."""
    parsed = _parse_cases(cases)
    with _snapshot(database) as conn:
        return _audit_snapshot(conn, parsed, now if now is not None else datetime.now(timezone.utc))


def audit_existing_reservations(database: Path, tmdb_id: int,
                                *, now: datetime | None = None) -> dict:
    """Locate legacy slots for a recorded series; candidates are not authorizations."""
    if type(tmdb_id) is not int or not 0 < tmdb_id <= 2**63 - 1:
        raise ValueError('expected a positive SQLite TMDB id')
    with _snapshot(database) as conn:
        member = conn.execute(
            'SELECT series_id FROM episode_external_series WHERE tmdb_id=?', (tmdb_id,),
        ).fetchone()
        if member is None:
            raise ValueError('TMDB id is not linked to a series in this backup')
        series_id = member['series_id']
        rows = conn.execute(
            """SELECT r.id, r.root_id, r.binding_version, r.drive_id, r.version_intent,
                      r.tmdb_id, r.season, r.episode, r.phase, r.submit_attempt_count,
                      r.transfer_job_id
               FROM episode_external_series s
               JOIN delivery_reservation r ON r.tmdb_id = s.tmdb_id
               WHERE s.series_id = ? AND r.media_kind = 'tv'
               ORDER BY r.id LIMIT ?""", (series_id, _MAX_CASES + 1),
        ).fetchall()
        if len(rows) > _MAX_CASES:
            raise ValueError(f'series exceeds {_MAX_CASES} reservation rows; no partial report emitted')
        parsed = []
        details = {}
        scopes = {}
        for row in rows:
            scope_key = (row['root_id'], row['binding_version'], row['drive_id'], row['version_intent'])
            scope = scopes.setdefault(scope_key, f'scope-{len(scopes) + 1}')
            query = CoordinateQuery(
                series_id=series_id, episodes=(row['episode'],), season=row['season'],
                mode='native', source_tmdb_id=row['tmdb_id'],
            )
            parsed.append((row['id'], scope, query))
            details[row['id']] = row
        report = _audit_snapshot(conn, parsed, now if now is not None else datetime.now(timezone.utc))
        report['source'] = 'existing_reservations'
        report['lookup_tmdb_id'] = tmdb_id
        report['reservation_count'] = len(rows)
        for case in report['cases']:
            detail = details[case['id']]
            case['reservation_phase'] = detail['phase']
            case['submit_attempt_count'] = detail['submit_attempt_count']
        for candidate in report['overlap_candidates']:
            matching = [details[case_id] for case_id in candidate['case_ids']]
            candidate['bound_transfer_count'] = len({
                row['transfer_job_id'] for row in matching if row['transfer_job_id'] is not None
            })
            candidate['submitted_reservation_count'] = sum(
                row['submit_attempt_count'] > 0 for row in matching
            )
        return report


def audit_active_demand(database: Path) -> dict:
    """Count active, cross-subscription demand using current identities and frozen scope."""
    counts: Counter[str] = Counter()
    groups = defaultdict(list)
    with _snapshot(database) as conn:
        rows = conn.execute(f"""
            SELECT pipeline_task.*, r.id AS reservation_id, r.version_intent,
                   r.phase AS reservation_phase, r.submit_attempt_count,
                   r.transfer_job_id AS reserved_transfer_id,
                   s.resolution AS requested_resolution, s.quality AS requested_quality
              FROM pipeline_task
              JOIN subscription s ON s.id=pipeline_task.subscription_id
              LEFT JOIN delivery_reservation r ON r.id=pipeline_task.delivery_reservation_id
             WHERE pipeline_task.media_kind='tv'
               AND pipeline_task.completion_policy='asset_delivery_v1'
               AND pipeline_task.state NOT IN ('completed','adopted','cancelled')
               AND pipeline_task.history_hidden_at IS NULL
               AND {ACTIVE_SUBSCRIPTION_SQL}
             ORDER BY pipeline_task.id
        """)
        for row in rows:
            task = dict(row)
            try:
                context = FrozenDeliveryContextV2(**json.loads(task.get('delivery_context_json') or '{}'))
                if (context.schema, context.media_kind, context.tmdb_id, context.season, context.episode) != (
                    2, 'tv', task['tmdb_id'], task['season'], task['episode'],
                ):
                    raise ValueError
                if context.quality_policy_sha256 != digest({
                    'resolution': task['requested_resolution'], 'quality': task['requested_quality'],
                }):
                    raise ValueError
                if not conn.execute(
                    "SELECT 1 FROM asset_root WHERE id=? AND binding_version=? AND path=?",
                    (context.root_id, context.binding_version, context.local_root),
                ).fetchone():
                    raise ValueError
                validate_episode_binding(conn, task, context)
            except (TypeError, ValueError):
                counts['unverified_identity_or_scope'] += 1
                continue
            intent = task['version_intent'] or (
                f"explicit:{task['replaces_task_id']}" if task.get('replaces_task_id') else DEFAULT_VERSION_INTENT
            )
            frozen = asdict(context)
            for field in ('tmdb_id', 'season', 'episode', 'mapping_revision'):
                frozen.pop(field)
            # Exact equality across the frozen delivery and quality fields. No
            # settings hashes, filesystem paths or account IDs leave the audit.
            key = (json.dumps(frozen, sort_keys=True), intent)
            groups[key].append(task)
            counts['verified_identity_and_scope'] += 1

    overlaps = []
    for demands in groups.values():
        subscriptions = {task['subscription_id'] for task in demands}
        if len(subscriptions) < 2:
            continue
        overlaps.append({
            'scope': f'scope-{len(overlaps) + 1}',
            'task_count': len(demands),
            'subscription_count': len(subscriptions),
            'reservation_count': len({task['reservation_id'] for task in demands if task['reservation_id']}),
            'bound_or_progressed_task_count': sum(
                bool(task['reserved_transfer_id'] or task['transfer_job_id'] or task['submit_attempt_count']
                     or task['reservation_phase'] in ('reconcile_required', 'submitted', 'completed', 'failed')
                     or task['cloud_file_id'] or task['delivery_receipt_id'] or task['local_strm_path']
                     or task['state'] not in PRE_TRANSFER)
                for task in demands
            ),
            'explicit_version': bool(demands[0]['replaces_task_id']
                                     or demands[0]['version_intent'] not in (None, DEFAULT_VERSION_INTENT)),
        })
    return {
        'source': 'active_demand',
        'active_task_count': sum(counts.values()),
        'counts_by_status': dict(counts),
        'cross_subscription_group_count': len(overlaps),
        'overlap_candidates': overlaps,
        'requires_live_verification': True,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database', type=Path, help='standalone SQLite backup, not the live database')
    parser.add_argument('cases', type=Path, nargs='?', help='JSON array of known episode coordinates')
    parser.add_argument('--tmdb-id', type=int, help='inspect recorded reservations for this linked series')
    parser.add_argument('--active-demand', action='store_true', help='count active cross-subscription demand')
    args = parser.parse_args(argv)
    if sum((args.cases is not None, args.tmdb_id is not None, args.active_demand)) != 1:
        parser.error('provide a cases file, --tmdb-id or --active-demand')
    try:
        if args.active_demand:
            report = audit_active_demand(args.database)
        elif args.cases is None:
            report = audit_existing_reservations(args.database, args.tmdb_id)
        else:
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
