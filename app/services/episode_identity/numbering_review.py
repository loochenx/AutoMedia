"""Review a finite source scheme without adding a TMDB alias or starting a transfer."""
from collections import defaultdict
from datetime import date, datetime, timedelta
import json
import re
import sqlite3
from typing import Any

from app.contracts.episode_identity import (
    EpisodeIdentityError, EpisodeMatch, NativeCoordinate, ResolutionStatus,
    SourceClaim, digest, episode_now, utc_stamp,
)
from app.contracts.episode_metadata import MAX_METADATA_AGE
from app.contracts.resources import download_link_filename, normalize_title
from .numbering_segments import NativeAnchor, ReleaseAnchor, suggest_segments
from .source_store import EpisodeSourceStore
from .store import EpisodeIdentityStore

PREFIX = "reviewed-release:"
MAX_ORIGINS = 500
_RELEASE = re.compile(r"^\[([\w][\w .-]{1,47})\](?=\s*\[)")
_NON_RELEASE = {"web", "webdl", "bluray", "donghua", "anime", "国漫", "国产", "动画", "合集", "4k"}


def release_label(value: str) -> str | None:
    match = _RELEASE.match(value.strip())
    if match and normalize_title(match[1]) not in _NON_RELEASE and not normalize_title(match[1]).isdecimal():
        return match[1]
    return None


def release_scope(conn: sqlite3.Connection, claim: SourceClaim) -> tuple[str, str, date] | None:
    if not claim.declaration_id or not claim.season or claim.excluded:
        return None
    row = conn.execute("""SELECT s.title claim_title,o.title,o.published_at,o.transfer_type,i.share_url
        FROM episode_source_statement s JOIN resource_origin o ON o.id=s.origin_id
        JOIN resource_item i ON i.id=o.resource_id WHERE s.id=?""", (claim.declaration_id,)).fetchone()
    if not row or not row["published_at"]:
        return None
    filename = download_link_filename(row["share_url"]) if row["transfer_type"] in ("magnet", "ed2k") else None
    label = release_label(filename or row["title"] or "")
    if label is None:
        return None
    publisher = normalize_title(label)
    if not publisher or publisher in _NON_RELEASE or publisher.isdecimal():
        return None
    try:
        stamp = datetime.fromisoformat(row["published_at"])
        day = stamp.date()
    except (ValueError, TypeError):
        return None
    return digest([publisher, normalize_title(row["claim_title"])]), label, day


def native_rows(conn, series_id, now):
    return conn.execute("""SELECT s.primary_tmdb_id,p.season,p.episode,p.air_date,a.episode_id,
                           h.snapshot_id,p.title,ps.fetched_at
        FROM episode_series s JOIN episode_provider_head h ON h.tmdb_id=s.primary_tmdb_id
        JOIN episode_provider_snapshot ps ON ps.id=h.snapshot_id AND ps.complete=1
        JOIN episode_provider_episode p ON p.snapshot_id=h.snapshot_id AND p.state='observed'
        JOIN episode_external_alias a ON a.tmdb_id=s.primary_tmdb_id
          AND a.season=p.season AND a.episode=p.episode AND a.state='active'
        JOIN episode_identity e ON e.id=a.episode_id AND e.series_id=s.id
        WHERE s.id=? AND p.season>0 AND p.air_date IS NOT NULL AND p.air_date<=?
          AND NOT EXISTS(SELECT 1 FROM episode_mapping_issue issue
              WHERE issue.tmdb_id=s.primary_tmdb_id AND issue.season=p.season
                AND issue.episode=p.episode AND issue.state='open')
        ORDER BY p.season,p.episode""", (series_id,now.date().isoformat())).fetchall()


def fresh(rows, now):
    if not rows:
        return False
    try:
        fetched = datetime.fromisoformat(rows[0]["fetched_at"])
        return fetched.tzinfo is not None and timedelta(0) <= now-fetched <= MAX_METADATA_AGE
    except (ValueError, TypeError):
        return False


