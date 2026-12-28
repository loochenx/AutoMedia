"""Local, snapshot-based projection of source-choice blockers (never contacts the provider)."""
from contextlib import contextmanager
import json
import sqlite3
from dataclasses import dataclass
from typing import Literal

from app.domain import resource_access_code, resource_share_hash, resource_url_hash, resource_url_with_access, transfer_type_for_url
from app.pipeline_store.common import iso


@contextmanager
def selection_snapshot(conn: sqlite3.Connection):
    own = not conn.in_transaction
    if own:
        conn.execute("BEGIN")
    try:
        yield
    finally:
        if own:
            conn.rollback()


def _prior_warnings(conn: sqlite3.Connection, task_id: str, urls) -> dict[str, str]:
    """Batch indexed lookups of the original *whole source* on this task's drive.

    A released/no-effect reservation or a different source must stay selectable.
    No name matching, current account or provider reads.
    """
    hashes = {resource_share_hash(url) for url in urls}
    if not hashes:
        return {}
    results: dict[str, str] = {}
    rows = conn.execute("""
        SELECT s.source_sha256, old.season, old.episode, j.id, j.updated_at, task.replaces_task_id,
               CASE WHEN json_valid(j.submit_result_json)
                    THEN json_type(j.submit_result_json,'$.snapshotTruncated') END IS NOT 'false'
        FROM pipeline_task task
        JOIN episode_transfer_submission s ON s.drive_id=CASE WHEN json_valid(task.delivery_context_json) THEN json_extract(task.delivery_context_json,'$.drive_id') END
        JOIN pipeline_task old ON old.id=s.task_id AND old.tmdb_id=task.tmdb_id AND old.media_kind=task.media_kind
        JOIN transfer_job j ON j.id=s.transfer_job_id
        WHERE task.id=? AND task.media_kind='tv' AND json_valid(task.delivery_context_json)
          AND s.source_sha256 IN (SELECT value FROM json_each(?)) AND s.no_effect_at IS NULL AND s.whole_pack=1
          AND j.state='completed' AND old.id<>task.id
        ORDER BY j.updated_at DESC, j.id
    """, (task_id, json.dumps(sorted(hashes))))
    # A deliberate alternate-pack replacement is a different operation. Its
    # persisted pin fixes the exact source, completed transfer and version;
    # candidate_proof checks the episode and resource, and the transfer stage
    # rechecks the entire manifest before it may reuse, without resubmitting.
    pin: dict | None = None
    for key, season, episode, transfer_id, version, predecessor, truncated in rows:
        if predecessor:
            from app.services.episode_identity.confirmed_pack import pinned_pack
            if pin is None:
                pin = pinned_pack(conn, {"id": task_id, "replaces_task_id": predecessor}) or {}
            if pin.get("share") == key and pin.get("reuse") == {"id": transfer_id, "version": version}:
                continue
        label = "历史清单不完整" if truncated else "历史文件暂不能按文件核验"
        old_label = f"已用于 S{season:02d}E{episode:02d}" if isinstance(season,int) and isinstance(episode,int) else "已有下载记录"
        results.setdefault(key, f"同一资源{old_label}，{label}。未重新下载。")
    return results


def prior_download_warning(conn: sqlite3.Connection, task_id: str, url: str) -> str | None:
    return _prior_warnings(conn, task_id, [url]).get(resource_share_hash(url))


_LIVE_BAD_SQL = "state='bad' AND (expires_at IS NULL OR expires_at>?)"


def _share_health_key(candidate) -> str | None:
    if (candidate["transfer_type"] or transfer_type_for_url(candidate["url"])) != "share":
        return None
    # Candidate.url_hash may be an old link-check snapshot or use a different code.
    access_code = (
        (candidate["_access_code"] if "_access_code" in candidate.keys() else None)
        or resource_access_code(candidate["url"])
    )
    return resource_url_hash(resource_url_with_access(candidate["url"], access_code))


def bad_share(conn, candidate):
    key = _share_health_key(candidate)
    return key is not None and conn.execute(
        f"SELECT 1 FROM resource_link_health WHERE url_hash=? AND {_LIVE_BAD_SQL}", (key, iso())
    ).fetchone() is not None


@dataclass(frozen=True)
class SourceChoice:
    reviewed: bool | None
    block: Literal["invalid_context", "numbering", "confirmation", "prior_download", "bad_link"] | None = None
    reason: str | None = None


