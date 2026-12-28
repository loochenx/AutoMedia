"""Local-only request facts. None of these observations grant permission to act."""
from __future__ import annotations

from typing import Any, Literal, TypedDict
import sqlite3
import hashlib
import json
import re

Submission = Literal["prepared", "accepted", "rejected", "unknown"]
Cloud = Literal["processing", "completed", "failed", "unknown"]
Reason = Literal["prepared", "response", "duplicate", "refused", "unconfirmed", "target_conflict"]


class FileReviewNotSubmitted(ValueError):
    """Local pre-admission check: this particular invocation performed no external read or write."""


class Receipt(TypedDict):
    submission: Submission
    cloud: Cloud
    reason: Reason
    provider_ref: str | None


def receipt(submission: Submission, cloud: Cloud = "unknown", reason: Reason = "response") -> Receipt:
    return {"submission": submission, "cloud": cloud, "reason": reason, "provider_ref": None}


def normalized_receipt(result: dict) -> Receipt:
    state = result.get("provider_state") or result.get("providerState")
    if result.get("duplicate") is True or state in ("duplicate", "already_received"):
        return receipt("unknown", reason="duplicate")
    if result.get("accepted") is not True:
        # Absence of ACK is not rejection. An explicit failure may refer to
        # intake, rather than execution of a submitted request.
        return receipt("unknown", reason="unconfirmed")
    # Adapters also use 'pending' for a bare successful submission. That
    # confirms intake but is not an independent progress observation.
    cloud: Cloud = ("completed" if state == "completed" else "failed" if state == "failed"
                    else "processing" if state == "processing" else "unknown")
    fact = receipt("accepted", cloud)
    ref = result.get("provider_receive_id") or result.get("providerReceiveId")
    if isinstance(ref, (str, int)) and not isinstance(ref, bool) and re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", str(ref)):
        fact["provider_ref"] = str(ref)
    return fact


def target_conflict(result: dict) -> Receipt:
    fact = normalized_receipt(result)
    # The server can accept the request but return an unexpected directory.
    # Keep the explicit ACK, not a terminal result for the selected directory.
    fact["cloud"] = "unknown"
    fact["reason"] = "target_conflict"
    return fact


def operation_digest(row: dict) -> str:
    # Fingerprint the actual directory and file selection at preparation, not
    # the results discovered later. Do not copy file names or cloud paths.
    parts = [row.get(k) for k in ("target_dir","selected_file_ids_json","bound_drive","bound_path","bound_cid","bound_files")]
    return hashlib.sha256(json.dumps(parts, separators=(",",":")).encode()).hexdigest()


_SCOPE_SQL = """SELECT t.submitted_at,t.drive_id,t.url_hash,t.transfer_type,t.target_dir,t.selected_file_ids_json,
       t.provider_target_cid,b.drive_id AS bound_drive,b.path AS bound_path,
       b.cid AS bound_cid, b.expected_json AS bound_files FROM transfer_job AS t
       LEFT JOIN transfer_target_binding AS b ON b.transfer_id=t.id WHERE t.id=?"""


def unsubmitted_placeholder(conn: sqlite3.Connection, task_id: str, transfer_id: str) -> bool:
    """A local empty, pre-permit transfer is not a provider request."""
    return conn.execute("""
        SELECT 1 FROM pipeline_task q
        JOIN delivery_reservation r ON r.id=q.delivery_reservation_id AND r.transfer_job_id=q.transfer_job_id
        JOIN transfer_job t ON t.id=r.transfer_job_id
        WHERE q.id=? AND t.id=? AND r.submit_attempt_count=0 AND r.submission_started_at IS NULL
          AND t.state='pending' AND t.submitted_at IS NULL AND t.submit_result_json IS NULL
          AND t.provider_receive_id IS NULL AND t.provider_receive_state IS NULL
          AND t.discovered_files_json IS NULL AND t.provider_file_refs_json IS NULL
          AND NOT EXISTS (SELECT 1 FROM delivery_transfer_submit_guard g WHERE g.transfer_job_id=t.id)
          AND NOT EXISTS (SELECT 1 FROM transfer_request_evidence e WHERE e.transfer_id=t.id)
    """, (task_id, transfer_id)).fetchone() is not None


def has_frozen_original_account(conn: sqlite3.Connection, transfer_id: str, drive_id: str) -> bool:
    """Check local provenance against the original accepted operation, not today's credential.

    This is necessary evidence for exact-file preflight, not permission to make a request.
    """
    job = conn.execute(_SCOPE_SQL, (transfer_id,)).fetchone()
    if not job or not job["submitted_at"] or job["drive_id"] != drive_id:
        return False
    saved = conn.execute("""SELECT target_cid,account_key FROM transfer_request_evidence
      WHERE transfer_id=? AND attempt_at=? AND drive_id=? AND source_hash=? AND kind=?
      AND operation_sha256=? AND submission='accepted' AND reason='response'""",
        (transfer_id, job["submitted_at"], drive_id, job["url_hash"], job["transfer_type"],
         operation_digest(dict(job))),
    ).fetchone()
    if not saved:
        return False
    targets = [v for v in (job["bound_cid"], job["provider_target_cid"]) if v]
    cid, account = saved["target_cid"], saved["account_key"]
    # With no corroborating local target, a historical ACK alone cannot prove
    # that this selected file belonged to its original receive directory.
    return bool(
        isinstance(account, str) and re.fullmatch(r"[0-9a-f]{64}", account)
        and isinstance(cid, str) and cid.strip() == cid and cid not in ("", "0")
        and targets and all(v == cid for v in targets)
        and (not job["bound_drive"] or job["bound_drive"] == drive_id)
    )