def preview(conn: sqlite3.Connection, resource_id: str, statement_id: str) -> dict:
    if not conn.execute("""SELECT 1 FROM episode_source_statement s JOIN resource_origin o ON o.id=s.origin_id
            WHERE s.id=? AND o.resource_id=?""", (statement_id,resource_id)).fetchone():
        raise KeyError(statement_id)
    sources = EpisodeSourceStore(conn)
    trigger = sources._base_claim(statement_id)
    scope = release_scope(conn, trigger)
    empty: dict[str, Any] = {"releaseLabel": None, "proposals": []}
    if not scope:
        return empty
    key,label,_ = scope
    now = episode_now()
    native = native_rows(conn,trigger.series_id,now)
    if not fresh(native,now):
        return {"releaseLabel": label, "proposals": []}
    rows = conn.execute("""SELECT s.*,h.revision,o.resource_id FROM episode_source_statement s
      JOIN episode_source_statement_head h ON h.statement_id=s.id AND h.active=1
      JOIN resource_origin o ON o.id=s.origin_id
      WHERE s.series_id=? AND s.claim_season=? AND s.excluded=0 AND json_array_length(s.episodes_json)=1
        AND o.enabled=1 AND o.published_at IS NOT NULL
      ORDER BY o.published_at DESC,s.id LIMIT ?""",
      (trigger.series_id,trigger.season,MAX_ORIGINS+1)).fetchall()
    if len(rows)>MAX_ORIGINS:
        return {"releaseLabel": label, "proposals": []}
    claims = [SourceClaim(r["series_id"],r["origin_id"],r["source_sha256"],
        tuple(json.loads(r["episodes_json"])),r["claim_season"],declaration_id=r["id"]) for r in rows]
    same_release = []
    for claim in claims:
        actual = release_scope(conn,claim)
        if actual and actual[0] == key:
            same_release.append((claim,actual[2]))
    valid = sources.validate_many([claim for claim,_ in same_release])
    by_anchor = defaultdict(list)
    evidence = {r["id"]:[r["revision"],r["source_sha256"]] for r in rows}
    for claim,day in same_release:
        if valid[claim]:
            assert claim.declaration_id is not None
            by_anchor[ReleaseAnchor(claim.episodes[0],day)].append(claim.declaration_id)
    identities = {row["episode_id"]:row for row in native}
    target_anchors = [NativeAnchor(row["season"],row["episode"],date.fromisoformat(row["air_date"]),row["episode_id"])
                      for row in native]
    proposals = []
    for span in suggest_segments(list(by_anchor),target_anchors):
        pairs = []
        for source,target in span.pairs:
            row = identities[target.identity]
            # Disagreement with an explicit prior review never gets overwritten.
            prior = approved_row(conn,trigger.series_id,key,trigger.season,source.number)
            if prior is not None and (prior["target_id"] != target.identity or prior["source_day"] != source.day.isoformat()):
                break
            pairs.append({"sourceEpisode": source.number,"releaseDate":source.day.isoformat(),
                          "targetSeason":target.season,"targetEpisode":target.number,"episodeId":target.identity,
                          "airDate":target.day.isoformat(),"title":row["title"],
                          "alreadyConfirmed": prior is not None,
                          "statementIds":sorted(by_anchor[source])})
        else:
            token=digest([trigger.series_id,key,trigger.season,native[0]["snapshot_id"],pairs,[evidence[i] for p in pairs for i in p["statementIds"]]])
            proposals.append({"token":token,"sourceSeason":trigger.season,"pairs":pairs,
                              "resourceId":resource_id,"statementId":statement_id,"releaseLabel":label})
    return {"releaseLabel":label,"proposals":proposals}


def approved_row(conn,series_id,key,season,episode):
    return conn.execute("""SELECT * FROM episode_numbering_review WHERE series_id=? AND release_key=?
        AND source_season=? AND source_episode=?""",(series_id,key,season,episode)).fetchone()


def confirmation_variant(conn, claim: SourceClaim) -> str | None:
    scope = release_scope(conn,claim)
    if not scope or len(claim.episodes)!=1:
        return None
    key,_,day = scope
    row = approved_row(conn,claim.series_id,key,claim.season,claim.episodes[0])
    if row is None or row["source_day"] != day.isoformat():
        return None
    return PREFIX + key


