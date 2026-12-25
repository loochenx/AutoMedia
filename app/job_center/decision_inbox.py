"""One local, read-only decision per queue row. Notifications are never decisions."""
from __future__ import annotations

from datetime import datetime, timezone
import sqlite3
from typing import Any, Literal

from pydantic import BaseModel

from app.application.held_transfer import held_file_review
from app.application.recycle_review import CAN_KEEP_SQL
from app.application.wash_reservations import reservation_predicate
from app.pipeline_store.selection_capability import blocked_source_ids, selection_snapshot
from app.pipeline_store.resource_waits import actionable_numbering_task_ids

from .constants import JOB_HISTORY_VISIBLE_SQL, PIPELINE_VISIBLE_SQL
from .read_model import _ATTENTION_SQL, _HUMAN_JOB_SQL, _HUMAN_MEDIA_SQL, _MEDIA_EVENT_FIELDS_SQL, _MEDIA_JOB_STATE_SQL


class DecisionItem(BaseModel):
    id: str
    kind: Literal["job", "media", "upgrade", "import", "recycle", "wash"]
    title: str
    reason: str | None
    ownerId: str
    itemId: str | None
    updatedAt: str
    cursor: str
    subscriptionId: str | None = None
    season: int | None = None
    episode: int | None = None
    # Presentation hint only. The detail and command endpoints recheck the live task.
    transferReview: Literal["prior_download", "timeout", "record", "files"] | None = None
    fileEvidence: Literal["incomplete_manifest", "excludes_episode"] | None = None
    numberingEpisodeId: str | None = None
    numberingTmdbId: int | None = None


class DecisionPage(BaseModel):
    items: list[DecisionItem]
    total: int
    nextCursor: str | None
    asOf: str


UPGRADE_REVIEWS = f"""SELECT COALESCE(alert.id,i.id) AS id,r.id AS run_id,a.path, i.id AS item_id,
       COALESCE(alert.updated_at,r.created_at) AS sort_at,
       CASE WHEN alert.id IS NOT NULL THEN 'provider_unconfirmed' ELSE i.reason END AS reason,
       CASE WHEN alert.id IS NOT NULL THEN 'original_request'
            WHEN i.reason='ownership' THEN 'ownership'
            WHEN i.reason='probe_required' THEN 'media_spec'
            ELSE 'version_choice' END AS category
FROM upgrade_item i JOIN upgrade_run r ON r.id=i.run_id
JOIN media_asset a ON a.id=i.asset_id AND a.root_id=r.root_id
LEFT JOIN upgrade_acquisition alert ON alert.id=(
  SELECT open.id FROM upgrade_acquisition open WHERE open.item_id=i.id AND open.state='observe_only'
    AND julianday(open.updated_at) <= julianday('now','-1 day')
  ORDER BY open.updated_at DESC,open.id DESC LIMIT 1
)
WHERE r.root_id=?
AND NOT EXISTS(SELECT 1 FROM wash_member w WHERE w.asset_id=i.asset_id AND {reservation_predicate("w")})
AND NOT EXISTS(SELECT 1 FROM wash_group g WHERE alert.id IS NOT NULL AND g.transfer_id=alert.transfer_id)
AND (alert.id IS NOT NULL OR (
    r.state='preview' AND i.state='review' AND a.state='present' AND a.current_version_id=i.version_id
    AND NOT EXISTS(SELECT 1 FROM upgrade_acquisition held
      WHERE held.state IN ('authorized','observe_only') AND (
        held.item_id=i.id OR EXISTS(SELECT 1 FROM upgrade_acquisition_member member
                                    WHERE member.acquisition_id=held.id AND member.item_id=i.id)
      ))
))"""


def decision_page(conn: sqlite3.Connection, root_id: str, scope: str, limit: int,
                  anchor: tuple[str, str] | None, *, decision_id: str | None = None, wash_ids: list[str] | None=None) -> dict[str, Any]:
    with selection_snapshot(conn):
        return _decision_page_snapshot(conn, root_id, scope, limit, anchor, decision_id=decision_id,wash_ids=wash_ids)


