"""同一部剧在 TMDB 上的第二个号，记下来。

TMDB 的目录本身就把这些国漫拆成了好几条：斩神之凡尘神域 259231 之外还有
「合集篇」326835、「Ⅱ」326556、「斩神 第2季」326935；遮天 224839 之外还有一条
首播日一模一样的「遮天 年番」303820。发布组的帖子里从来不写这些号——问题出在
目录，不在帖子。

这一层名单有两个用处，都不改坐标语义：

* **当日期表**。``season_alias`` 的候选原来只能来自订阅自己那个号的剧集组，而
  剧集组常常是残的（遮天的「年番」组停在 E157，文件已经到 E179）。兄弟条目是
  独立的完整条目，它手里有那段播出日期，拿来和本号的日期对撞就能算出偏移。
  算出来的落点仍然记在本号的坐标下，``source_tmdb_id`` 只记这条对照是谁给的。
* **当已知兄弟名单**。``_title_matches`` 是子串匹配，「完美世界合集篇」今天会被
  吸到《完美世界》名下，把重剪版的集号记成正片的。有了名单就能默认不绑。

两条都是纯增量：唯一键没变，不需要 v63 那套建表-搬-换名。**不回填**——上线时
名单是空的，存量绑定一条都不会变，要等人在订阅详情页点一次探测才开始有内容。
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime


logger = logging.getLogger("db.migration.v66")
VERSION = "v66_tmdb_siblings"


def apply(conn: sqlite3.Connection) -> None:
    logger.info("Applying migration %s...", VERSION)
    now = datetime.now().isoformat()
    # Database.run_migrations owns the surrounding transaction.
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(season_alias)")}
    if "source_tmdb_id" not in columns:
        conn.execute("ALTER TABLE season_alias ADD COLUMN source_tmdb_id INTEGER")
    conn.execute(
        """CREATE TABLE IF NOT EXISTS tmdb_sibling (
               id TEXT PRIMARY KEY,
               tmdb_id INTEGER NOT NULL,
               media_kind TEXT NOT NULL DEFAULT 'tv',
               sibling_tmdb_id INTEGER NOT NULL,
               title TEXT NOT NULL,
               original_title TEXT,
               first_air_date TEXT,
               marker TEXT,
               state TEXT NOT NULL DEFAULT 'blocked',
               source TEXT NOT NULL DEFAULT 'tmdb_search',
               created_at TEXT NOT NULL,
               updated_at TEXT NOT NULL,
               UNIQUE(tmdb_id, media_kind, sibling_tmdb_id)
           )"""
    )
    conn.execute(
        """CREATE INDEX IF NOT EXISTS idx_tmdb_sibling_owner
               ON tmdb_sibling(tmdb_id, media_kind, state)"""
    )
    logger.info("%s：同族条目名单已就位，等探测作业填", VERSION)
    conn.execute(
        "INSERT INTO schema_migration(version, applied_at) VALUES(?, ?)",
        (VERSION, now),
    )