def resolve_review(conn, claim: SourceClaim, primary: int, now: datetime):
    conflict = (ResolutionStatus.CONFLICT,"reviewed_numbering_evidence_changed",())
    scope = release_scope(conn,claim)
    if not scope or claim.variant_id != PREFIX + scope[0] or len(claim.episodes)!=1:
        return conflict
    key,_,day = scope
    row = approved_row(conn,claim.series_id,key,claim.season,claim.episodes[0])
    if row is None or row["source_day"] != day.isoformat() or row["primary_tmdb_id"] != primary:
        return conflict
    info = [n for n in native_rows(conn,claim.series_id,now) if n["episode_id"] == row["target_id"]]
    expected = NativeCoordinate(primary,row["target_season"],row["target_episode"])
    if (
        len(info)!=1 or not fresh(info,now) or info[0]["air_date"] != row["air_day"]
        or (info[0]["season"],info[0]["episode"]) != (expected.season,expected.episode)
        or EpisodeIdentityStore(conn).output(row["target_id"]) != expected
    ):
        return conflict
    match = EpisodeMatch(claim.episodes[0],(row["target_id"],),expected)
    return ResolutionStatus.RESOLVED,"resolved",(match,)


def approve(conn,resource_id,statement_id,token, *, decision: tuple[str,str] | None=None):
    proposal = next((p for p in preview(conn,resource_id,statement_id)["proposals"] if p["token"]==token),None)
    if proposal is None:
        raise EpisodeIdentityError("numbering_review_changed")
    sources = EpisodeSourceStore(conn)
    trigger = sources._base_claim(statement_id)
    scope = release_scope(conn, trigger)
    assert scope is not None
    key,_,_ = scope
    primary = conn.execute("SELECT primary_tmdb_id FROM episode_series WHERE id=?",(trigger.series_id,)).fetchone()[0]
    if decision:
        task_id, revision=decision
        # A task-scoped confirmation must still be a live numbering decision and
        # refer to a target in this exact evidence segment. The token alone is
        # intentionally sufficient only in the separate work-level admin editor.
        from app.pipeline_store.resource_waits import RAW_NUMBERING_SQL
        from app.job_center.read_model import _ATTENTION_SQL, _MEDIA_JOB_STATE_SQL
        from app.job_center.constants import PIPELINE_VISIBLE_SQL
        current=conn.execute(f"""WITH media_base AS (
            SELECT task.*, {RAW_NUMBERING_SQL} AS source_numbering_wait FROM pipeline_task task
            WHERE task.id=? AND {PIPELINE_VISIBLE_SQL}
        ), mapped AS (SELECT *, {_MEDIA_JOB_STATE_SQL} AS state_group FROM media_base)
        SELECT m.season,m.episode,b.episode_id FROM mapped m JOIN episode_task_binding b ON b.task_id=m.id
        WHERE m.updated_at=? AND b.output_tmdb_id=? AND b.output_season=m.season AND b.output_episode=m.episode
          AND ({_ATTENTION_SQL})='episode_mapping'""",(task_id,revision,primary)).fetchone()
        if not current or not any(not p["alreadyConfirmed"] and p["episodeId"]==current["episode_id"] and p["targetSeason"]==current["season"]
                                  and p["targetEpisode"]==current["episode"] for p in proposal["pairs"]):
            raise EpisodeIdentityError("numbering_review_changed")
    # An existing manual confirmation must never be silently replaced.
    for pair in proposal["pairs"]:
        for identifier in pair["statementIds"]:
            choice = conn.execute("""SELECT variant_id FROM episode_statement_choice
                WHERE statement_id=? AND claim_episode=? AND mode!='auto'""",
                (identifier,pair["sourceEpisode"])).fetchone()
            if choice and choice["variant_id"] != PREFIX+key:
                raise EpisodeIdentityError("numbering_review_explicit_choice_conflict")
    conn.executemany("""INSERT INTO episode_numbering_review VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(series_id,release_key,source_season,source_episode) DO NOTHING""",[
        (trigger.series_id,key,trigger.season,p["sourceEpisode"],p["releaseDate"],primary,
         p["targetSeason"],p["targetEpisode"],p["episodeId"],p["airDate"],utc_stamp(),token,scope[1])
        for p in proposal["pairs"]
    ])
    # Re-project only the verified statements. Never call the pipeline wake-up
    # boundary here; an approved coordinate is not permission to submit to 115.
    from .resolver import EpisodeResolver
    store = EpisodeIdentityStore(conn)
    for pair in proposal["pairs"]:
        for identifier in pair["statementIds"]:
            for claim in sources.claims(identifier):
                if claim.variant_id == PREFIX+key:
                    proof = EpisodeResolver(conn).resolve(claim)
                    if proof.status != ResolutionStatus.RESOLVED:
                        raise EpisodeIdentityError("numbering_review_changed")
                    store.record_resolution(proof,confirmed_by="user")
    rematched = park_reviewed_candidates(conn,[p["episodeId"] for p in proposal["pairs"]])
    store.record_event(trigger.series_id,"source_numbering_segment_confirmed",
        {"sourceSeason":trigger.season,"episodes":[p["sourceEpisode"] for p in proposal["pairs"]],
         "transferAuthorized":False})
    return {"confirmed":len(proposal["pairs"]),"rematched":rematched,"transferAuthorized":False}