def save_receipt(conn: sqlite3.Connection, transfer_id: str, attempt: str, cid: str | None,
                 fact: Receipt, observed_at: str, account_key: str | None = None) -> None:
    # The ACK may arrive after a new attempt/target/selection. Only preparation
    # creates a frozen scope; a later response is never allowed to create one.
    job = conn.execute(_SCOPE_SQL,(transfer_id,)).fetchone()
    if not job or not attempt or job["submitted_at"] != attempt:
        return
    digest = operation_digest(dict(job))
    if fact["reason"] == "prepared":
        conn.execute("""INSERT INTO transfer_request_evidence
          (transfer_id,attempt_at,drive_id,source_hash,target_cid,kind,operation_sha256,submission,receipt_state,reason,provider_ref,observed_at,account_key)
          VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(transfer_id,attempt_at) DO NOTHING""",
          (transfer_id,attempt,job["drive_id"],job["url_hash"],cid or "",job["transfer_type"],digest,
           fact["submission"],fact["cloud"],fact["reason"],fact["provider_ref"],observed_at,account_key))
    else:
        conn.execute("""UPDATE transfer_request_evidence SET submission=?,receipt_state=?,reason=?,provider_ref=?,observed_at=?
          WHERE transfer_id=? AND attempt_at=? AND drive_id=? AND source_hash=? AND target_cid=? AND kind=?
          AND operation_sha256=? AND reason='prepared'""",
          (fact["submission"],fact["cloud"],fact["reason"],fact["provider_ref"],observed_at,transfer_id,attempt,
           job["drive_id"],job["url_hash"],cid or "",job["transfer_type"],digest))


def request_facts(transfer: dict, saved: dict | None) -> dict[str, Any]:
    outer = transfer.get("submit_result")
    result = outer.get("result") if isinstance(outer, dict) else None
    original = normalized_receipt(result) if isinstance(result, dict) else receipt("unknown", reason="unconfirmed")
    if saved:
        original = receipt(saved["submission"], saved["receipt_state"], saved["reason"])
    elif transfer.get("failure_code") in ("share_receive_rejected", "offline_link_rejected"):
        original = receipt("rejected", reason="refused")
    elif transfer.get("failure_code") == "provider_target_mismatch":
        original = target_conflict(result or {})
    elif not result and transfer.get("state") == "submitting" and transfer.get("submitted_at"):
        original = receipt("prepared", reason="prepared")
    # Older background checks did not always correlate provider history to
    # this exact request. Show that as historical context, not today's result.
    last = transfer.get("provider_receive_state")
    if original["reason"] in ("duplicate", "refused", "target_conflict"):
        last = None
    return dict(submission=original["submission"], cloud=original["cloud"], reason=original["reason"],
                receiptAt=saved["observed_at"] if saved else None,
                lastProviderState=last if last in ("pending","processing","queued","failed","completed") else None,
                lastProviderAt=transfer.get("provider_checked_at") if last in ("pending","processing","queued","failed","completed") else None)


