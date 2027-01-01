-- AutoMedia v7.0 runtime.db schema (high-frequency, regenerable, TTL auto-cleanup & VACUUM)
PRAGMA foreign_keys = ON;
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;

-- 1. 统一媒体获取单（订阅缺集 / 自动洗版 / 手动洗版 / 人工入库 / 消息补集全部收口）
CREATE TABLE IF NOT EXISTS acquisition_order (
    id                   TEXT PRIMARY KEY,
    work_id              TEXT NOT NULL,
    canonical_episode_id TEXT NOT NULL,
    trigger_type         TEXT NOT NULL CHECK (trigger_type IN ('subscription', 'auto_upgrade', 'manual_wash', 'manual_import', 'message_intake')),
    trigger_ref_id       TEXT NOT NULL DEFAULT '',
    lane                 TEXT NOT NULL CHECK (lane IN ('express', 'unattended')) DEFAULT 'unattended',
    stage                TEXT NOT NULL CHECK (stage IN ('search', 'select', 'transfer', 'organize', 'deliver')),
    status               TEXT NOT NULL CHECK (status IN ('queued', 'running', 'waiting_resource', 'waiting_user', 'succeeded', 'failed', 'cancelled')),
    target_spec_json     TEXT NOT NULL DEFAULT '{}',
    replace_asset_id     TEXT NOT NULL DEFAULT '',
    selected_resource_id TEXT NOT NULL DEFAULT '',
    -- 互斥锁键：活跃态等于 canonical_episode_id，终态置 NULL，天然取代多套 reservation 表
    active_lock_key      TEXT UNIQUE,
    failure_code         TEXT NOT NULL DEFAULT '',
    failure_reason       TEXT NOT NULL DEFAULT '',
    retry_count          INTEGER NOT NULL DEFAULT 0,
    next_retry_at        TEXT,
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_order_lane_state ON acquisition_order(lane, stage, status);
CREATE INDEX IF NOT EXISTS idx_order_work ON acquisition_order(work_id, status);

-- 2. 转存合单执行表（Write-Ahead Intent + 115 任务级隔离临时目录）
CREATE TABLE IF NOT EXISTS transfer_execution (
    id                  TEXT PRIMARY KEY,
    provider            TEXT NOT NULL DEFAULT 'pan115',
    transfer_mode       TEXT NOT NULL CHECK (transfer_mode IN ('share_receive', 'offline_download', 'local_adopt')),
    canonical_link_key  TEXT NOT NULL,         -- 归一化分享码或磁力 info_hash，用于 Transfer Coalescer 合单
    source_url          TEXT NOT NULL,
    access_code         TEXT NOT NULL DEFAULT '',
    idempotency_key     TEXT NOT NULL UNIQUE,  -- Write-Ahead Intent 幂等键，物理防断电重复提交
    isolated_dir_path   TEXT NOT NULL,         -- 如 "/MediaTemp/_am_job_<id>"
    isolated_dir_cid    TEXT NOT NULL DEFAULT '',
    provider_task_id    TEXT NOT NULL DEFAULT '',
    permit_json         TEXT NOT NULL DEFAULT '{}', -- 冻结的 One-shot SubmitPermit
    state               TEXT NOT NULL CHECK (state IN ('preparing', 'submitting', 'polling', 'unknown_remote', 'ready', 'cleaned', 'failed', 'cancelled')),
    received_files_json TEXT NOT NULL DEFAULT '[]',
    error_code          TEXT NOT NULL DEFAULT '',
    error_message       TEXT NOT NULL DEFAULT '',
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_transfer_state ON transfer_execution(state, updated_at);

-- 3. 订单与合单转存多对多关联表（支持 40 集老剧一次转存复用结算）
CREATE TABLE IF NOT EXISTS order_transfer_link (
    order_id    TEXT NOT NULL REFERENCES acquisition_order(id) ON DELETE CASCADE,
    transfer_id TEXT NOT NULL REFERENCES transfer_execution(id) ON DELETE CASCADE,
    PRIMARY KEY (order_id, transfer_id)
);

-- 4. 通用后台作业表（双轨 JobCenter 持久化队列，内存事件仅作加速提示）
CREATE TABLE IF NOT EXISTS job_run (
    id               TEXT PRIMARY KEY,
    lane             TEXT NOT NULL CHECK (lane IN ('express', 'unattended')) DEFAULT 'unattended',
    job_kind         TEXT NOT NULL,
    dedupe_key       TEXT,
    payload_json     TEXT NOT NULL DEFAULT '{}',
    status           TEXT NOT NULL CHECK (status IN ('queued', 'running', 'succeeded', 'failed', 'cancelled')),
    priority         INTEGER NOT NULL DEFAULT 100,
    lease_owner      TEXT NOT NULL DEFAULT '',
    lease_expires_at TEXT,
    run_after        TEXT,
    attempt          INTEGER NOT NULL DEFAULT 0,
    max_attempts     INTEGER NOT NULL DEFAULT 3,
    last_error       TEXT NOT NULL DEFAULT '',
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_job_poll ON job_run(lane, status, priority, run_after);

-- 5. 全局死链负缓存与发布源信誉表
CREATE TABLE IF NOT EXISTS link_negative_cache (
    canonical_link_key TEXT PRIMARY KEY,
    reason_code        TEXT NOT NULL,
    expires_at         TEXT,                   -- NULL 表示永久失效
    created_at         TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS source_reputation (
    source_origin      TEXT PRIMARY KEY,
    matched_count      INTEGER NOT NULL DEFAULT 0,
    failed_count       INTEGER NOT NULL DEFAULT 0,
    spec_verified_hits INTEGER NOT NULL DEFAULT 0,
    score              REAL NOT NULL DEFAULT 0.5,
    updated_at         TEXT NOT NULL
);

-- 6. 单集全链路 Trace 审计事件流
CREATE TABLE IF NOT EXISTS order_event (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id             TEXT NOT NULL,
    canonical_episode_id TEXT NOT NULL,
    stage                TEXT NOT NULL,
    event_type           TEXT NOT NULL,
    summary              TEXT NOT NULL,
    detail_json          TEXT NOT NULL DEFAULT '{}',
    created_at           TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_event_episode ON order_event(canonical_episode_id, id DESC);

-- 7. 盘搜/外部资源检索命中读模型（与负缓存联动，供资源检索页与缺集中心实时展示）
CREATE TABLE IF NOT EXISTS discovered_resource (
    id                 TEXT PRIMARY KEY,
    work_id            TEXT NOT NULL DEFAULT '',
    work_title         TEXT NOT NULL DEFAULT '',
    subscription_id    TEXT NOT NULL DEFAULT '',
    title              TEXT NOT NULL,
    share_url          TEXT NOT NULL,
    access_code        TEXT NOT NULL DEFAULT '',
    link_type          TEXT NOT NULL DEFAULT 'pan115_share',
    provider           TEXT NOT NULL DEFAULT 'pansou',
    source_name        TEXT NOT NULL DEFAULT '',
    matched            INTEGER NOT NULL DEFAULT 0,
    blocked            INTEGER NOT NULL DEFAULT 0,
    resolve_reason     TEXT NOT NULL DEFAULT '',
    coverage_label     TEXT NOT NULL DEFAULT '',
    link_state         TEXT NOT NULL DEFAULT 'unchecked',
    published_at       TEXT NOT NULL DEFAULT '',
    checked_at         TEXT NOT NULL DEFAULT '',
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_resource_work ON discovered_resource(work_id, matched, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_resource_state ON discovered_resource(link_state, updated_at DESC);

-- Browser credentials are not part of the restorable media/config backup.
-- No raw bearer, CSRF token or reusable password is stored here.
CREATE TABLE IF NOT EXISTS console_session (
    lookup_key TEXT PRIMARY KEY NOT NULL,
    expires_unix INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS console_session_expiry ON console_session(expires_unix);


-- A queued/reserved player order cannot gain new authority from a later
-- cancellation and restoration of the same subscription.
CREATE TABLE IF NOT EXISTS player_order_authorization (
    order_id TEXT PRIMARY KEY REFERENCES acquisition_order(id) ON DELETE CASCADE,
    subscription_id TEXT NOT NULL,
    principal_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    principal_generation INTEGER NOT NULL,
    incarnation TEXT NOT NULL,
    protocol_binding TEXT NOT NULL
);