def work_preview(conn: sqlite3.Connection, tmdb_id: int) -> dict:
    rows = conn.execute("""SELECT s.*,o.resource_id FROM episode_external_series e
        JOIN episode_source_statement_head h ON h.series_id=e.series_id AND h.active=1
        JOIN episode_source_statement s ON s.id=h.statement_id
        JOIN resource_origin o ON o.id=s.origin_id
        WHERE e.tmdb_id=? AND s.claim_season>0 AND s.excluded=0
          AND o.enabled=1 AND o.published_at IS NOT NULL
          AND json_array_length(s.episodes_json)=1
        ORDER BY o.published_at DESC,s.id LIMIT ?""",(tmdb_id,MAX_ORIGINS+1)).fetchall()
    proposals = []
    seen = set()
    if len(rows)>MAX_ORIGINS:
        return {"releaseLabel":None,"proposals":[],"reviews":reviewed_segments(conn,tmdb_id)}
    # Bound review cost, independent of the number of mirrors or releases.
    for row in rows:
        claim = SourceClaim(row["series_id"],row["origin_id"],row["source_sha256"],
            tuple(json.loads(row["episodes_json"])),row["claim_season"],declaration_id=row["id"])
        scope = release_scope(conn,claim)
        if not scope or (scope[0],claim.season) in seen:
            continue
        try:
            current = preview(conn,row["resource_id"],row["id"])
        except EpisodeIdentityError:
            continue
        seen.add((scope[0],claim.season))
        proposals.extend(current["proposals"])
        if len(seen)>=8 or len(proposals)>=12:
            break
    return {"releaseLabel":None,"proposals":proposals[:12],"reviews":reviewed_segments(conn,tmdb_id)}


def reviewed_segments(conn: sqlite3.Connection, tmdb_id: int) -> list[dict]:
    rows = conn.execute("""SELECT review_id,release_label,source_season,
        MIN(source_episode) AS first,MAX(source_episode) AS last,COUNT(*) AS count
        FROM episode_numbering_review m JOIN episode_external_series e ON e.series_id=m.series_id
        WHERE e.tmdb_id=? GROUP BY review_id,release_label,source_season
        ORDER BY MAX(reviewed_at) DESC,review_id LIMIT 50""",(tmdb_id,)).fetchall()
    return [{"reviewId":r["review_id"],"releaseLabel":r["release_label"],"sourceSeason":r["source_season"],
             "firstEpisode":r["first"],"lastEpisode":r["last"],"episodeCount":r["count"]} for r in rows]


def revoke(conn: sqlite3.Connection, tmdb_id: int, review_id: str) -> dict:
    member = conn.execute("SELECT series_id FROM episode_external_series WHERE tmdb_id=?",(tmdb_id,)).fetchone()
    if member is None:
        raise KeyError(tmdb_id)
    affected={row["target_id"] for row in conn.execute(
        "SELECT target_id FROM episode_numbering_review WHERE series_id=? AND review_id=?",
        (member["series_id"],review_id))}
    result = conn.execute("DELETE FROM episode_numbering_review WHERE series_id=? AND review_id=?",
                          (member["series_id"],review_id))
    if not result.rowcount:
        raise KeyError(review_id)
    clear_revoked_candidates(conn,affected)
    EpisodeIdentityStore(conn).record_event(member["series_id"],"source_numbering_segment_withdrawn",
        {"episodeCount":result.rowcount,"transferAuthorized":False})
    return {"revoked":result.rowcount}


