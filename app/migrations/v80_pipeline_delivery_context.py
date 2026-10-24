"""Frozen new-task configuration and durable observation diagnostics."""

import sqlite3
from datetime import datetime, timezone

VERSION = 'v80_pipeline_delivery_context'


def apply(conn: sqlite3.Connection) -> None:
    for table, fields in {
        'pipeline_task': {
            'delivery_context_json': 'TEXT',
            'history_hidden_at': 'TEXT',
            'transferred_cloud_file_id': 'TEXT',
            'organizer_intent_json': 'TEXT',
            'organizer_proof_json': 'TEXT',
            'delivery_hold_reason': 'TEXT',
            'delivery_held_at': 'TEXT',
        },
        'presentation_observation': {
            'metadata_json': "TEXT NOT NULL DEFAULT '{}'", 'result_json': 'TEXT',
            'last_error': 'TEXT', 'checked_at': 'TEXT',
        },
        'video_size_collection_intent': {'last_error': 'TEXT'},
    }.items():
        for name, definition in fields.items():
            conn.execute(f'ALTER TABLE {table} ADD COLUMN {name} {definition}')
    conn.execute('INSERT INTO schema_migration(version, applied_at) VALUES (?,?)',
                 (VERSION, datetime.now(timezone.utc).isoformat()))
