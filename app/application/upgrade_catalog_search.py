"""Work-scoped read-only discovery for explicitly enabled wash rules."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
import os
import re

from app.application.upgrades import Policy
from app.job_center.store import JobStore
from app.repositories import write_transaction
from app.resource_catalog import ResourceCatalog


FETCH_PREFIX = "upgrade_rule:"


def enabled(config):
    return (
        os.getenv("AUTOMEDIA_ENABLE_AUTO_UPGRADE_SEARCH") == "1"
        and os.getenv("AUTOMEDIA_PAUSE_UPGRADES") != "1"
        and getattr(config, "resourcePrewarmScope", "disabled") != "disabled"
        and bool(getattr(config, "pansouAPIAddress", None))
    )


def scope(conn, config, root, run):
    if not enabled(config):
        raise ValueError("自动资源检索已暂停")
    row = conn.execute(
        """SELECT u.id,u.version,u.policy_json,r.policy_json AS frozen
           FROM upgrade_run r JOIN upgrade_rule u ON u.id=r.rule_id AND u.version=r.rule_version
           JOIN asset_root b ON b.id=r.root_id
           WHERE r.id=? AND r.root_id=? AND r.state='preview'
           AND u.root_id=r.root_id AND u.enabled=1 AND u.deleted_at IS NULL AND b.health='healthy'
           AND EXISTS (SELECT 1 FROM upgrade_item i JOIN media_asset a ON a.id=i.asset_id
             JOIN cloud_file_reference ref ON ref.owner=i.version_id AND ref.kind='asset' AND ref.active=1
             JOIN cloud_file f ON f.id=ref.file_id AND f.ownership='system'
             WHERE i.run_id=r.id AND i.state='search' AND a.current_version_id=i.version_id AND a.state='present'
             AND NOT EXISTS(SELECT 1 FROM upgrade_acquisition q
               WHERE q.item_id=i.id AND q.state IN ('authorized','observe_only','candidate')))""",
        (run,root),
    ).fetchone()
    if not row:
        raise ValueError("自动资源规则或媒体库已变化")
    policy = Policy.model_validate_json(row["policy_json"])
    if (
        not (policy.autoAcquire or policy.autoReplace)
        or policy.preferredSource not in {None,"pansou"}
        or policy != Policy.model_validate_json(row["frozen"])
    ):
        raise ValueError("规则未允许 PanSou 自动检索")
    title = conn.execute(
        "SELECT title FROM catalog_media WHERE tmdb_id=? AND media_kind=?", (policy.tmdbId,policy.kind),
    ).fetchone()
    name = title[0].strip() if title and isinstance(title[0],str) else ""
    if not name or len(name)>120 or re.search(r"[/\\@\x00-\x1f]|https?:",name,re.IGNORECASE):
        raise ValueError("没有可用于检索的目录作品名")
    return dict(root=root,run=run,rule=row["id"],version=row["version"],title=name,
                work=f"{policy.kind}:{policy.tmdbId}",kind=policy.kind)


def enqueue(conn, config, root, now):
    if not root or not enabled(config):
        return False
    with write_transaction(conn):
        jobs = JobStore(conn)
        if conn.execute(
            """SELECT 1 FROM job_run WHERE kind='upgrade_catalog_search'
               AND (created_at>? OR state IN ('queued','running','waiting_retry')) LIMIT 1""",
            ((now-timedelta(minutes=30)).isoformat(),),
        ).fetchone():
            return False
        for row in conn.execute(
            """SELECT id FROM upgrade_run r WHERE root_id=? AND state='preview'
               AND rule_id IS NOT NULL AND EXISTS(SELECT 1 FROM upgrade_item i
                 WHERE i.run_id=r.id AND i.state='search') ORDER BY created_at,id LIMIT 16""",(root,),
        ):
            try:
                proof = scope(conn,config,root,row["id"])
            except ValueError:
                continue
            prior = jobs.recent_for_target("upgrade_catalog_search",proof["work"],limit=1)
            if prior and prior[0]["created_at"]>(now-timedelta(hours=6)).isoformat():
                continue
            jobs.enqueue(module="resources",kind="upgrade_catalog_search",title="按作品检索洗版候选",
                         source="scheduled",target_type="upgrade_work",target_id=proof["work"],
                         mode="catalog_only",priority=82,metadata={"upgradeSearch":proof},
                         progress_total=1,progress_unit="查询",commit=False)
            return True
    return False


def require_job_scope(conn,config,job):
    frozen = json.loads(job["metadata_json"] or "{}").get("upgradeSearch")
    if not frozen or scope(conn,config,frozen["root"],frozen["run"]) != frozen:
        raise ValueError("自动资源检索范围已变化")
    return frozen


def authorize_fetch(conn,config,fetch):
    reason = fetch.get("reason") or ""
    if not reason.startswith(FETCH_PREFIX):
        return
    job = JobStore(conn).get(reason.removeprefix(FETCH_PREFIX))
    frozen = require_job_scope(conn,config,job)
    if (
        job["kind"] != "upgrade_catalog_search" or job["state"] != "running"
        or fetch["query_text"] != frozen["title"] or fetch["media_kind"] != frozen["kind"]
        or fetch["provider"] != "pansou" or fetch["season"] != 0
    ):
        raise ValueError("自动资源检索授权已变化")


async def execute(conn,config,job,checkpoint,process_fetch):
    checkpoint()
    proof = require_job_scope(conn,config,job)
    result = ResourceCatalog(conn).schedule_fetch(
        "pansou",proof["title"],proof["kind"],0,priority=85,reason=FETCH_PREFIX+job["id"],
    )
    child = result.get("jobId")
    if child:
        for _ in range(24):
            checkpoint()
            require_job_scope(conn,config,job)
            row = conn.execute("SELECT state,error_code FROM resource_fetch_job WHERE id=?",(child,)).fetchone()
            if not row:
                raise ValueError("资源查询记录已变化")
            if row["state"] == "completed":
                if row["error_code"]:
                    raise ValueError("资源查询未完成，保留现有版本")
                break
            await process_fetch()
            await asyncio.sleep(0.2)
        else:
            raise ValueError("资源查询尚未完成，保留现有版本")
    with write_transaction(conn):
        checkpoint()
        require_job_scope(conn,config,job)
        completion = ResourceCatalog(conn).query("pansou",proof["title"],proof["kind"],0)
        if completion and completion["state"] == "success":
            conn.execute(
                """UPDATE job_run SET metadata_json=json_set(metadata_json,'$.catalogResult',json(?))
                   WHERE id=? AND kind='upgrade_catalog_search'""",
                (json.dumps(dict(query=completion["id"], completed=completion["completed_at"])),job["id"]),
            )
        conn.execute("UPDATE upgrade_rule SET next_at=MIN(next_at,?) WHERE id=? AND version=?",
                     (datetime.now(timezone.utc).isoformat(),proof["rule"],proof["version"]))


def review(conn,root,run):
    """Redacted links for fresh unbound results, never an acquisition approval."""
    from app.security import redact_sensitive

    row = conn.execute(
        """SELECT r.rule_id,r.rule_version,r.policy_json,u.version AS live_version
           FROM upgrade_run r JOIN upgrade_rule u ON u.id=r.rule_id AND u.root_id=r.root_id
           WHERE r.id=? AND r.root_id=? AND u.deleted_at IS NULL""",(run,root),
    ).fetchone()
    if not row or row["rule_version"] != row["live_version"]:
        return None
    policy = Policy.model_validate_json(row["policy_json"])
    previous = conn.execute(
        """SELECT json_extract(j.metadata_json,'$.catalogResult.query') AS query,
                  json_extract(j.metadata_json,'$.catalogResult.completed') AS completed
           FROM job_run j WHERE j.kind='upgrade_catalog_search' AND j.target_id=?
           AND json_extract(j.metadata_json,'$.upgradeSearch.rule')=?
           AND json_extract(j.metadata_json,'$.upgradeSearch.version')=?
           AND json_extract(j.metadata_json,'$.upgradeSearch.root')=?
           AND json_type(j.metadata_json,'$.catalogResult')='object'
           ORDER BY j.created_at DESC LIMIT 1""",(f"{policy.kind}:{policy.tmdbId}",
            row["rule_id"],row["rule_version"],root),
    ).fetchone()
    if not previous:
        return None
    evidence = conn.execute(
        """SELECT id,result_count,completed_at FROM resource_query
           WHERE id=? AND completed_at=? AND state='success' AND expires_at>?""",
        (previous["query"],previous["completed"],datetime.now(timezone.utc).isoformat()),
    ).fetchone()
    if not evidence:
        return None
    matches = conn.execute(
        """SELECT i.id,i.title,MIN(x.rank) AS result_rank FROM resource_query_result x
           JOIN resource_item i ON i.id=x.resource_id JOIN resource_origin o ON o.id=x.origin_id AND o.enabled=1
           WHERE x.query_id=? AND i.permanent_state IS NULL AND NOT EXISTS(
             SELECT 1 FROM resource_media_binding b JOIN catalog_media m ON m.id=b.media_id
             WHERE b.resource_id=i.id AND m.tmdb_id=? AND m.media_kind=? AND b.match_state='confirmed'
           ) GROUP BY i.id ORDER BY result_rank,i.id LIMIT 8""",
        (evidence["id"],policy.tmdbId,policy.kind),
    ).fetchall()
    return dict(completedAt=evidence["completed_at"],total=evidence["result_count"],
                needsReview=[dict(id=item["id"],title=redact_sensitive(item["title"] or "")) for item in matches])
