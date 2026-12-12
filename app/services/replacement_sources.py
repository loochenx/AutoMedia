"""Identify previously received sources for one episode's replacement tasks."""

import base64
import sqlite3

from app.domain import download_link_hash, is_115_share, resource_share_hash, safe_urlsplit, url_scheme


def download_source_key(url: str) -> str | None:
    """Match valid offline downloads across providers without changing transfer URLs."""
    if digest := download_link_hash(url):
        scheme = url_scheme(url)
        if scheme == "magnet" and len(digest) == 32:
            digest = base64.b32decode(digest.upper()).hex()
        return f"{scheme}:{digest}"
    return None


def replacement_source_key(url: str) -> str:
    scheme = url_scheme(url)
    if is_115_share(url, allow_code115=True):
        parts = safe_urlsplit(url)
        code = (parts.netloc or parts.path).strip("/") if scheme == "code115" else parts.path.split("/s/")[-1].split("/")[0]
        return f"115:{code}"
    return download_source_key(url) or resource_share_hash(url)


def replaced_source_keys(conn: sqlite3.Connection, predecessor_id: str | None) -> set[str]:
    if predecessor_id is None:
        return set()
    # The submission guard also rejects whole-source requests inherited on
    # the same drive. Do not rank one ahead of a usable replacement.
    rows = conn.execute(
        """WITH RECURSIVE previous(id, replaces_task_id, transfer_job_id) AS (
               SELECT id, replaces_task_id, transfer_job_id FROM pipeline_task WHERE id=?
               UNION
               SELECT t.id, t.replaces_task_id, t.transfer_job_id FROM pipeline_task t
               JOIN previous p ON p.replaces_task_id=t.id
           ) SELECT j.url FROM previous p JOIN transfer_job j ON j.id=p.transfer_job_id
           UNION SELECT j.url FROM previous p JOIN episode_cutover_owner o ON o.task_id=p.id
           JOIN episode_cutover_request own ON own.transfer_id=o.transfer_id
           JOIN episode_cutover_request prior ON prior.drive_id=own.drive_id AND prior.files_json='[]'
           JOIN transfer_job j ON j.id=prior.transfer_id""",
        (predecessor_id,),
    )
    return {replacement_source_key(row["url"]) for row in rows}