def manual_gate(conn, task, candidate, confirm_reviewed_numbering: bool, *,
                prior: dict[str, str] | None = None) -> SourceChoice:
    """The same factual guards are evaluated again inside the selection write transaction."""
    reviewed = False
    if task['media_kind'] == 'tv':
        from app.services.episode_identity.candidates import candidate_proof
        from app.contracts.episode_identity import EpisodeIdentityError
        from app.application.pipeline_delivery_context import DeliveryContextError
        from app.services.episode_identity.numbering_review import PREFIX
        try:
            proof = candidate_proof(
                conn, task, dict(candidate), confirming_reviewed_numbering=confirm_reviewed_numbering,
            )
            reviewed = (proof.claim.variant_id or '').startswith(PREFIX)
        except (EpisodeIdentityError, DeliveryContextError) as exc:
            if str(exc) == "identity_candidate_context_invalid":
                return SourceChoice(None, "invalid_context", "任务记录不完整，无法刷新本地来源")
            if str(exc) == "reviewed_numbering_transfer_requires_explicit_source":
                return SourceChoice(True, "confirmation", "来源编号已确认，请单独确认提交 115 转存")
            return SourceChoice(None, "numbering", "资源编号尚未对应当前剧集，请先核对该来源编号")
        except (json.JSONDecodeError, KeyError, TypeError):
            # A malformed historical envelope must not disable the whole queue;
            # it is not authority to submit either.
            return SourceChoice(None, "numbering", "来源记录不完整，无法确认本集")
        if reviewed and not confirm_reviewed_numbering:
            return SourceChoice(True, "confirmation", "来源编号已确认，请单独确认提交 115 转存")
        # This exactly matches an already-consumed full source, not an
        # alternative selected resource. An explicit confirmation does not
        # create a safe single-file reader or a new submission permit.
        warning = (prior_download_warning(conn, task['id'], candidate["url"]) if prior is None
                   else prior.get(resource_share_hash(candidate["url"])))
        if warning:
            return SourceChoice(reviewed, "prior_download", warning)
    if bad_share(conn, candidate):
        return SourceChoice(reviewed, "bad_link", "已确认失效的分享链接不能转存")
    return SourceChoice(reviewed)


def _all_blocked(conn, task, rows) -> bool:
    # This is only a boolean projection. Live negative verdicts alone suffice to
    # prove a source is not selectable. Details and submit retain the full gate's
    # original reason precedence. Chunk reads and stop on the first valid source.
    found = False
    while batch := rows.fetchmany(64):
        found = True
        keys = [_share_health_key(row) for row in batch]
        unique = list({key for key in keys if key is not None})
        bad = {r[0] for r in conn.execute(
            f"SELECT url_hash FROM resource_link_health WHERE url_hash IN "
            f"(SELECT value FROM json_each(?)) AND {_LIVE_BAD_SQL}", (json.dumps(unique), iso())
        )} if unique else set()
        priors = _prior_warnings(conn, task["id"], (r["url"] for r in batch)) if task["media_kind"] == "tv" else {}
        if any(key not in bad and resource_share_hash(row["url"]) not in priors
               and manual_gate(conn, task, row, True, prior=priors).block is None
               for key, row in zip(keys, batch, strict=True)):
            return False
    return found


def blocked_source_ids(conn, ids=None):
    """Classify before count/page/next. Empty and independent review states retain existing semantics."""
    from app.services.episode_eligibility import ACTIVE_SUBSCRIPTION_SQL

    with selection_snapshot(conn):
        scope = " AND id IN (SELECT value FROM json_each(?))" if ids is not None else ""
        tasks = conn.execute(f"""SELECT * FROM pipeline_task WHERE state='awaiting_selection'
             AND delivery_hold_reason IS NULL AND episode_hold_reason IS NULL
             AND substr(COALESCE(completion_policy,''),1,7)<>'legacy_'
             AND (subscription_id IS NULL OR {ACTIVE_SUBSCRIPTION_SQL})""" + scope,
             (json.dumps(ids),) if ids is not None else ())
        blocked = []
        for task_row in tasks:
            task = dict(task_row)
            candidates = conn.execute("""SELECT c.*,o.access_code AS _access_code FROM resource_candidate c
                LEFT JOIN resource_origin o ON o.id=c.origin_id WHERE c.task_id=?""", (task["id"],))
            if _all_blocked(conn, task, candidates):
                blocked.append(task["id"])
        return json.dumps(blocked)
