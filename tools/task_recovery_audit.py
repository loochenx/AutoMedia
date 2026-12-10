#!/usr/bin/env python3
"""Read-only recovery report: no provider clients, migrations or credentials."""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.repositories import SubscriptionRepo
from app.contracts.task_status import task_status_fields
from app.pipeline_store.resource_waits import resource_waits
from app.services.pipeline_matching import PipelineFileMatcher
from app.services.season_alias import SeasonAliasStore


def audit(conn: sqlite3.Connection) -> dict:
    matcher = PipelineFileMatcher(conn, SubscriptionRepo(conn), SeasonAliasStore(conn))
    items = []
    waiting = []
    now = datetime.now(timezone.utc).isoformat()
    review_exists = conn.execute("SELECT 1 FROM sqlite_master WHERE name='episode_identity_review' AND type='table'").fetchone()
    detail = "review.detail_code" if review_exists else "NULL"
    join = "LEFT JOIN episode_identity_review review ON review.task_id=t.id" if review_exists else ""
    columns = {column[1] for column in conn.execute("PRAGMA table_info(pipeline_task)")}
    hold = "t.delivery_hold_reason IS NOT NULL" if "delivery_hold_reason" in columns else "0"
    rows = conn.execute(f"""SELECT t.*, {detail} AS identity_detail_code
                             FROM pipeline_task t {join}
                            WHERE t.history_hidden_at IS NULL
                              AND t.state NOT IN ('completed','adopted','cancelled')
                              AND ({hold}
                                   OR t.state IN ('failed','pending_search','waiting_resource'))
                            ORDER BY t.id""")
    tasks = [dict(row) for row in rows]
    waits = resource_waits(conn, tasks)
    for task in tasks:
        item = {key: task.get(key) for key in ['id', 'title', 'season', 'episode', 'failure_code', 'updated_at']}
        item.update(state=task['state'], transferId=task.get('transfer_job_id'))
        status = task_status_fields(task)
        if status['deliveryHeld']:
            hold_code = status['deliveryHoldCode']
            item.update(
                action={
                    'identity_coordinates_review': 'choose_source_or_mapping',
                    'identity_original_transfer_review': 'reconcile_provider',
                    'identity_mapping_changed': 'reconcile_provider',
                    'identity_delivery_terms_missing': 'review_delivery_configuration',
                }.get(hold_code, 'review_delivery_hold'),
                holdCode=hold_code, holdReason=status['deliveryHoldReason'],
                identityDetailCode=task['identity_detail_code'], evidence='persisted_delivery_hold',
            )
            items.append(item)
            continue
        if task['state'] in {'pending_search', 'waiting_resource'}:
            wait = waits.get(task['id'])
            if wait and wait['reason'] == 'source_numbering':
                items.append(item | {'action': 'choose_source_or_mapping', 'resourceWait': wait,
                                     'evidence': 'persisted_resource_wait'})
                continue
            due = task.get('next_run_at')
            action = ('wait_for_resource' if task['state'] == 'waiting_resource'
                      else 'scheduled' if due and due > now else 'check_scheduler')
            entry = {key: task[key] for key in ('id', 'title', 'season', 'episode', 'state', 'next_run_at')}
            if wait:
                entry['resourceWait'] = wait
            waiting.append(entry | {'action': action})
            continue
        if task['state'] != 'failed':
            continue
        item['evidence'] = 'cached_transfer_manifest'
        code = task.get('failure_code')
        if code == 'season_unknown':
            item['action'] = 'choose_source_or_mapping'
        elif code == 'transfer_timeout':
            item['action'] = 'reconcile_provider'
        elif code == 'file_not_matched' and task.get('transfer_job_id'):
            raw = conn.execute('SELECT * FROM transfer_job WHERE id=?', (task['transfer_job_id'],)).fetchone()
            if raw:
                transfer = dict(raw)
                transfer['discovered_files'] = json.loads(transfer.get('discovered_files_json') or '[]')
                match = matcher.select_file(task, transfer['discovered_files'], transfer)
                item['transferState'] = transfer['state']
                item['receivePhase'] = transfer['receive_phase']
                if match and transfer['state'] == transfer['receive_phase'] == 'completed':
                    item['action'] = 'verify_source_then_resume'
                    item['matchedFile'] = {key: match.get(key) for key in ['id', 'name', 'size']}
                else:
                    item['action'] = 'review_original_files'
            else:
                item['action'] = 'missing_transfer_record'
        else:
            item['action'] = 'review_failure'
        items.append(item)
    return {'schema': 1, 'auditedAt': now, 'readOnly': True, 'providerRequests': 0,
            'requiresLiveVerification': True, 'counts': dict(Counter(i['action'] for i in items)),
            'transferGroups': len({i['transferId'] for i in items if i['transferId']}),
            'items': items, 'waiting': waiting}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database', type=Path, required=True)
    args = parser.parse_args()
    with closing(sqlite3.connect(args.database.resolve().as_uri() + '?mode=ro', uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('BEGIN')
        result = audit(conn)
        conn.rollback()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
