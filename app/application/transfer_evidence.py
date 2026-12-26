"""Local-only request facts. None of these observations grant permission to act."""
from __future__ import annotations

from typing import Any, Literal, TypedDict
import sqlite3
import json
import re

Submission = Literal["prepared", "accepted", "rejected", "unknown"]
Cloud = Literal["processing", "completed", "failed", "unknown"]
Reason = Literal["prepared", "response", "duplicate", "refused", "unconfirmed", "target_conflict"]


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


def save_receipt(conn: sqlite3.Connection, transfer_id: str, attempt: str, cid: str | None,
                 fact: Receipt, observed_at: str) -> None:
    # Same writer transaction as transfer_job; late results cannot overwrite a
    # replacement attempt. Store no URL, cookie, response text or file names.
    conn.execute("""INSERT INTO transfer_request_evidence
        (transfer_id,attempt_at,drive_id,source_hash,target_cid,kind,submission,receipt_state,reason,provider_ref,observed_at)
        SELECT id,submitted_at,drive_id,url_hash,?,transfer_type,?,?,?,?,? FROM transfer_job
        WHERE id=? AND submitted_at=? AND submitted_at IS NOT NULL
        ON CONFLICT(transfer_id,attempt_at) DO UPDATE SET
            submission=excluded.submission, receipt_state=excluded.receipt_state,
            reason=excluded.reason, provider_ref=excluded.provider_ref, observed_at=excluded.observed_at
        WHERE transfer_request_evidence.reason='prepared'
          AND transfer_request_evidence.drive_id=excluded.drive_id
          AND transfer_request_evidence.source_hash=excluded.source_hash
          AND transfer_request_evidence.target_cid=excluded.target_cid""",
        (cid or "", fact["submission"], fact["cloud"], fact["reason"], fact["provider_ref"], observed_at, transfer_id, attempt))


def request_facts(transfer: dict, saved: dict | None) -> dict[str, Any]:
    outer = transfer.get("submit_result")
    result = outer.get("result") if isinstance(outer, dict) else None
    original = normalized_receipt(result) if isinstance(result, dict) else receipt("unknown", reason="unconfirmed")
    if saved:
        original = receipt(saved["submission"], saved["receipt_state"], saved["reason"])
    elif transfer.get("failure_code") in ("share_receive_rejected", "offline_link_rejected"):
        original = receipt("rejected", reason="refused")
    elif transfer.get("failure_code") == "provider_target_mismatch":
        original = receipt("unknown", reason="target_conflict")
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
    facts = dict(submission="unknown", cloud="unknown", reason="unconfirmed",
                 receiptAt=None, lastProviderState=None, lastProviderAt=None, fileIdentity="unknown", inventory="unverified",
                 scope="request" if tid else "no_linked_request", inventoryCheckedAt=None)
    if tid:
        row = conn.execute("""SELECT id,state,submitted_at,drive_id,url_hash,transfer_type,failure_code,
          provider_checked_at,provider_receive_state,provider_target_cid,
          CASE WHEN length(CAST(submit_result_json AS BLOB)) <= 262144 THEN
            CASE WHEN json_valid(submit_result_json) THEN json_extract(submit_result_json, '$.result') END
          END original FROM transfer_job WHERE id=?""",(tid,)).fetchone()
        if not row:
            return facts
        transfer = dict(row)
        if isinstance(transfer["original"],str):
            try:
                transfer["submit_result"] = {"result":json.loads(transfer["original"])}
            except (ValueError, RecursionError):
                pass
        saved = conn.execute("""SELECT * FROM transfer_request_evidence
          WHERE transfer_id=? AND attempt_at=? AND drive_id=? AND source_hash=? AND kind=?""",
                             (tid, transfer.get("submitted_at"), transfer["drive_id"],
                              transfer["url_hash"], transfer["transfer_type"])).fetchone()
        facts.update(request_facts(transfer, dict(saved) if saved else None))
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
    if not tid or not isinstance(ctx, FrozenDeliveryContextV2):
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
      WHERE c.episode_id=? AND c.state='open' AND o.transfer_job_id=?""", (ctx.episode_identity_id,tid)).fetchone()
    if conflict:
        facts["fileIdentity"] = "conflict"
    elif facts["fileIdentity"] == "unknown":
        item = {"ownerId":task_id}
        annotate_file_reviews(conn, [item])
        if item.get("fileEvidence") == "excludes_episode":
            facts["fileIdentity"] = "excludes_episode"
    return facts
