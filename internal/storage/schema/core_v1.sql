-- AutoMedia v7.0 core.db schema (high-value, low-frequency, daily Online Backup)
PRAGMA foreign_keys = ON;
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;

-- 1. 主作品表（唯一持有 primary_tmdb_id，作为全站交付与 Emby 刮削权威坐标）
CREATE TABLE IF NOT EXISTS media_work (
    id              TEXT PRIMARY KEY,          -- 例如 "tv:259231" 或 "movie:12345"
    media_type      TEXT NOT NULL CHECK (media_type IN ('tv', 'movie')),
    primary_tmdb_id INTEGER NOT NULL UNIQUE,
    title           TEXT NOT NULL,
    original_title  TEXT NOT NULL DEFAULT '',
    year            INTEGER,
    airing_status   TEXT NOT NULL DEFAULT '',  -- airing / ended / upcoming
    poster_path     TEXT NOT NULL DEFAULT '',
    updated_at      TEXT NOT NULL
);

-- 2. 统一外部锚点表（一表通吃双/多 TMDB 别名号、豆瓣季级锚点、Bangumi 分集锚点、IMDb）
CREATE TABLE IF NOT EXISTS work_external_anchor (
    id              TEXT PRIMARY KEY,
    primary_work_id TEXT NOT NULL REFERENCES media_work(id) ON DELETE CASCADE,
    provider        TEXT NOT NULL CHECK (provider IN ('tmdb_alias', 'douban', 'bangumi', 'imdb')),
    external_id     TEXT NOT NULL,
    title           TEXT NOT NULL DEFAULT '',
    aliases_json    TEXT NOT NULL DEFAULT '[]',
    first_air_date  TEXT NOT NULL DEFAULT '',
    episode_count   INTEGER,
    mapped_season   INTEGER,                   -- 例如豆瓣《逆天邪神年番1》直接锚定主号 Season 2
    state           TEXT NOT NULL CHECK (state IN ('active', 'withdrawn')) DEFAULT 'active',
    revision        INTEGER NOT NULL DEFAULT 1,
    snapshot_json   TEXT NOT NULL DEFAULT '{}',-- CAS 不可变观测快照
    audit_json      TEXT NOT NULL DEFAULT '{}',
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_anchor_active_unique
    ON work_external_anchor(provider, external_id) WHERE state = 'active';
CREATE INDEX IF NOT EXISTS idx_anchor_work
    ON work_external_anchor(primary_work_id, provider, state);

-- 3. 同族兄弟条目名单（防误绑合集篇 + 残缺剧集组播出日期对照）
CREATE TABLE IF NOT EXISTS tmdb_sibling (
    id              TEXT PRIMARY KEY,
    owner_work_id   TEXT NOT NULL REFERENCES media_work(id) ON DELETE CASCADE,
    sibling_tmdb_id INTEGER NOT NULL,
    title           TEXT NOT NULL,
    first_air_date  TEXT NOT NULL DEFAULT '',
    marker          TEXT NOT NULL DEFAULT '',  -- 如「合集篇」「年番」「Ⅱ」
    role            TEXT NOT NULL CHECK (role IN ('blocked', 'date_ref', 'promoted_alias')) DEFAULT 'blocked',
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    UNIQUE(owner_work_id, sibling_tmdb_id)
);

-- 4. 标准集数坐标表（电影为 S00E00 单条记录）
CREATE TABLE IF NOT EXISTS media_episode (
    id              TEXT PRIMARY KEY,          -- 例如 "tv:259231:S01E02"
    work_id         TEXT NOT NULL REFERENCES media_work(id) ON DELETE CASCADE,
    season_number   INTEGER NOT NULL,
    episode_number  INTEGER NOT NULL,
    air_date        TEXT NOT NULL DEFAULT '',
    title           TEXT NOT NULL DEFAULT '',
    runtime_minutes INTEGER,
    UNIQUE(work_id, season_number, episode_number)
);

-- 5. 可撤回集数坐标重定向表（双 TMDB 号有限坐标映射对，禁止环路）
CREATE TABLE IF NOT EXISTS episode_redirect (
    id                   TEXT PRIMARY KEY,
    anchor_id            TEXT NOT NULL REFERENCES work_external_anchor(id) ON DELETE CASCADE,
    alias_provider       TEXT NOT NULL,
    alias_external_id    TEXT NOT NULL,
    alias_season         INTEGER NOT NULL,
    alias_episode        INTEGER NOT NULL,
    canonical_episode_id TEXT NOT NULL REFERENCES media_episode(id) ON DELETE CASCADE,
    state                TEXT NOT NULL CHECK (state IN ('active', 'withdrawn')) DEFAULT 'active',
    updated_at           TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_redirect_active_source
    ON episode_redirect(alias_provider, alias_external_id, alias_season, alias_episode) WHERE state = 'active';

-- 6. 有限编号分段审定表（Finite Numbering Segments，严禁线性 offset 猜测）
CREATE TABLE IF NOT EXISTS numbering_segment_rule (
    id                TEXT PRIMARY KEY,
    work_id           TEXT NOT NULL REFERENCES media_work(id) ON DELETE CASCADE,
    source_origin     TEXT NOT NULL,           -- 频道 / 字幕组 / 来源标识
    source_season     INTEGER,                 -- NULL 表示绝对集数
    source_ep_start   INTEGER NOT NULL,
    source_ep_end     INTEGER NOT NULL,
    target_season     INTEGER NOT NULL,
    target_ep_start   INTEGER NOT NULL,
    state             TEXT NOT NULL CHECK (state IN ('active', 'withdrawn')) DEFAULT 'active',
    reviewed_by       TEXT NOT NULL DEFAULT 'user',
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL,
    CHECK (source_ep_end >= source_ep_start)
);

-- 7. 订阅声明表（表达长期期望终态，由 Reconciler 持续对账）
CREATE TABLE IF NOT EXISTS subscription (
    id                  TEXT PRIMARY KEY,
    work_id             TEXT NOT NULL REFERENCES media_work(id) ON DELETE CASCADE,
    season_number       INTEGER,               -- NULL 表示电影或全季
    status              TEXT NOT NULL CHECK (status IN ('active', 'paused', 'completed', 'archived')) DEFAULT 'active',
    quality_policy_json TEXT NOT NULL DEFAULT '{}',
    source_pref_json    TEXT NOT NULL DEFAULT '{}',
    auto_upgrade        INTEGER NOT NULL DEFAULT 0,
    upgrade_budget_day  INTEGER NOT NULL DEFAULT 3,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);

-- 8. 媒体库权威资产表（云端真实文件 + 本地 STRM 凭证 + 实测规格）
CREATE TABLE IF NOT EXISTS media_asset (
    id                  TEXT PRIMARY KEY,
    work_id             TEXT NOT NULL REFERENCES media_work(id),
    episode_id          TEXT NOT NULL REFERENCES media_episode(id),
    provider            TEXT NOT NULL DEFAULT 'pan115',
    remote_id           TEXT NOT NULL,         -- 通用云端文件 ID（115 特有字段存 provider_meta_json）
    remote_path         TEXT NOT NULL,
    provider_meta_json  TEXT NOT NULL DEFAULT '{}',
    file_size_bytes     INTEGER,
    strm_path           TEXT NOT NULL DEFAULT '',
    resolution          TEXT NOT NULL DEFAULT '',
    hdr_format          TEXT NOT NULL DEFAULT '',
    bit_depth           INTEGER,
    specs_verified      INTEGER NOT NULL DEFAULT 0,
    status              TEXT NOT NULL CHECK (status IN ('active', 'replaced', 'recycled', 'unverified', 'missing')) DEFAULT 'active',
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_asset_episode_status ON media_asset(episode_id, status);

-- 9. 统一配置键值表（路径配置变更必须经过 PathResolver Dry-Run 预检）
CREATE TABLE IF NOT EXISTS app_config (
    section     TEXT NOT NULL,
    key         TEXT NOT NULL,
    value_json  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    PRIMARY KEY (section, key)
);

-- Written only when the operator explicitly changes console account settings.
CREATE TABLE IF NOT EXISTS console_account (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    username TEXT NOT NULL,
    generation TEXT NOT NULL,
    salt BLOB NOT NULL,
    verifier BLOB NOT NULL
);
