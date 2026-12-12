"""Read-only gap diagnostics. Never submit a transfer or persist a candidate choice."""
from __future__ import annotations

import json
import sqlite3
from typing import TYPE_CHECKING

from app.pipeline_store import iso
from app.services.episode_identity.projection import project_targets
from app.services.filesystem_catalog.query import CatalogQuery
from app.services.replacement_sources import replacement_source_key

if TYPE_CHECKING:
    from app.services.pipeline import PipelineEngine
    from app.services.pipeline_search import SearchStage


def alternate_numbers(conn: sqlite3.Connection, task: dict) -> list[str]:
    """Search hints only. The V2 resolver still has to prove each source."""
    with CatalogQuery(conn).snapshot():
        binding = conn.execute("SELECT * FROM episode_task_binding WHERE task_id=?", (task["id"],)).fetchone()
        if not binding or not binding["output_season"]:
            return []
        identity = binding["episode_id"]
        target = project_targets(conn, {identity})[identity]
        out = target.output
        if not out or (out.tmdbId, out.season, out.episode) != (
            binding["output_tmdb_id"], binding["output_season"], binding["output_episode"],
        ):
            return []
        labels = []
        seasonal = target.seasonal[0] if len(target.seasonal) == 1 else None
        if len(target.continuous) == 1:
            number = target.continuous[0]
            if number.season == 1 and (out.season != 1 or number.episode != out.episode
                                       or (seasonal and seasonal.season > 1)):
                labels.append(f"总第{number.episode}集")
        if seasonal and seasonal.season > 0 and (seasonal.season, seasonal.episode) != (out.season, out.episode):
            labels.append(f"S{seasonal.season:02d}E{seasonal.episode:02d}")
        if out.season > 1:
            labels.append(f"S{out.season:02d}E{out.episode:02d}")
        return labels


def recommendations(search: SearchStage, task: dict, subscription: dict) -> list[dict]:
    # A prospective replacement has the original as its predecessor. This also
    # excludes earlier attempts in the chain, including alternate BTIH encodings.
    ranked, _ = search.eligible_candidates({**task, "replaces_task_id": task["id"]}, subscription)
    seen = set()
    results = []
    for candidate in ranked:
        if candidate["auto_excluded"] or not candidate["high_confidence"]:
            continue
        key = replacement_source_key(candidate["url"])
        if key in seen:
            continue
        seen.add(key)
        results.append({"source": candidate["sources"][0]["provider"], "kind": candidate["transfer_type"],
                        "resolution": candidate.get("resolution") or None})
        if len(results) == 3:
            break
    return results


def review_gap(engine: PipelineEngine, task: dict, subscription: dict, item: dict) -> None:
    review = engine.transfer_recovery.review(task["id"])
    if review.can_replace_source:
        item["reason"] = "原转存清单确认缺少本集，换源需确认"
        try:
            item["alternatives"] = recommendations(engine.search, engine.store.get_task(task["id"]), subscription)
        except (KeyError, ValueError):
            item["reason"] = "原转存清单确认缺少本集，替代来源待核对"
    elif review.status == "ready":
        item["reason"] = "原转存已匹配本集，可在任务中确认恢复"
    elif review.status == "adopt_existing":
        item["reason"] = "库存已有对应文件，请在任务中核验收编"
    elif review.reason_code == "manifest_truncated":
        item["reason"] = "原转存清单不完整，待核对原下载"
    elif review.status == "choose_file":
        item["reason"] = "原转存文件未能唯一匹配，暂不能换源"


def source_outcomes(conn: sqlite3.Connection, task_ids: list[str]) -> list[dict]:
    """Current indexed coverage and historical receipt attribution are independent."""
    return [dict(row) for row in conn.execute("""
        WITH facts(origin_id,episode_id,delivered) AS (
            SELECT h.origin_id,b.episode_id,0 FROM json_each(?) ids
            JOIN episode_task_binding b ON b.task_id=ids.value
            JOIN episode_statement_target t ON t.episode_id=b.episode_id
            JOIN episode_source_statement_head h ON h.statement_id=t.statement_id AND h.active=1
            JOIN resource_origin o ON o.id=h.origin_id AND o.enabled=1
            JOIN resource_item i ON i.id=o.resource_id AND i.permanent_state IS NULL
            WHERE (o.stale_at IS NULL OR o.stale_at>?) AND o.provider!='manual_identity'
            UNION ALL
            SELECT c.origin_id,b.episode_id,1 FROM asset_delivery_receipt a
            JOIN pipeline_task p ON p.id=a.task_id AND p.delivery_receipt_id=a.id
            JOIN episode_task_binding b ON b.task_id=p.id
            JOIN resource_candidate c ON c.id=p.selected_candidate_id AND c.task_id=p.id
            LEFT JOIN episode_gap_plan g ON g.task_id=p.id
            WHERE p.media_kind='tv' AND p.state='completed'
              AND (g.last_search_at IS NOT NULL OR p.replaces_task_id IS NOT NULL)
        ), totals AS (
        SELECT o.provider AS source,s.id AS source_id,s.name AS name,
               count(DISTINCT CASE WHEN delivered=0 THEN episode_id END) AS indexed,
               count(DISTINCT CASE WHEN delivered=1 THEN episode_id END) AS delivered
          FROM facts f JOIN resource_origin o ON o.id=f.origin_id
          LEFT JOIN external_source_item i ON i.origin_id=o.id
          LEFT JOIN external_source s ON s.id=i.source_id
         GROUP BY o.provider,s.id
        )
        SELECT source,name,indexed,delivered FROM totals
        UNION ALL
        SELECT kind,name,0,0 FROM external_source s WHERE s.enabled=1
          AND NOT EXISTS (SELECT 1 FROM totals t WHERE t.source_id=s.id)
        ORDER BY delivered DESC,indexed DESC,source,name
    """, (json.dumps(task_ids), iso()))]