def episode_facts(conn: sqlite3.Connection, task_id: str, *, root_id: str | None,
                  binding_version: int | None, local_path: str | None) -> dict:
    """One episode, one local read snapshot. No cloud, scan, enqueue or mutation."""
    from app.application.pipeline_delivery_context import validate_recorded_task_context, FrozenDeliveryContextV2
    from app.job_center.file_review_evidence import annotate_file_reviews
    from app.pipeline_store import PipelineStore
    from app.services.episode_identity.files import assert_task_file_evidence
    from app.services.library_inventory import FilesystemLibrary

    task = PipelineStore(conn).get_task(task_id)
    tid = task.get("transfer_job_id")
    if (tid and task.get("failure_code") == "identity_prior_acquisition_requires_reconciliation"
            and unsubmitted_placeholder(conn, task_id, tid)):
        tid = None
    facts = dict(submission="unknown", cloud="unknown", reason="unconfirmed",
                 receiptAt=None, lastProviderState=None, lastProviderAt=None, fileIdentity="unknown", inventory="unverified",
                 scope="request" if tid else "no_linked_request", inventoryCheckedAt=None,
                 linkedTransferId=None, cloudObservedAt=None)
    linked = False
    if tid:
        row = conn.execute("""SELECT t.id,t.state,t.submitted_at,t.drive_id,t.url_hash,t.transfer_type,t.failure_code,
          t.target_dir,t.selected_file_ids_json,t.provider_checked_at,t.provider_receive_state,t.provider_target_cid,
          b.drive_id AS bound_drive,b.path AS bound_path,b.cid AS bound_cid,b.expected_json AS bound_files,
          CASE WHEN length(CAST(t.submit_result_json AS BLOB)) <= 262144 THEN
            CASE WHEN json_valid(t.submit_result_json) THEN json_extract(t.submit_result_json, '$.result') END
          END original FROM transfer_job t JOIN transfer_job_task l ON l.transfer_job_id=t.id AND l.task_id=?
          LEFT JOIN transfer_target_binding b ON b.transfer_id=t.id WHERE t.id=?""",(task_id,tid)).fetchone()
        if row and (not task.get("cloud_drive_id") or task["cloud_drive_id"] == row["drive_id"]):
            transfer = dict(row)
            if isinstance(transfer["original"],str):
                try:
                    transfer["submit_result"] = {"result":json.loads(transfer["original"])}
                except (ValueError, RecursionError):
                    pass
            saved = conn.execute("""SELECT * FROM transfer_request_evidence
              WHERE transfer_id=? AND attempt_at=? AND drive_id=? AND source_hash=? AND kind=? AND operation_sha256=?""",
              (tid,transfer["submitted_at"],transfer["drive_id"],transfer["url_hash"],transfer["transfer_type"],
               operation_digest(transfer))).fetchone()
            typed = conn.execute("SELECT 1 FROM transfer_request_evidence WHERE transfer_id=? LIMIT 1",(tid,)).fetchone()
            if saved and saved["reason"] != "target_conflict" and transfer["bound_cid"] and transfer["bound_cid"] != saved["target_cid"]:
                saved = None
            if not typed or saved:
                facts.update(request_facts(transfer, dict(saved) if saved else None))
                # A later poll can record a different server CID. It can invalidate
                # correlation, never rewrite evidence of the original acceptance.
                if (saved and transfer["provider_target_cid"] and transfer["provider_target_cid"] != saved["target_cid"]):
                    facts.update(cloud="unknown",reason="target_conflict",lastProviderAt=None,lastProviderState=None)
                linked = True
                facts["linkedTransferId"] = tid
                if saved and facts["reason"] == "response":
                    from app.application.transfer_observations import confirmed_local
                    confirmed = confirmed_local(conn, task_id)
                    if confirmed:
                        facts["cloud"], facts["cloudObservedAt"] = confirmed
    try:
        ctx = validate_recorded_task_context(conn, task)
    except (ValueError, KeyError, TypeError):
        return facts
    if (root_id, binding_version, local_path) == (ctx.root_id, ctx.binding_version, ctx.local_root):
        lib = FilesystemLibrary(conn, ctx.root_id, ctx.binding_version, ctx.local_root)
        try:
            generation = lib.require_current()
            found = (lib.verified_episode_file(ctx.tmdb_id, ctx.episode_identity_id) is not None
                     if isinstance(ctx, FrozenDeliveryContextV2) else bool(lib.media_by_tmdb(ctx.tmdb_id, "movie")))
            facts.update(inventory="present" if found else "missing", inventoryCheckedAt=generation["last_complete_at"])
        except (ValueError, KeyError, OSError):
            pass  # An unbound/unavailable inventory must never establish absence.
    if not linked or facts["reason"] == "target_conflict" or not isinstance(ctx, FrozenDeliveryContextV2):
        return facts
    observed = conn.execute("""SELECT 1 FROM episode_task_file_evidence e
      JOIN episode_original_file_observation o ON o.id=e.observation_id
      WHERE e.task_id=? AND e.episode_id=? AND o.transfer_job_id=?""", (task_id,ctx.episode_identity_id,tid)).fetchone()
    if observed:
        try:
            assert_task_file_evidence(conn, task_id)
            facts["fileIdentity"] = "matched"
        except (ValueError, KeyError, TypeError):
            pass
    conflict = conn.execute("""SELECT 1 FROM episode_acquisition_conflict c
      JOIN episode_original_file_observation o ON o.id=c.observation_id AND o.resource_id=c.resource_id
      WHERE c.episode_id=? AND c.state='open' AND o.transfer_job_id=?
        AND COALESCE(c.error_code,'') <> 'complete_files_do_not_contain_target'""", (ctx.episode_identity_id,tid)).fetchone()
    if conflict:
        facts["fileIdentity"] = "conflict"
    elif facts["fileIdentity"] == "unknown":
        item = {"ownerId":task_id}
        annotate_file_reviews(conn, [item])
        if item.get("fileEvidence") == "excludes_episode":
            facts["fileIdentity"] = "excludes_episode"
        else:
            from app.application.held_transfer import verify_inherited_absence
            from app.services.episode_identity.execution_files import received_files_exclude_target

            transfer_row = conn.execute("SELECT * FROM transfer_job WHERE id=?", (tid,)).fetchone()
            if transfer_row is not None:
                try:
                    verify_inherited_absence(conn, task, dict(transfer_row))
                    facts["fileIdentity"] = "excludes_episode"
                except (ValueError, KeyError, TypeError):
                    try:
                        if received_files_exclude_target(conn, task, dict(transfer_row)):
                            facts["fileIdentity"] = "excludes_episode"
                    except (ValueError, KeyError, TypeError):
                        pass
    return facts