def _decision_page_snapshot(conn: sqlite3.Connection, root_id: str, scope: str, limit: int,
                            anchor: tuple[str, str] | None, *, decision_id: str | None, wash_ids: list[str] | None=None) -> dict[str, Any]:
    # Reuse job-center visibility and disposition predicates, not failure totals.
    # The latest completed manual scan owns import decisions. Never turn every
    # historical file, unrequested ownership check or automatically recovering job into a todo.
    import json
    actionable_numbering = json.dumps(sorted(actionable_numbering_task_ids(conn)))
    query = f"""
        WITH media_base AS (
          SELECT task.*, {_MEDIA_EVENT_FIELDS_SQL} FROM pipeline_task task WHERE {PIPELINE_VISIBLE_SQL}
        ), mapped_task AS (SELECT *, {_MEDIA_JOB_STATE_SQL} AS state_group FROM media_base),
        upgrades AS ({UPGRADE_REVIEWS}),
        decisions(id,kind,title,reason,ownerId,itemId,updatedAt) AS (
          SELECT 'media:'||id,'media',title || CASE WHEN episode>0 THEN printf(' · S%02dE%02d',season,episode) ELSE '' END,
                 COALESCE(({_ATTENTION_SQL}), CASE WHEN state='awaiting_selection' THEN 'source_choice' END, failure_code,delivery_hold_reason),
                 id,NULL,updated_at FROM mapped_task WHERE {_HUMAN_MEDIA_SQL}
                 AND (?='all' OR ({_ATTENTION_SQL}) IS NOT NULL OR state='awaiting_selection' OR failure_code='provider_unconfirmed')
          UNION ALL
          SELECT 'job:'||id,'job',title,failure_code,id,NULL,updated_at
            FROM job_run WHERE ?='all' AND {JOB_HISTORY_VISIBLE_SQL} AND {_HUMAN_JOB_SQL}
          UNION ALL
          SELECT 'upgrade:'||item_id,'upgrade',COALESCE(path,'待确认的版本'),category,run_id,item_id,sort_at FROM upgrades
          UNION ALL
          SELECT 'import:'||g.run_id||':'||g.group_id,'import',g.folder,g.status,g.run_id,g.group_id,j.updated_at
            FROM temp_import_group g JOIN job_run j ON j.id=g.run_id WHERE ?='all'
              AND g.status IN ('needs_identification','recycle') AND j.state='succeeded'
              AND j.retired_at IS NULL AND j.id=(SELECT id FROM job_run WHERE kind='temp_import_run'
                        ORDER BY created_at DESC,id DESC LIMIT 1)
          UNION ALL
          SELECT 'wash:'||m.id,'wash',COALESCE((SELECT title FROM catalog_media cm WHERE cm.tmdb_id=b.tmdb_id AND cm.media_kind=b.kind LIMIT 1),'洗版')||CASE WHEN b.kind='movie' THEN '' ELSE ' · '||m.episode_key END,'acquired_specs_mismatch',m.batch_id,m.id,m.updated_at
            FROM wash_member m JOIN wash_batch b ON b.id=m.batch_id WHERE b.root_id=? AND m.state='review' AND ?='all'
            AND m.id IN (SELECT value FROM json_each(?))
          UNION ALL
          SELECT 'recycle:'||e.id,'recycle',f.path,'recycle_review',e.id,NULL,receipt.committed_at
            FROM recycle_entry e JOIN cloud_file f ON f.id=e.file_id
            JOIN upgrade_receipt receipt ON receipt.id=e.receipt_id
            JOIN upgrade_item i ON i.id=receipt.item_id JOIN upgrade_run r ON r.id=i.run_id
            JOIN media_asset a ON a.id=i.asset_id AND a.root_id=r.root_id
            WHERE r.root_id=? AND e.state='review' AND {CAN_KEEP_SQL}
        ), selected AS (SELECT * FROM decisions {"WHERE id=?" if decision_id is not None else ""})
        SELECT counted.total,p.* FROM (SELECT COUNT(*) AS total FROM selected) counted LEFT JOIN (
            SELECT * FROM selected {"WHERE (updatedAt,id)<(?,?)" if anchor else ""}
            ORDER BY updatedAt DESC,id DESC LIMIT ?
        ) p ON 1=1 ORDER BY p.updatedAt DESC,p.id DESC
    """
    records = [dict(row) for row in conn.execute(query, (actionable_numbering, blocked_source_ids(conn), root_id, scope, scope, scope, root_id, scope, json.dumps(wash_ids or []), root_id, *((decision_id,) if decision_id is not None else ()), *(anchor or ()), limit+1))]
    items = [{k: v for k,v in row.items() if k!="total"} for row in records if row["id"] is not None]
    # Read the page's coordinates in one local query, never per row. The
    # destination is a read-only decision screen; the action endpoint still
    # revalidates the evidence and owner.
    page = items[:limit]
    media_ids = [row["ownerId"] for row in page if row["kind"] == "media"]
    if media_ids:
        marks = ",".join("?" for _ in media_ids)
        coordinates = {r["id"]: r for r in conn.execute(
            f"""SELECT t.id,t.subscription_id,t.season,t.episode,b.episode_id,b.output_tmdb_id,
                      t.failure_code,t.failure_stage,t.delivery_hold_reason,t.completion_policy,t.media_kind,
                      t.state,t.delivery_reservation_id,t.transfer_job_id
                FROM pipeline_task t LEFT JOIN episode_task_binding b ON b.task_id=t.id
                  AND b.output_season=t.season AND b.output_episode=t.episode
                WHERE t.id IN ({marks})""", media_ids,
        )}
        for row in page:
            if row["kind"] == "media" and row["ownerId"] in coordinates:
                ref = coordinates[row["ownerId"]]
                row.update(subscriptionId=ref["subscription_id"], season=ref["season"], episode=ref["episode"])
                if row["reason"] == "original_transfer":
                    mode = "record"
                    if held_file_review(dict(ref)):
                        mode = "files"
                    elif not ref["delivery_hold_reason"] and ref["subscription_id"]:
                        mode = {
                            "identity_prior_acquisition_requires_reconciliation": "prior_download",
                            "transfer_timeout": "timeout",
                        }.get(ref["failure_code"], "record")
                    row["transferReview"] = mode
                if row["reason"]=="episode_mapping" and ref["episode_id"]:
                    row.update(numberingEpisodeId=ref["episode_id"], numberingTmdbId=ref["output_tmdb_id"])
    file_reviews = [r for r in page if r["reason"] == "original_file" and r["kind"] == "media"]
    if file_reviews:
        from .file_review_evidence import annotate_file_reviews
        annotate_file_reviews(conn, file_reviews)
    return {"items": page, "total": records[0]["total"],
            "nextCursor": (items[limit-1]["updatedAt"],items[limit-1]["id"]) if len(items)>limit else None,
            "asOf": datetime.now(timezone.utc).isoformat()}