def park_reviewed_candidates(conn: sqlite3.Connection, episode_ids: list[str]) -> int:
    """Update only untouched waiting tasks; awaiting_selection is not dispatchable."""
    from app.domain import TaskState
    from app.pipeline_store import PipelineStore
    from app.repositories import SubscriptionRepo
    from app.services.episode_eligibility import ACTIVE_SUBSCRIPTION_SQL
    from app.services.pipeline_search import SearchDependencies, SearchStage
    from .rematch import has_execution_evidence

    if not conn.in_transaction:
        raise RuntimeError("numbering_review_requires_transaction")
    rows = conn.execute(f"""SELECT pipeline_task.* FROM pipeline_task
      JOIN episode_task_binding b ON b.task_id=pipeline_task.id
      WHERE b.episode_id IN (SELECT value FROM json_each(?))
      AND state='waiting_resource' AND lease_until IS NULL AND history_hidden_at IS NULL
      AND delivery_hold_reason IS NULL AND episode_hold_reason IS NULL
      AND transfer_job_id IS NULL AND delivery_reservation_id IS NULL
      AND forced_candidate_id IS NULL AND selected_candidate_id IS NULL
      AND NOT EXISTS(SELECT 1 FROM resource_candidate c WHERE c.task_id=pipeline_task.id)
      AND {ACTIVE_SUBSCRIPTION_SQL}""",(json.dumps(episode_ids),)).fetchall()
    store = PipelineStore(conn)
    repo = SubscriptionRepo(conn)
    def subscription(identifier: str) -> dict:
        value = repo.get(identifier)
        if value is None:
            raise KeyError(identifier)
        return value
    search = SearchStage(SearchDependencies(store,store.catalog,subscription))
    count = 0
    for row in rows:
        task = dict(row)
        if task["completion_policy"] != "asset_delivery_v1" or has_execution_evidence(conn,task["id"]):
            continue
        ranked,_ = search.eligible_candidates(task,subscription(task["subscription_id"]))
        reviewed = [item for item in ranked if item.get("reviewed_numbering_manual")]
        if not reviewed:
            continue
        store.replace_candidates(task["id"],reviewed,commit=False)
        store.transition(task["id"],TaskState.AWAITING_SELECTION,"search",
            "编号已确认，已找到候选；未发起转存",commit=False)
        count += 1
    return count


def clear_revoked_candidates(conn: sqlite3.Connection, affected: set[str]) -> None:
    from app.domain import TaskState
    from app.pipeline_store import PipelineStore
    from app.pipeline_store.resource_waits import NUMBERING_WAIT_DETAIL, NUMBERING_WAIT_STAGE
    from .candidates import proofs_for_target
    from .rematch import has_execution_evidence

    rows = conn.execute("""SELECT t.id,b.episode_id FROM pipeline_task t
        JOIN episode_task_binding b ON b.task_id=t.id
        WHERE b.episode_id IN (SELECT value FROM json_each(?))
        AND t.state='awaiting_selection' AND t.lease_until IS NULL
        AND t.episode_hold_reason IS NULL AND t.delivery_hold_reason IS NULL
        AND t.transfer_job_id IS NULL AND t.delivery_reservation_id IS NULL
        AND t.selected_candidate_id IS NULL AND t.forced_candidate_id IS NULL""",
        (json.dumps(sorted(affected)),)).fetchall()
    store = PipelineStore(conn)
    for task in rows:
        if has_execution_evidence(conn,task["id"]):
            continue
        candidates = conn.execute("""SELECT id,origin_id FROM resource_candidate c WHERE c.task_id=?
            AND c.selected=0 AND c.auto_excluded=1 AND c.origin_id IS NOT NULL
            AND EXISTS(SELECT 1 FROM json_each(c.match_reasons_json)
                       WHERE value='已核对来源编号，转存需另行确认')""",(task["id"],)).fetchall()
        removed = 0
        for candidate in candidates:
            if not proofs_for_target(conn,task["episode_id"],origin_id=candidate["origin_id"],task_id=task["id"]):
                removed += conn.execute("DELETE FROM resource_candidate WHERE id=?",(candidate["id"],)).rowcount
        if removed and not conn.execute("SELECT 1 FROM resource_candidate WHERE task_id=?",(task["id"],)).fetchone():
            store.transition(task["id"],TaskState.WAITING_RESOURCE,NUMBERING_WAIT_STAGE,
                f"{NUMBERING_WAIT_DETAIL}来源编号已撤回",commit=False)
