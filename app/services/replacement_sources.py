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


def rank_replacement_claims(conn: sqlite3.Connection, episode_id: str, ranked: list[dict]) -> None:
    """Keep cumulative shares available behind sources that name the target."""
    from app.services.resource_parsing import progress_only_episode

    updates = {
        item["origin_id"]: number
        for item in ranked
        if item.get("transfer_type") == "share" and item.get("origin_id")
        and (number := progress_only_episode(item["title"])) is not None
    }
    if not updates:
        return
    # Compare the source's own numbering, never the output season/episode.
    marks = ",".join("?" for _ in updates)
    claims: dict[str, set[int]] = {}
    for row in conn.execute(
        f"""SELECT s.origin_id, t.claim_episode FROM episode_statement_target t
            JOIN episode_source_statement s ON s.id=t.statement_id
            JOIN episode_source_statement_head h ON h.statement_id=s.id AND h.active=1
            WHERE t.episode_id=? AND s.origin_id IN ({marks})""",
        (episode_id, *updates),
    ):
        claims.setdefault(row["origin_id"], set()).add(row["claim_episode"])
    for item in ranked:
        origin = item.get("origin_id")
        if origin is not None and origin in updates and claims.get(origin) and updates[origin] not in claims[origin]:
            item["high_confidence"] = False
            item["match_reasons"].append("仅根据更新进度推算包含本集")
    ranked.sort(key=lambda item: not item["high_confidence"])


def single_share_match(conn: sqlite3.Connection, task: dict, candidate: dict, listing: dict) -> str | None:
    """Only the unique root file can authorize a progress-only replacement."""
    from app.services.episode_identity.candidates import candidate_proof
    from app.services.episode_identity.files import resolve_original_files
    from app.services.episode_identity.manual_sources import capture_share_files
    from app.services.filesystem_catalog.query import CatalogQuery

    files = listing.get("files")
    if (listing.get("truncated") or not isinstance(files, list) or len(files) != 1
            or not isinstance(files[0], dict) or files[0].get("parents") != []):
        return None
    try:
        with CatalogQuery(conn).snapshot():
            proof = candidate_proof(conn, task, candidate)
            match, = resolve_original_files(conn, proof.claim, capture_share_files(files))
            if match.state == "resolved" and match.episode_ids == proof.targets:
                return match.file.file_id
    except ValueError:
        return None
    return None
