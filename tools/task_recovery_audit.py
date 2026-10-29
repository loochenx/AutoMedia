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
from app.services.pipeline_matching import PipelineFileMatcher
from app.services.season_alias import SeasonAliasStore


def audit(conn: sqlite3.Connection) -> dict:
    matcher = PipelineFileMatcher(conn, SubscriptionRepo(conn), SeasonAliasStore(conn))
    items = []
    for row in conn.execute("SELECT * FROM pipeline_task WHERE state='failed' AND history_hidden_at IS NULL ORDER BY id"):
        task = dict(row)
        item = {key: task.get(key) for key in ['id', 'title', 'season', 'episode', 'failure_code', 'updated_at']}
        item.update(transferId=task.get('transfer_job_id'), evidence='cached_transfer_manifest')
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
    waiting = []
    now = datetime.now(timezone.utc).isoformat()
    for row in conn.execute("""SELECT id,title,season,episode,state,next_run_at FROM pipeline_task
                               WHERE state IN ('pending_search','waiting_resource') AND history_hidden_at IS NULL"""):
        item = dict(row)
        item['action'] = ('wait_for_resource' if item['state'] == 'waiting_resource'
                          else 'scheduled' if item['next_run_at'] and item['next_run_at'] > now
                          else 'check_scheduler')
        waiting.append(item)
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
