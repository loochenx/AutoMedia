import sqlite3
import os
import json
import logging
import uuid
from typing import List, Dict, Any, Optional
from datetime import datetime
from app.config import AppPaths
from app.migrations import run_post_v15_migrations
from app.domain import (
    normalize_share_url,
    normalize_title,
    resource_access_code,
    resource_share_hash,
    resource_url_hash,
    resource_url_with_access,
)

logger = logging.getLogger("db")

class Database:
    _connection = None

    @classmethod
    def connect(cls) -> sqlite3.Connection:
        """Open one configured connection for exactly one owner."""
        AppPaths.ensure()
        conn = sqlite3.connect(
            str(AppPaths.DB),
            check_same_thread=False,
            detect_types=sqlite3.PARSE_DECLTYPES | sqlite3.PARSE_COLNAMES,
        )
        try:
            os.chmod(AppPaths.DB, 0o600)
        except OSError:
            pass
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        conn.row_factory = sqlite3.Row
        return conn

    @classmethod
    def initialize(cls) -> None:
        """Run migrations with a dedicated startup connection."""
        conn = cls.connect()
        try:
            cls.run_migrations(conn)
        finally:
            conn.close()

    @classmethod
    def get_connection(cls) -> sqlite3.Connection:
        """Compatibility connection for tests and legacy repository callers.

        Runtime services use ``connect`` and never share this connection.
        """
        if cls._connection is None:
            cls.initialize()
            cls._connection = cls.connect()
        return cls._connection

    @classmethod
    def close_connection(cls) -> None:
        if cls._connection is not None:
            cls._connection.close()
            cls._connection = None

    @classmethod
    def run_migrations(cls, conn: sqlite3.Connection):
        logger.info("Checking database migrations...")
        with conn:
            # 1. Create migrations table if not exists
            conn.execute("""
                CREATE TABLE IF NOT EXISTS schema_migration (
                    version TEXT PRIMARY KEY,
                    applied_at DATETIME NOT NULL
                )
            """)

            # Helper to check if migration version was applied
            cursor = conn.cursor()
            cursor.execute("SELECT version FROM schema_migration")
            applied = {row["version"] for row in cursor.fetchall()}

            # Migration v1
            if "v1_initial" not in applied:
                logger.info("Applying migration v1_initial...")
                conn.execute("""
                    CREATE TABLE cloud_drive_instance (
                        id TEXT PRIMARY KEY,
                        name TEXT NOT NULL,
                        kind TEXT NOT NULL,
                        is_default BOOLEAN NOT NULL DEFAULT 0,
                        created_at DATETIME NOT NULL
                    )
                """)
                conn.execute("""
                    CREATE TABLE cloud_drive_config (
                        drive_id TEXT NOT NULL,
                        key TEXT NOT NULL,
                        value TEXT NOT NULL,
                        PRIMARY KEY (drive_id, key)
                    )
                """)
                conn.execute("""
                    CREATE TABLE media_server_instance (
                        id TEXT PRIMARY KEY,
                        name TEXT NOT NULL,
                        kind TEXT NOT NULL,
                        url TEXT NOT NULL,
                        api_key TEXT,
                        redirect_port INTEGER NOT NULL DEFAULT 0,
                        is_default BOOLEAN NOT NULL DEFAULT 0,
                        created_at DATETIME NOT NULL
                    )
                """)
                conn.execute("""
                    CREATE TABLE monitor_rule (
                        id TEXT PRIMARY KEY,
                        cloud_drive_id TEXT NOT NULL,
                        source_path TEXT NOT NULL,
                        target_path TEXT NOT NULL,
                        mode TEXT NOT NULL,
                        action TEXT NOT NULL,
                        debounce_seconds INTEGER NOT NULL DEFAULT 30,
                        include_non_media BOOLEAN NOT NULL DEFAULT 0,
                        delay_upload_seconds INTEGER NOT NULL DEFAULT 0,
                        enabled BOOLEAN NOT NULL DEFAULT 1
                    )
                """)
                conn.execute("""
                    CREATE TABLE path_mapping (
                        drive_id TEXT NOT NULL,
                        rule_id TEXT NOT NULL,
                        emby_path TEXT NOT NULL,
                        cloud_path TEXT NOT NULL,
                        PRIMARY KEY (drive_id, rule_id)
                    )
                """)
                conn.execute("""
                    CREATE TABLE subscription (
                        id TEXT PRIMARY KEY,
                        title TEXT NOT NULL,
                        tmdb_id INTEGER NOT NULL,
                        season INTEGER,
                        kind TEXT NOT NULL,
                        enabled BOOLEAN NOT NULL DEFAULT 1,
                        created_at DATETIME NOT NULL
                    )
                """)
                conn.execute("""
                    CREATE TABLE plugin_state (
                        id TEXT PRIMARY KEY,
                        cron TEXT,
                        enabled BOOLEAN NOT NULL DEFAULT 1,
                        sort_order INTEGER NOT NULL DEFAULT 0
                    )
                """)
                conn.execute("""
                    CREATE TABLE strm_record (
                        id TEXT PRIMARY KEY,
                        cloud_drive_id TEXT NOT NULL,
                        source_path TEXT NOT NULL,
                        strm_path TEXT NOT NULL,
                        pickcode TEXT,
                        created_at DATETIME NOT NULL
                    )
                """)
                conn.execute("""
                    CREATE TABLE notify_channel (
                        id TEXT PRIMARY KEY,
                        kind TEXT NOT NULL,
                        name TEXT NOT NULL,
                        route_pattern TEXT,
                        enabled BOOLEAN NOT NULL DEFAULT 1
                    )
                """)
                conn.execute(
                    "INSERT INTO schema_migration (version, applied_at) VALUES (?, ?)",
                    ("v1_initial", datetime.now().isoformat())
                )

            # Migration v2
            if "v2_bot_session" not in applied:
                logger.info("Applying migration v2_bot_session...")
                conn.execute("""
                    CREATE TABLE bot_session (
                        chat_id TEXT PRIMARY KEY,
                        wizard_title TEXT NOT NULL,
                        answers_json TEXT NOT NULL,
                        last_step_key TEXT NOT NULL,
                        started_at DATETIME NOT NULL,
                        last_activity DATETIME NOT NULL,
                        expired BOOLEAN NOT NULL DEFAULT 0
                    )
                """)
                conn.execute(
                    "INSERT INTO schema_migration (version, applied_at) VALUES (?, ?)",
                    ("v2_bot_session", datetime.now().isoformat())
                )

            # Migration v3
            if "v3_bot_session_resume" not in applied:
                logger.info("Applying migration v3_bot_session_resume...")
                conn.execute("ALTER TABLE bot_session ADD COLUMN wizard_kind TEXT NOT NULL DEFAULT ''")
                conn.execute("ALTER TABLE bot_session ADD COLUMN last_step_title TEXT NOT NULL DEFAULT ''")
                conn.execute("ALTER TABLE bot_session ADD COLUMN last_answer TEXT NOT NULL DEFAULT ''")
                conn.execute(
                    "INSERT INTO schema_migration (version, applied_at) VALUES (?, ?)",
                    ("v3_bot_session_resume", datetime.now().isoformat())
                )

            # Migration v4
            if "v4_subscription_upgrade" not in applied:
                logger.info("Applying migration v4_subscription_upgrade...")
                conn.execute("ALTER TABLE subscription ADD COLUMN best_version BOOLEAN NOT NULL DEFAULT 0")
                conn.execute("ALTER TABLE subscription ADD COLUMN quality TEXT")
                conn.execute("ALTER TABLE subscription ADD COLUMN resolution TEXT")
                conn.execute("ALTER TABLE subscription ADD COLUMN start_episode INTEGER")
                conn.execute(
                    "INSERT INTO schema_migration (version, applied_at) VALUES (?, ?)",
                    ("v4_subscription_upgrade", datetime.now().isoformat())
                )
            # Migration v5
            if "v5_subscription_category_and_alias" not in applied:
                logger.info("Applying migration v5_subscription_category_and_alias...")
                conn.execute("ALTER TABLE subscription ADD COLUMN category TEXT DEFAULT '电视剧'")
                conn.execute("ALTER TABLE subscription ADD COLUMN aliases TEXT DEFAULT ''")
                conn.execute(
                    "INSERT INTO schema_migration (version, applied_at) VALUES (?, ?)",
                    ("v5_subscription_category_and_alias", datetime.now().isoformat())
                )
            # Migration v6
            if "v6_subscription_poster" not in applied:
                logger.info("Applying migration v6_subscription_poster...")
                conn.execute("ALTER TABLE subscription ADD COLUMN poster_path TEXT")
                conn.execute(
                    "INSERT INTO schema_migration (version, applied_at) VALUES (?, ?)",
                    ("v6_subscription_poster", datetime.now().isoformat())
                )
            # Migration v7
            if "v7_task_log" not in applied:
                logger.info("Applying migration v7_task_log...")
                conn.execute("""
                    CREATE TABLE IF NOT EXISTS task_log (
                        id TEXT PRIMARY KEY,
                        sub_id TEXT,
                        title TEXT NOT NULL,
                        episode_label TEXT,
                        stage TEXT NOT NULL,
                        status TEXT NOT NULL,
                        resource_title TEXT,
                        resource_url TEXT,
                        target_path TEXT,
                        detail TEXT,
                        created_at DATETIME NOT NULL
                    )
                """)
                conn.execute(
                    "INSERT INTO schema_migration (version, applied_at) VALUES (?, ?)",
                    ("v7_task_log", datetime.now().isoformat())
                )

            # Migration v8: persistent P0 ingestion pipeline and cached external state.
            if "v8_p0_pipeline" not in applied:
                logger.info("Applying migration v8_p0_pipeline...")
                for statement in [
                    "ALTER TABLE subscription ADD COLUMN original_title TEXT",
                    "ALTER TABLE subscription ADD COLUMN last_reconciled_at DATETIME",
                ]:
                    try:
                        conn.execute(statement)
                    except sqlite3.OperationalError as exc:
                        if "duplicate column" not in str(exc).lower():
                            raise

                conn.executescript("""
                    CREATE TABLE IF NOT EXISTS emby_media_snapshot (
                        id TEXT PRIMARY KEY,
                        server_id TEXT NOT NULL,
                        library_id TEXT NOT NULL,
                        library_name TEXT,
                        emby_item_id TEXT NOT NULL,
                        tmdb_id INTEGER,
                        title TEXT NOT NULL,
                        kind TEXT NOT NULL,
                        category TEXT,
                        poster_url TEXT,
                        overview TEXT,
                        production_year INTEGER,
                        runtime_minutes INTEGER,
                        synced_at DATETIME NOT NULL,
                        UNIQUE(server_id, emby_item_id)
                    );
                    CREATE INDEX IF NOT EXISTS idx_emby_media_tmdb
                        ON emby_media_snapshot(tmdb_id, kind);

                    CREATE TABLE IF NOT EXISTS emby_episode_snapshot (
                        id TEXT PRIMARY KEY,
                        server_id TEXT NOT NULL,
                        library_id TEXT NOT NULL,
                        series_item_id TEXT NOT NULL,
                        season_item_id TEXT,
                        emby_item_id TEXT NOT NULL,
                        tmdb_id INTEGER,
                        season INTEGER NOT NULL,
                        episode INTEGER NOT NULL,
                        title TEXT,
                        synced_at DATETIME NOT NULL,
                        UNIQUE(server_id, emby_item_id)
                    );
                    CREATE INDEX IF NOT EXISTS idx_emby_episode_lookup
                        ON emby_episode_snapshot(tmdb_id, season, episode);

                    CREATE TABLE IF NOT EXISTS tmdb_episode_cache (
                        tmdb_id INTEGER NOT NULL,
                        season INTEGER NOT NULL,
                        episode INTEGER NOT NULL,
                        title TEXT,
                        air_date TEXT,
                        aired BOOLEAN NOT NULL DEFAULT 0,
                        fetched_at DATETIME NOT NULL,
                        PRIMARY KEY(tmdb_id, season, episode)
                    );

                    CREATE TABLE IF NOT EXISTS media_library_mapping (
                        server_id TEXT NOT NULL,
                        category TEXT NOT NULL,
                        library_id TEXT NOT NULL,
                        library_name TEXT NOT NULL,
                        local_root TEXT NOT NULL DEFAULT '/media',
                        PRIMARY KEY(server_id, category)
                    );

                    CREATE TABLE IF NOT EXISTS pipeline_task (
                        id TEXT PRIMARY KEY,
                        subscription_id TEXT NOT NULL,
                        tmdb_id INTEGER NOT NULL,
                        media_kind TEXT NOT NULL,
                        title TEXT NOT NULL,
                        season INTEGER NOT NULL DEFAULT 0,
                        episode INTEGER NOT NULL DEFAULT 0,
                        state TEXT NOT NULL,
                        resume_state TEXT,
                        failure_stage TEXT,
                        failure_code TEXT,
                        failure_detail TEXT,
                        retryable BOOLEAN NOT NULL DEFAULT 0,
                        selected_candidate_id TEXT,
                        forced_candidate_id TEXT,
                        transfer_job_id TEXT,
                        cloud_drive_id TEXT,
                        cloud_file_id TEXT,
                        cloud_path TEXT,
                        pickcode TEXT,
                        local_strm_path TEXT,
                        media_server_id TEXT,
                        media_library_id TEXT,
                        emby_item_id TEXT,
                        attempt_count INTEGER NOT NULL DEFAULT 0,
                        next_run_at DATETIME,
                        lease_until DATETIME,
                        created_at DATETIME NOT NULL,
                        updated_at DATETIME NOT NULL,
                        completed_at DATETIME,
                        FOREIGN KEY(subscription_id) REFERENCES subscription(id) ON DELETE CASCADE
                    );
                    CREATE INDEX IF NOT EXISTS idx_pipeline_runnable
                        ON pipeline_task(state, next_run_at, lease_until);
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_pipeline_active_episode
                        ON pipeline_task(subscription_id, season, episode)
                        WHERE state NOT IN ('completed', 'cancelled');

                    CREATE TABLE IF NOT EXISTS pipeline_event (
                        id TEXT PRIMARY KEY,
                        task_id TEXT,
                        subscription_id TEXT,
                        stage TEXT NOT NULL,
                        from_state TEXT,
                        to_state TEXT,
                        level TEXT NOT NULL DEFAULT 'info',
                        detail TEXT,
                        legacy_source_id TEXT UNIQUE,
                        created_at DATETIME NOT NULL,
                        FOREIGN KEY(task_id) REFERENCES pipeline_task(id) ON DELETE CASCADE
                    );
                    CREATE INDEX IF NOT EXISTS idx_pipeline_event_task
                        ON pipeline_event(task_id, created_at DESC);

                    CREATE TABLE IF NOT EXISTS resource_candidate (
                        id TEXT PRIMARY KEY,
                        task_id TEXT NOT NULL,
                        title TEXT NOT NULL,
                        url TEXT NOT NULL,
                        transfer_type TEXT NOT NULL DEFAULT 'share',
                        url_hash TEXT NOT NULL,
                        source TEXT NOT NULL DEFAULT '盘搜',
                        title_matched BOOLEAN NOT NULL DEFAULT 0,
                        season_matched BOOLEAN NOT NULL DEFAULT 0,
                        episode_matched BOOLEAN NOT NULL DEFAULT 0,
                        high_confidence BOOLEAN NOT NULL DEFAULT 0,
                        published_at DATETIME,
                        work_title TEXT,
                        selected BOOLEAN NOT NULL DEFAULT 0,
                        created_at DATETIME NOT NULL,
                        UNIQUE(task_id, url_hash),
                        FOREIGN KEY(task_id) REFERENCES pipeline_task(id) ON DELETE CASCADE
                    );

                    CREATE TABLE IF NOT EXISTS resource_link_health (
                        url_hash TEXT PRIMARY KEY,
                        state TEXT NOT NULL,
                        summary TEXT,
                        checked_at DATETIME NOT NULL,
                        expires_at DATETIME,
                        cache_hit BOOLEAN NOT NULL DEFAULT 0,
                        updated_at DATETIME NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_link_health_expiry
                        ON resource_link_health(expires_at);

                    CREATE TABLE IF NOT EXISTS pansou_runtime_state (
                        id INTEGER PRIMARY KEY CHECK (id = 1),
                        healthy BOOLEAN,
                        auth_enabled BOOLEAN,
                        channel_count INTEGER,
                        plugin_count INTEGER,
                        last_checked_at DATETIME,
                        error_code TEXT
                    );

                    CREATE TABLE IF NOT EXISTS transfer_job (
                        id TEXT PRIMARY KEY,
                        url TEXT NOT NULL,
                        url_hash TEXT NOT NULL,
                        drive_id TEXT NOT NULL,
                        target_dir TEXT NOT NULL,
                        transfer_type TEXT NOT NULL DEFAULT 'share',
                        state TEXT NOT NULL,
                        submit_result_json TEXT,
                        discovered_files_json TEXT,
                        stable_observations INTEGER NOT NULL DEFAULT 0,
                        submitted_at DATETIME,
                        deadline_at DATETIME,
                        last_checked_at DATETIME,
                        created_at DATETIME NOT NULL,
                        updated_at DATETIME NOT NULL
                    );
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_transfer_active_url
                        ON transfer_job(url_hash, drive_id)
                        WHERE state NOT IN ('completed', 'failed', 'cancelled');

                    CREATE TABLE IF NOT EXISTS transfer_job_task (
                        transfer_job_id TEXT NOT NULL,
                        task_id TEXT NOT NULL UNIQUE,
                        PRIMARY KEY(transfer_job_id, task_id),
                        FOREIGN KEY(transfer_job_id) REFERENCES transfer_job(id) ON DELETE CASCADE,
                        FOREIGN KEY(task_id) REFERENCES pipeline_task(id) ON DELETE CASCADE
                    );

                    CREATE TABLE IF NOT EXISTS automation_schedule (
                        id TEXT PRIMARY KEY,
                        cron TEXT NOT NULL,
                        enabled BOOLEAN NOT NULL DEFAULT 1,
                        last_run_at DATETIME,
                        next_run_at DATETIME,
                        updated_at DATETIME NOT NULL
                    );

                    CREATE TABLE IF NOT EXISTS pan115_runtime_state (
                        drive_id TEXT PRIMARY KEY,
                        circuit_state TEXT NOT NULL DEFAULT 'closed',
                        circuit_until DATETIME,
                        risk_count INTEGER NOT NULL DEFAULT 0,
                        last_risk_at DATETIME,
                        last_request_at DATETIME,
                        credential_valid BOOLEAN,
                        queue_depth INTEGER NOT NULL DEFAULT 0,
                        updated_at DATETIME NOT NULL
                    );
                """)

                now = datetime.now().isoformat()
                conn.execute(
                    """INSERT OR IGNORE INTO automation_schedule
                       (id, cron, enabled, updated_at) VALUES (?, ?, 1, ?)""",
                    ("subscription.reconcile", "*/30 * * * *", now),
                )
                conn.execute(
                    """INSERT OR IGNORE INTO automation_schedule
                       (id, cron, enabled, updated_at) VALUES (?, ?, 1, ?)""",
                    ("emby.sync", "*/15 * * * *", now),
                )

                # Preserve the old loose task history as immutable legacy events.
                try:
                    old_logs = conn.execute("SELECT * FROM task_log").fetchall()
                    for row in old_logs:
                        conn.execute(
                            """INSERT OR IGNORE INTO pipeline_event
                               (id, task_id, subscription_id, stage, from_state,
                                to_state, level, detail, legacy_source_id, created_at)
                               VALUES (?, NULL, ?, ?, NULL, ?, ?, ?, ?, ?)""",
                            (
                                str(uuid.uuid4()), row["sub_id"], row["stage"],
                                row["status"],
                                "error" if row["status"] == "failed" else "info",
                                row["detail"], row["id"], row["created_at"],
                            ),
                        )
                except sqlite3.OperationalError:
                    pass

                conn.execute(
                    "INSERT INTO schema_migration (version, applied_at) VALUES (?, ?)",
                    ("v8_p0_pipeline", now),
                )

            # Migration v9: P1 candidate quality metadata used for deterministic sorting.
            if "v9_p1_candidate_quality" not in applied:
                logger.info("Applying migration v9_p1_candidate_quality...")
                for statement in [
                    "ALTER TABLE resource_candidate ADD COLUMN resolution TEXT",
                    "ALTER TABLE resource_candidate ADD COLUMN video_codec TEXT",
                    "ALTER TABLE resource_candidate ADD COLUMN dynamic_range TEXT",
                    "ALTER TABLE resource_candidate ADD COLUMN quality_score INTEGER NOT NULL DEFAULT 0",
                ]:
                    try:
                        conn.execute(statement)
                    except sqlite3.OperationalError as exc:
                        if "duplicate column" not in str(exc).lower():
                            raise
                conn.execute(
                    "INSERT INTO schema_migration (version, applied_at) VALUES (?, ?)",
                    ("v9_p1_candidate_quality", datetime.now().isoformat()),
                )

            # Migration v10: remember permanently invalid share links even
            # after their task automatically returns to search.
            if "v10_transfer_failure_code" not in applied:
                logger.info("Applying migration v10_transfer_failure_code...")
                try:
                    conn.execute("ALTER TABLE transfer_job ADD COLUMN failure_code TEXT")
                except sqlite3.OperationalError as exc:
                    if "duplicate column" not in str(exc).lower():
                        raise
                conn.execute(
                    "INSERT INTO schema_migration (version, applied_at) VALUES (?, ?)",
                    ("v10_transfer_failure_code", datetime.now().isoformat()),
                )

            if "v11_pansou_link_health" not in applied:
                logger.info("Applying migration v11_pansou_link_health...")
                for statement in [
                    "ALTER TABLE resource_candidate ADD COLUMN published_at DATETIME",
                    "ALTER TABLE resource_candidate ADD COLUMN work_title TEXT",
                    "ALTER TABLE pipeline_task ADD COLUMN forced_candidate_id TEXT",
                ]:
                    try:
                        conn.execute(statement)
                    except sqlite3.OperationalError as exc:
                        if "duplicate column" not in str(exc).lower():
                            raise
                conn.execute("""CREATE TABLE IF NOT EXISTS resource_link_health (
                    url_hash TEXT PRIMARY KEY, state TEXT NOT NULL, summary TEXT,
                    checked_at DATETIME NOT NULL, expires_at DATETIME,
                    cache_hit BOOLEAN NOT NULL DEFAULT 0, updated_at DATETIME NOT NULL
                )""")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_link_health_expiry ON resource_link_health(expires_at)")
                conn.execute("""CREATE TABLE IF NOT EXISTS pansou_runtime_state (
                    id INTEGER PRIMARY KEY CHECK (id = 1), healthy BOOLEAN,
                    auth_enabled BOOLEAN, channel_count INTEGER, plugin_count INTEGER,
                    last_checked_at DATETIME, error_code TEXT
                )""")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_transfer_invalid_url ON transfer_job(url_hash) WHERE failure_code = 'share_invalid'")
                # Older failures recorded the fact only on the task. Persist it on
                # the shared transfer job so future candidate filtering is O(1).
                conn.execute("""UPDATE transfer_job SET failure_code = 'share_invalid'
                    WHERE state = 'failed' AND failure_code IS NULL AND EXISTS (
                      SELECT 1 FROM transfer_job_task link JOIN pipeline_task task ON task.id = link.task_id
                      WHERE link.transfer_job_id = transfer_job.id AND task.failure_code = 'share_invalid'
                    )""")
                conn.execute(
                    "INSERT INTO schema_migration (version, applied_at) VALUES (?, ?)",
                    ("v11_pansou_link_health", datetime.now().isoformat()),
                )

            if "v12_resource_catalog" not in applied:
                logger.info("Applying migration v12_resource_catalog...")
                for statement in [
                    "ALTER TABLE resource_candidate ADD COLUMN resource_id TEXT",
                    "ALTER TABLE resource_candidate ADD COLUMN origin_id TEXT",
                    "ALTER TABLE resource_candidate ADD COLUMN share_hash TEXT",
                    "ALTER TABLE resource_candidate ADD COLUMN sources_json TEXT",
                    "ALTER TABLE resource_candidate ADD COLUMN match_reasons_json TEXT",
                    "ALTER TABLE resource_candidate ADD COLUMN auto_excluded BOOLEAN NOT NULL DEFAULT 0",
                    "ALTER TABLE resource_candidate ADD COLUMN source_count INTEGER NOT NULL DEFAULT 1",
                    "ALTER TABLE transfer_job ADD COLUMN share_hash TEXT",
                ]:
                    try:
                        conn.execute(statement)
                    except sqlite3.OperationalError as exc:
                        if "duplicate column" not in str(exc).lower():
                            raise
                conn.executescript("""
                    CREATE TABLE IF NOT EXISTS resource_item (
                        id TEXT PRIMARY KEY,
                        share_hash TEXT NOT NULL UNIQUE,
                        share_url TEXT NOT NULL,
                        cloud_type TEXT NOT NULL DEFAULT '115',
                        transfer_type TEXT NOT NULL DEFAULT 'share',
                        title TEXT NOT NULL,
                        work_title TEXT,
                        normalized_title TEXT NOT NULL,
                        permanent_state TEXT,
                        permanent_reason TEXT,
                        first_seen_at DATETIME NOT NULL,
                        last_seen_at DATETIME NOT NULL,
                        updated_at DATETIME NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_resource_item_title
                        ON resource_item(normalized_title);
                    CREATE INDEX IF NOT EXISTS idx_resource_item_state
                        ON resource_item(permanent_state);

                    CREATE TABLE IF NOT EXISTS resource_origin (
                        id TEXT PRIMARY KEY,
                        resource_id TEXT NOT NULL,
                        provider TEXT NOT NULL,
                        source_key TEXT NOT NULL,
                        source_name TEXT,
                        source_url TEXT,
                        title TEXT NOT NULL,
                        work_title TEXT,
                        access_code TEXT,
                        transfer_type TEXT NOT NULL DEFAULT 'share',
                        published_at DATETIME,
                        trust_score INTEGER NOT NULL DEFAULT 50,
                        enabled BOOLEAN NOT NULL DEFAULT 1,
                        metadata_json TEXT,
                        first_seen_at DATETIME NOT NULL,
                        last_seen_at DATETIME NOT NULL,
                        stale_at DATETIME,
                        failure_code TEXT,
                        failure_detail TEXT,
                        UNIQUE(provider, source_key),
                        FOREIGN KEY(resource_id) REFERENCES resource_item(id) ON DELETE CASCADE
                    );
                    CREATE INDEX IF NOT EXISTS idx_resource_origin_item
                        ON resource_origin(resource_id, enabled, trust_score DESC);
                    CREATE INDEX IF NOT EXISTS idx_resource_origin_provider
                        ON resource_origin(provider, last_seen_at DESC);

                    CREATE TABLE IF NOT EXISTS resource_query (
                        id TEXT PRIMARY KEY,
                        provider TEXT NOT NULL,
                        query_hash TEXT NOT NULL,
                        query_text TEXT NOT NULL,
                        media_kind TEXT,
                        season INTEGER,
                        state TEXT NOT NULL,
                        result_count INTEGER NOT NULL DEFAULT 0,
                        error_code TEXT,
                        requested_at DATETIME NOT NULL,
                        completed_at DATETIME,
                        expires_at DATETIME NOT NULL,
                        UNIQUE(provider, query_hash)
                    );
                    CREATE INDEX IF NOT EXISTS idx_resource_query_expiry
                        ON resource_query(provider, expires_at);

                    CREATE TABLE IF NOT EXISTS resource_query_result (
                        query_id TEXT NOT NULL,
                        resource_id TEXT NOT NULL,
                        origin_id TEXT,
                        rank INTEGER NOT NULL DEFAULT 0,
                        PRIMARY KEY(query_id, resource_id, origin_id),
                        FOREIGN KEY(query_id) REFERENCES resource_query(id) ON DELETE CASCADE,
                        FOREIGN KEY(resource_id) REFERENCES resource_item(id) ON DELETE CASCADE,
                        FOREIGN KEY(origin_id) REFERENCES resource_origin(id) ON DELETE SET NULL
                    );

                    CREATE TABLE IF NOT EXISTS resource_fetch_job (
                        id TEXT PRIMARY KEY,
                        provider TEXT NOT NULL,
                        query_hash TEXT NOT NULL,
                        query_text TEXT NOT NULL,
                        media_kind TEXT,
                        season INTEGER,
                        priority INTEGER NOT NULL DEFAULT 50,
                        reason TEXT,
                        state TEXT NOT NULL DEFAULT 'pending',
                        attempt_count INTEGER NOT NULL DEFAULT 0,
                        next_run_at DATETIME,
                        lease_until DATETIME,
                        error_code TEXT,
                        created_at DATETIME NOT NULL,
                        updated_at DATETIME NOT NULL,
                        completed_at DATETIME
                    );
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_resource_fetch_active
                        ON resource_fetch_job(provider, query_hash)
                        WHERE state IN ('pending', 'running');
                    CREATE INDEX IF NOT EXISTS idx_resource_fetch_runnable
                        ON resource_fetch_job(state, priority, next_run_at, lease_until);

                    CREATE TABLE IF NOT EXISTS resource_fetch_waiter (
                        job_id TEXT NOT NULL,
                        task_id TEXT NOT NULL,
                        created_at DATETIME NOT NULL,
                        PRIMARY KEY(job_id, task_id),
                        FOREIGN KEY(job_id) REFERENCES resource_fetch_job(id) ON DELETE CASCADE,
                        FOREIGN KEY(task_id) REFERENCES pipeline_task(id) ON DELETE CASCADE
                    );
                """)
                try:
                    conn.execute("""CREATE VIRTUAL TABLE IF NOT EXISTS resource_search_fts
                        USING fts5(resource_id UNINDEXED, title, work_title, tokenize='trigram')""")
                    conn.execute("""CREATE TABLE IF NOT EXISTS resource_search_capability (
                        id INTEGER PRIMARY KEY CHECK(id = 1), fts_trigram BOOLEAN NOT NULL
                    )""")
                    conn.execute(
                        "INSERT OR REPLACE INTO resource_search_capability(id, fts_trigram) VALUES(1, 1)"
                    )
                except sqlite3.OperationalError:
                    conn.execute("""CREATE VIRTUAL TABLE IF NOT EXISTS resource_search_fts
                        USING fts5(resource_id UNINDEXED, title, work_title, tokenize='unicode61')""")
                    conn.execute("""CREATE TABLE IF NOT EXISTS resource_search_capability (
                        id INTEGER PRIMARY KEY CHECK(id = 1), fts_trigram BOOLEAN NOT NULL
                    )""")
                    conn.execute(
                        "INSERT OR REPLACE INTO resource_search_capability(id, fts_trigram) VALUES(1, 0)"
                    )

                now = datetime.now().isoformat()
                old_candidates = conn.execute(
                    "SELECT * FROM resource_candidate ORDER BY created_at"
                ).fetchall()
                for row in old_candidates:
                    share_hash = resource_share_hash(row["url"])
                    existing = conn.execute(
                        "SELECT id FROM resource_item WHERE share_hash = ?", (share_hash,)
                    ).fetchone()
                    resource_id = existing["id"] if existing else str(uuid.uuid4())
                    if not existing:
                        conn.execute(
                            """INSERT INTO resource_item
                               (id, share_hash, share_url, cloud_type, title, work_title,
                                normalized_title, first_seen_at, last_seen_at, updated_at)
                               VALUES (?, ?, ?, '115', ?, ?, ?, ?, ?, ?)""",
                            (
                                resource_id, share_hash, normalize_share_url(row["url"]), row["title"],
                                row["work_title"], normalize_title(row["title"]),
                                row["created_at"] or now, row["created_at"] or now, now,
                            ),
                        )
                        conn.execute(
                            "INSERT INTO resource_search_fts(resource_id, title, work_title) VALUES (?, ?, ?)",
                            (resource_id, row["title"], row["work_title"] or ""),
                        )
                    origin_key = f"legacy:{row['id']}"
                    origin_id = str(uuid.uuid4())
                    conn.execute(
                        """INSERT OR IGNORE INTO resource_origin
                           (id, resource_id, provider, source_key, source_name,
                            source_url, title, work_title, published_at,
                            first_seen_at, last_seen_at)
                           VALUES (?, ?, 'pansou', ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            origin_id, resource_id, origin_key, row["source"],
                            normalize_share_url(row["url"]), row["title"], row["work_title"],
                            row["published_at"], row["created_at"] or now,
                            row["created_at"] or now,
                        ),
                    )
                    access_code = resource_access_code(row["url"])
                    if access_code:
                        conn.execute(
                            "UPDATE resource_origin SET access_code = ? WHERE provider = 'pansou' AND source_key = ?",
                            (access_code, origin_key),
                        )
                    stored_origin = conn.execute(
                        "SELECT id FROM resource_origin WHERE provider = 'pansou' AND source_key = ?",
                        (origin_key,),
                    ).fetchone()
                    conn.execute(
                        """UPDATE resource_candidate SET resource_id = ?, origin_id = ?,
                           share_hash = ?, sources_json = ?, match_reasons_json = ?
                           WHERE id = ?""",
                        (
                            resource_id, stored_origin["id"], share_hash,
                            json.dumps([row["source"]], ensure_ascii=False),
                            json.dumps([], ensure_ascii=False), row["id"],
                        ),
                    )
                transfers = conn.execute("SELECT id, url FROM transfer_job").fetchall()
                for row in transfers:
                    conn.execute(
                        "UPDATE transfer_job SET share_hash = ? WHERE id = ?",
                        (resource_share_hash(row["url"]), row["id"]),
                    )
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_transfer_share_hash ON transfer_job(share_hash, drive_id)"
                )
                conn.execute(
                    "INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)",
                    ("v12_resource_catalog", now),
                )

            if "v13_telegram_sources" not in applied:
                logger.info("Applying migration v13_telegram_sources...")
                conn.executescript("""
                    CREATE TABLE IF NOT EXISTS telegram_account_state (
                        id INTEGER PRIMARY KEY CHECK(id = 1),
                        status TEXT NOT NULL DEFAULT 'logged_out',
                        display_name TEXT,
                        username TEXT,
                        user_id TEXT,
                        phone_hint TEXT,
                        qr_token_hash TEXT,
                        qr_expires_at DATETIME,
                        flood_wait_until DATETIME,
                        last_error_code TEXT,
                        updated_at DATETIME NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS telegram_channel (
                        id TEXT PRIMARY KEY,
                        channel_id TEXT NOT NULL UNIQUE,
                        title TEXT NOT NULL,
                        username TEXT,
                        kind TEXT NOT NULL,
                        category TEXT,
                        trust_score INTEGER NOT NULL DEFAULT 50,
                        enabled BOOLEAN NOT NULL DEFAULT 1,
                        access_state TEXT NOT NULL DEFAULT 'available',
                        last_message_id INTEGER NOT NULL DEFAULT 0,
                        last_synced_at DATETIME,
                        last_error_code TEXT,
                        created_at DATETIME NOT NULL,
                        updated_at DATETIME NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_tg_channel_enabled
                        ON telegram_channel(enabled, last_synced_at);
                    CREATE TABLE IF NOT EXISTS telegram_message (
                        id TEXT PRIMARY KEY,
                        channel_id TEXT NOT NULL,
                        message_id INTEGER NOT NULL,
                        message_date DATETIME NOT NULL,
                        edited_at DATETIME,
                        text_excerpt TEXT,
                        reply_to_message_id INTEGER,
                        resource_count INTEGER NOT NULL DEFAULT 0,
                        deleted BOOLEAN NOT NULL DEFAULT 0,
                        created_at DATETIME NOT NULL,
                        updated_at DATETIME NOT NULL,
                        UNIQUE(channel_id, message_id),
                        FOREIGN KEY(channel_id) REFERENCES telegram_channel(id) ON DELETE CASCADE
                    );
                    CREATE INDEX IF NOT EXISTS idx_tg_message_date
                        ON telegram_message(channel_id, message_date DESC);
                    CREATE TABLE IF NOT EXISTS telegram_sync_event (
                        id TEXT PRIMARY KEY,
                        channel_id TEXT,
                        kind TEXT NOT NULL,
                        status TEXT NOT NULL,
                        detail TEXT,
                        message_count INTEGER NOT NULL DEFAULT 0,
                        resource_count INTEGER NOT NULL DEFAULT 0,
                        created_at DATETIME NOT NULL,
                        FOREIGN KEY(channel_id) REFERENCES telegram_channel(id) ON DELETE SET NULL
                    );
                    CREATE TABLE IF NOT EXISTS telegram_sync_job (
                        id TEXT PRIMARY KEY,
                        channel_id TEXT NOT NULL,
                        mode TEXT NOT NULL,
                        state TEXT NOT NULL DEFAULT 'pending',
                        priority INTEGER NOT NULL DEFAULT 50,
                        since_at DATETIME,
                        limit_count INTEGER NOT NULL DEFAULT 1000,
                        attempt_count INTEGER NOT NULL DEFAULT 0,
                        next_run_at DATETIME,
                        lease_until DATETIME,
                        created_at DATETIME NOT NULL,
                        updated_at DATETIME NOT NULL,
                        completed_at DATETIME,
                        FOREIGN KEY(channel_id) REFERENCES telegram_channel(id) ON DELETE CASCADE
                    );
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_tg_sync_active
                        ON telegram_sync_job(channel_id)
                        WHERE state IN ('pending', 'running');
                """)
                conn.execute(
                    """INSERT OR IGNORE INTO telegram_account_state
                       (id, status, updated_at) VALUES(1, 'logged_out', ?)""",
                    (datetime.now().isoformat(),),
                )
                conn.execute(
                    "INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)",
                    ("v13_telegram_sources", datetime.now().isoformat()),
                )

            if "v14_unified_job_center" not in applied:
                logger.info("Applying migration v14_unified_job_center...")
                conn.executescript("""
                    CREATE TABLE IF NOT EXISTS job_run (
                        id TEXT PRIMARY KEY,
                        module TEXT NOT NULL,
                        kind TEXT NOT NULL,
                        title TEXT NOT NULL,
                        source TEXT NOT NULL,
                        target_type TEXT,
                        target_id TEXT,
                        mode TEXT,
                        dedupe_key TEXT NOT NULL,
                        state TEXT NOT NULL DEFAULT 'queued',
                        priority INTEGER NOT NULL DEFAULT 50,
                        stage TEXT,
                        progress_current INTEGER NOT NULL DEFAULT 0,
                        progress_total INTEGER,
                        progress_unit TEXT,
                        progress_indeterminate BOOLEAN NOT NULL DEFAULT 0,
                        failure_code TEXT,
                        failure_detail TEXT,
                        metadata_json TEXT NOT NULL DEFAULT '{}',
                        cancel_requested BOOLEAN NOT NULL DEFAULT 0,
                        attempt_count INTEGER NOT NULL DEFAULT 0,
                        next_run_at DATETIME,
                        lease_until DATETIME,
                        created_at DATETIME NOT NULL,
                        started_at DATETIME,
                        updated_at DATETIME NOT NULL,
                        completed_at DATETIME
                    );
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_job_run_active_dedupe
                        ON job_run(dedupe_key)
                        WHERE state IN (
                            'queued', 'running', 'waiting_user', 'waiting_retry'
                        );
                    CREATE INDEX IF NOT EXISTS idx_job_run_queue
                        ON job_run(state, priority, next_run_at, lease_until, created_at);
                    CREATE INDEX IF NOT EXISTS idx_job_run_module_updated
                        ON job_run(module, updated_at DESC);

                    CREATE TABLE IF NOT EXISTS job_relation (
                        job_id TEXT NOT NULL,
                        item_type TEXT NOT NULL,
                        item_id TEXT NOT NULL,
                        relation_type TEXT NOT NULL,
                        title TEXT,
                        created_at DATETIME NOT NULL,
                        PRIMARY KEY(job_id, item_type, item_id, relation_type),
                        FOREIGN KEY(job_id) REFERENCES job_run(id) ON DELETE CASCADE
                    );
                    CREATE INDEX IF NOT EXISTS idx_job_relation_item
                        ON job_relation(item_type, item_id);

                    CREATE TABLE IF NOT EXISTS job_event (
                        id TEXT PRIMARY KEY,
                        job_id TEXT NOT NULL,
                        stage TEXT,
                        from_state TEXT,
                        to_state TEXT,
                        detail TEXT,
                        progress_current INTEGER,
                        progress_total INTEGER,
                        created_at DATETIME NOT NULL,
                        FOREIGN KEY(job_id) REFERENCES job_run(id) ON DELETE CASCADE
                    );
                    CREATE INDEX IF NOT EXISTS idx_job_event_job_created
                        ON job_event(job_id, created_at);
                """)
                conn.execute(
                    "INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)",
                    ("v14_unified_job_center", datetime.now().isoformat()),
                )

            if "v15_resource_library" not in applied:
                logger.info("Applying migration v15_resource_library...")
                for statement in [
                    "ALTER TABLE resource_item ADD COLUMN suspected_state TEXT",
                    "ALTER TABLE resource_item ADD COLUMN suspected_reason TEXT",
                    "ALTER TABLE resource_item ADD COLUMN suspected_at DATETIME",
                    "ALTER TABLE resource_item ADD COLUMN permanent_verified_at DATETIME",
                    "ALTER TABLE resource_item ADD COLUMN permanent_source TEXT",
                    "ALTER TABLE resource_item ADD COLUMN last_recheck_at DATETIME",
                    "ALTER TABLE resource_item ADD COLUMN last_recheck_result TEXT",
                    "ALTER TABLE resource_origin ADD COLUMN health_url_hash TEXT",
                ]:
                    try:
                        conn.execute(statement)
                    except sqlite3.OperationalError as exc:
                        if "duplicate column" not in str(exc).lower():
                            raise
                conn.executescript("""
                    CREATE TABLE IF NOT EXISTS resource_validation_event (
                        id TEXT PRIMARY KEY,
                        resource_id TEXT NOT NULL,
                        origin_id TEXT,
                        job_id TEXT,
                        kind TEXT NOT NULL,
                        result_code TEXT NOT NULL,
                        previous_state TEXT,
                        new_state TEXT,
                        detail TEXT,
                        created_at DATETIME NOT NULL,
                        FOREIGN KEY(resource_id) REFERENCES resource_item(id) ON DELETE CASCADE,
                        FOREIGN KEY(origin_id) REFERENCES resource_origin(id) ON DELETE SET NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_resource_validation_event_item
                        ON resource_validation_event(resource_id, created_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_resource_item_last_seen
                        ON resource_item(last_seen_at DESC, id);
                    CREATE INDEX IF NOT EXISTS idx_resource_item_first_seen
                        ON resource_item(first_seen_at DESC, id);
                    CREATE INDEX IF NOT EXISTS idx_resource_item_suspected
                        ON resource_item(suspected_state, last_seen_at DESC);
                    CREATE INDEX IF NOT EXISTS idx_resource_origin_filter
                        ON resource_origin(provider, enabled, stale_at, resource_id);
                    CREATE INDEX IF NOT EXISTS idx_resource_origin_health
                        ON resource_origin(health_url_hash);
                """)
                now = datetime.now().isoformat()
                origins = conn.execute(
                    """SELECT origin.id, item.share_url, origin.access_code
                       FROM resource_origin origin
                       JOIN resource_item item ON item.id = origin.resource_id"""
                ).fetchall()
                for origin in origins:
                    conn.execute(
                        "UPDATE resource_origin SET health_url_hash = ? WHERE id = ?",
                        (
                            resource_url_hash(
                                resource_url_with_access(
                                    origin["share_url"], origin["access_code"]
                                )
                            ),
                            origin["id"],
                        ),
                    )
                legacy = conn.execute(
                    """SELECT id, permanent_state, permanent_reason, updated_at
                       FROM resource_item WHERE permanent_state IS NOT NULL"""
                ).fetchall()
                for row in legacy:
                    conn.execute(
                        """UPDATE resource_item
                           SET permanent_verified_at = COALESCE(permanent_verified_at, ?),
                               permanent_source = COALESCE(permanent_source, 'legacy')
                           WHERE id = ?""",
                        (row["updated_at"] or now, row["id"]),
                    )
                    conn.execute(
                        """INSERT OR IGNORE INTO resource_validation_event
                           (id, resource_id, kind, result_code, previous_state,
                            new_state, detail, created_at)
                           VALUES (?, ?, 'legacy_import', ?, NULL, ?, ?, ?)""",
                        (
                            str(uuid.uuid5(
                                uuid.NAMESPACE_URL,
                                f"resource-validation:legacy:{row['id']}",
                            )),
                            row["id"], row["permanent_state"],
                            row["permanent_state"], row["permanent_reason"],
                            row["updated_at"] or now,
                        ),
                    )
                # Rebuild the index once so legacy resources and title updates
                # made before v15 are searchable from the resource library.
                conn.execute("DELETE FROM resource_search_fts")
                conn.execute(
                    """INSERT INTO resource_search_fts(resource_id, title, work_title)
                       SELECT id, title, COALESCE(work_title, '') FROM resource_item"""
                )
                conn.execute(
                    "INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)",
                    ("v15_resource_library", now),
                )

            run_post_v15_migrations(conn, applied)
        logger.info("Database migrations check complete.")

# ----------------- REPOSITORIES -----------------

class CloudDriveRepo:
    def __init__(self, conn: sqlite3.Connection = None):
        self.conn = conn or Database.get_connection()

    def fetch_all(self) -> List[Dict[str, Any]]:
        cursor = self.conn.cursor()
        cursor.execute("SELECT * FROM cloud_drive_instance ORDER BY created_at DESC")
        drives = []
        for row in cursor.fetchall():
            d = dict(row)
            d["is_default"] = bool(d["is_default"])
            # Load configs
            c_cursor = self.conn.cursor()
            c_cursor.execute("SELECT key, value FROM cloud_drive_config WHERE drive_id = ?", (d["id"],))
            configs = {}
            for crow in c_cursor.fetchall():
                try:
                    configs[crow["key"]] = json.loads(crow["value"])
                except Exception:
                    configs[crow["key"]] = crow["value"]
            d["configs"] = configs
            drives.append(d)
        return drives

    def add(self, drive: Dict[str, Any]):
        created_at = datetime.now().isoformat()
        with self.conn:
            self.conn.execute(
                """INSERT OR REPLACE INTO cloud_drive_instance (id, name, kind, is_default, created_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (drive["id"], drive["name"], drive["kind"], 1 if drive.get("is_default") else 0, created_at)
            )
            for k, v in drive.get("configs", {}).items():
                val_str = json.dumps(v) if isinstance(v, (dict, list)) else str(v)
                self.conn.execute(
                    """INSERT OR REPLACE INTO cloud_drive_config (drive_id, key, value)
                       VALUES (?, ?, ?)""",
                    (drive["id"], k, val_str)
                )

    def delete(self, id: str):
        with self.conn:
            self.conn.execute("DELETE FROM cloud_drive_config WHERE drive_id = ?", (id,))
            self.conn.execute("DELETE FROM cloud_drive_instance WHERE id = ?", (id,))


class MediaServerRepo:
    def __init__(self, conn: sqlite3.Connection = None):
        self.conn = conn or Database.get_connection()

    def fetch_all(self) -> List[Dict[str, Any]]:
        cursor = self.conn.cursor()
        cursor.execute("SELECT * FROM media_server_instance ORDER BY created_at DESC")
        servers = []
        for row in cursor.fetchall():
            s = dict(row)
            s["is_default"] = bool(s["is_default"])
            servers.append(s)
        return servers

    def add(self, server: Dict[str, Any]):
        created_at = datetime.now().isoformat()
        with self.conn:
            self.conn.execute(
                """INSERT OR REPLACE INTO media_server_instance (id, name, kind, url, api_key, redirect_port, is_default, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (server["id"], server["name"], server["kind"], server["url"], server.get("api_key"),
                 server.get("redirect_port", 11580), 1 if server.get("is_default") else 0, created_at)
            )

    def delete(self, id: str):
        with self.conn:
            self.conn.execute("DELETE FROM media_server_instance WHERE id = ?", (id,))


class SubscriptionRepo:
    def __init__(self, conn: sqlite3.Connection = None):
        self.conn = conn or Database.get_connection()

    def fetch_all(self, include_archived: bool = False) -> List[Dict[str, Any]]:
        cursor = self.conn.cursor()
        if include_archived:
            cursor.execute("SELECT * FROM subscription ORDER BY created_at DESC")
        else:
            cursor.execute(
                """SELECT * FROM subscription
                   WHERE archived_at IS NULL
                   ORDER BY created_at DESC"""
            )
        subs = []
        for row in cursor.fetchall():
            s = dict(row)
            s["enabled"] = bool(s["enabled"])
            s["best_version"] = bool(s["best_version"])
            subs.append(s)
        return subs

    def fetch_with_counts(
        self, include_archived: bool = False
    ) -> List[Dict[str, Any]]:
        archived = "" if include_archived else "WHERE sub.archived_at IS NULL"
        rows = self.conn.execute(
            f"""
            WITH task_counts AS (
              SELECT subscription_id, COUNT(*) AS task_count,
                     SUM(CASE WHEN state NOT IN
                       ('completed', 'cancelled', 'failed')
                       THEN 1 ELSE 0 END) AS active_count
                FROM pipeline_task GROUP BY subscription_id
            ),
            expected AS (
              SELECT sub.id AS subscription_id, COUNT(*) AS expected_count,
                     SUM(CASE WHEN NOT EXISTS (
                       SELECT 1 FROM emby_episode_snapshot present
                        WHERE present.tmdb_id = episode.tmdb_id
                          AND present.season = episode.season
                          AND present.episode = episode.episode
                     ) THEN 1 ELSE 0 END) AS missing_count
                FROM subscription sub
                JOIN tmdb_episode_cache episode
                  ON episode.tmdb_id = sub.tmdb_id AND episode.aired = 1
                 AND (sub.season IS NULL OR sub.season = episode.season)
                 AND episode.episode >= COALESCE(sub.start_episode, 1)
               WHERE sub.kind = 'tv'
               GROUP BY sub.id
            ),
            movie_present AS (
              SELECT sub.id AS subscription_id, COUNT(media.id) AS present_count
                FROM subscription sub
                LEFT JOIN emby_media_snapshot media
                  ON media.tmdb_id = sub.tmdb_id AND media.kind = 'movie'
               WHERE sub.kind = 'movie' GROUP BY sub.id
            )
            SELECT sub.*,
                   COALESCE(task_counts.task_count, 0) AS task_count,
                   COALESCE(task_counts.active_count, 0) AS active_count,
                   COALESCE(expected.expected_count, 0) AS expected_count,
                   COALESCE(expected.missing_count, 0) AS missing_count,
                   COALESCE(movie_present.present_count, 0) AS movie_present
              FROM subscription sub
              LEFT JOIN task_counts ON task_counts.subscription_id = sub.id
              LEFT JOIN expected ON expected.subscription_id = sub.id
              LEFT JOIN movie_present
                ON movie_present.subscription_id = sub.id
              {archived}
             ORDER BY sub.created_at DESC
            """
        ).fetchall()
        result = []
        for raw in rows:
            item = dict(raw)
            item["enabled"] = bool(item["enabled"])
            item["best_version"] = bool(item["best_version"])
            result.append(item)
        return result

    def add(self, sub: Dict[str, Any]) -> Dict[str, Any]:
        created_at = datetime.now().isoformat()
        poster = sub.get("poster_path") or sub.get("posterPath")
        with self.conn:
            archived = self.conn.execute(
                """SELECT id FROM subscription
                   WHERE tmdb_id = ? AND kind = ?
                     AND COALESCE(season, -1) = COALESCE(?, -1)
                     AND archived_at IS NOT NULL
                   ORDER BY archived_at DESC LIMIT 1""",
                (sub["tmdb_id"], sub["kind"], sub.get("season")),
            ).fetchone()
            subscription_id = archived["id"] if archived else sub["id"]
            self.conn.execute(
                """INSERT INTO subscription
                   (id, title, tmdb_id, season, kind, enabled, created_at,
                    best_version, quality, resolution, start_episode, category,
                    aliases, poster_path, original_title, release_date,
                    first_air_date, archived_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                   ON CONFLICT(id) DO UPDATE SET
                       title = excluded.title,
                       enabled = excluded.enabled,
                       best_version = excluded.best_version,
                       quality = excluded.quality,
                       resolution = excluded.resolution,
                       start_episode = excluded.start_episode,
                       category = excluded.category,
                       aliases = excluded.aliases,
                       poster_path = excluded.poster_path,
                       original_title = excluded.original_title,
                       release_date = COALESCE(excluded.release_date, subscription.release_date),
                       first_air_date = COALESCE(excluded.first_air_date, subscription.first_air_date),
                       archived_at = NULL""",
                (subscription_id, sub["title"], sub["tmdb_id"], sub.get("season"), sub["kind"],
                 1 if sub.get("enabled", True) else 0, created_at,
                 1 if sub.get("best_version", False) else 0, sub.get("quality"), sub.get("resolution"), sub.get("start_episode"),
                 sub.get("category", "剧集"), sub.get("aliases", ""), poster,
                 sub.get("original_title") or sub.get("originalTitle"),
                 sub.get("release_date") or sub.get("releaseDate"),
                 sub.get("first_air_date") or sub.get("firstAirDate"))
            )
        return {"id": subscription_id, "restored": bool(archived)}

    def delete(self, id: str):
        with self.conn:
            self.conn.execute(
                """UPDATE subscription
                   SET enabled = 0, archived_at = ?
                   WHERE id = ? AND archived_at IS NULL""",
                (datetime.now().isoformat(), id),
            )
            self.conn.execute(
                """UPDATE pipeline_task
                   SET state = 'cancelled', updated_at = ?
                   WHERE subscription_id = ?
                     AND state = 'pending_search'""",
                (datetime.now().isoformat(), id),
            )

    def restore(self, id: str) -> bool:
        with self.conn:
            cursor = self.conn.execute(
                """UPDATE subscription
                   SET enabled = 1, archived_at = NULL
                   WHERE id = ? AND archived_at IS NOT NULL""",
                (id,),
            )
        return cursor.rowcount > 0

    def update_settings(self, id: str, best_version: bool, quality: Optional[str], resolution: Optional[str], start_episode: Optional[int], category: Optional[str] = None, aliases: Optional[str] = None):
        with self.conn:
            self.conn.execute(
                """UPDATE subscription
                   SET best_version = ?, quality = ?, resolution = ?, start_episode = ?,
                       category = COALESCE(?, category), aliases = COALESCE(?, aliases)
                   WHERE id = ?""",
                (1 if best_version else 0, quality, resolution, start_episode, category, aliases, id)
            )


class NotifyChannelRepo:
    def __init__(self, conn: sqlite3.Connection = None):
        self.conn = conn or Database.get_connection()

    def fetch_all(self) -> List[Dict[str, Any]]:
        cursor = self.conn.cursor()
        cursor.execute("SELECT * FROM notify_channel")
        channels = []
        for row in cursor.fetchall():
            c = dict(row)
            c["enabled"] = bool(c["enabled"])
            channels.append(c)
        return channels

    def add(self, channel: Dict[str, Any]):
        with self.conn:
            self.conn.execute(
                """INSERT OR REPLACE INTO notify_channel (id, kind, name, route_pattern, enabled)
                   VALUES (?, ?, ?, ?, ?)""",
                (channel["id"], channel["kind"], channel["name"], channel.get("route_pattern", "*"), 1 if channel.get("enabled", True) else 0)
            )

    def delete(self, channel_id: str):
        with self.conn:
            self.conn.execute("DELETE FROM notify_channel WHERE id = ?", (channel_id,))
