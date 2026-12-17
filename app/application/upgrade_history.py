"""Local, read-only upgrade history; the stable page edge is a run, not a row number."""
from __future__ import annotations

import sqlite3
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel

from app.services.filesystem_catalog.query import CatalogQuery


class RunSummary(BaseModel):
    id: str
    ruleId: str | None
    createdAt: str
    kind: str | None
    tmdbId: int | None
    title: str | None
    season: int | None
    state: str
    items: int
    delivered: int
    skipped: int
    review: int
    uncertain: int


class RunPage(BaseModel):
    items: list[RunSummary]
    total: int
    newer: str | None
    older: str | None


class CheckReceipt(BaseModel):
    state: Literal["scheduled", "checked", "superseded"]
    runId: str | None
    executionRunId: str | None


def history(conn: sqlite3.Connection, root: str, rule_id: str | None, state: str | None,
            edge: str | None, newer: bool, limit: int) -> dict:
    if newer and not edge:
        raise HTTPException(400, "记录位置已失效，请返回首页")
    scope = "r.root_id=?"
    args = [root]
    if rule_id:
        scope += " AND r.rule_id=?"
        args.append(rule_id)
    if state:
        scope += " AND r.state=?"
        args.append(state)
    with CatalogQuery(conn).snapshot():
        total = conn.execute(f"SELECT COUNT(*) FROM upgrade_run r WHERE {scope}", args).fetchone()[0]
        bound = ""
        params: list = list(args)
        if edge:
            # The immutable anchor need not still have the selected state.
            row = conn.execute("SELECT created_at,id FROM upgrade_run WHERE id=? AND root_id=?",
                               (edge, root)).fetchone()
            if row is None:
                raise HTTPException(400, "记录位置已失效，请返回首页")
            bound = " AND (r.created_at,r.id)" + (">" if newer else "<") + "(?,?)"
            params.extend(row)
        order = "ASC" if newer else "DESC"
        data = conn.execute(f"""WITH page AS (
            SELECT r.id,r.root_id,r.rule_id,r.created_at,r.state,r.policy_json FROM upgrade_run r
            WHERE {scope}{bound} ORDER BY r.created_at {order},r.id {order} LIMIT ?
        ) SELECT p.id,p.rule_id AS ruleId,p.created_at AS createdAt,p.state,
            CASE WHEN json_valid(p.policy_json) THEN json_extract(p.policy_json,'$.tmdbId') END AS tmdbId,
            CASE WHEN json_valid(p.policy_json) THEN json_extract(p.policy_json,'$.kind') END AS kind,
            CASE WHEN json_valid(p.policy_json) THEN json_extract(p.policy_json,'$.season') END AS season,
            min(CASE WHEN json_valid(v.observation_json) THEN
                    CASE WHEN json_type(v.observation_json,'$.metadata.title')='text'
                    THEN nullif(json_extract(v.observation_json,'$.metadata.title'),'') END END) AS title,
            count(i.id) AS items,count(receipt.id) AS delivered,
            count(CASE WHEN i.state IN ('skipped','satisfied','cancelled') THEN 1 END) AS skipped,
            count(CASE WHEN p.state='preview' AND i.state='review' THEN 1 END) AS review,
            count(CASE WHEN i.state='uncertain' THEN 1 END) AS uncertain
            FROM page p LEFT JOIN upgrade_item i ON i.run_id=p.id
            LEFT JOIN media_asset asset ON asset.id=i.asset_id AND asset.root_id=p.root_id
            LEFT JOIN asset_version v ON v.id=i.version_id AND v.asset_id=asset.id
            LEFT JOIN upgrade_receipt receipt ON receipt.item_id=i.id
            GROUP BY p.id ORDER BY p.created_at {order},p.id {order}""", [*params, limit+1]).fetchall()
        more = len(data) > limit
        page = [dict(row) for row in data[:limit]]
        if newer:
            page.reverse()
        return dict(items=page, total=total,
                    newer=page[0]["id"] if page and (more if newer else bool(edge)) else None,
                    older=page[-1]["id"] if page and (bool(edge) if newer else more) else None)
