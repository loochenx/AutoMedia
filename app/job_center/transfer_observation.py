"""Evidence for read models only: never an authorization, a retry decision or a clock."""
from __future__ import annotations


def transfer_observation(
    *, state: str | None, phase: str | None, prepared: bool,
    provider_state: str | None, saved_result: object, transfer_failure: str | None,
    task_state: str | None, task_failure: str | None,
) -> str | None:
    # The worker stops after an ambiguous external write; the local failure
    # is not a negative receipt. Only use *this transfer's* reason.
    if state == "failed" and transfer_failure in {"offline_unconfirmed", "share_unavailable_uncertain"}:
        return "submission_unknown"
    # v25 populated every transfer row with 'submitted', even before a permit.
    if phase != "submitted":
        return phase or state
    if state in {"failed", "cancelled", "completed", "timed_out"}:
        return state
    # Some writers persist a normalized submit response only inside result, and
    # keep the old provider ID when this attempt was rejected as a duplicate.
    # Read only normalized statuses/booleans, never arbitrary IDs, refs, or messages.
    result = saved_result if isinstance(saved_result, dict) else {}
    raw_state = result.get("provider_state") or result.get("providerState")
    original_state = raw_state if isinstance(raw_state, str) else None
    duplicate_states = {"duplicate", "already_received"}
    if provider_state in duplicate_states or original_state in duplicate_states or result.get("duplicate") is True:
        return "duplicate_unresolved"
    if provider_state == "failed" or original_state == "failed":
        return "failed"
    if result.get("accepted") is False:
        # False can be a missing positive acknowledgement, not a known rejection.
        return "submission_unknown"
    if provider_state == "completed" or (not provider_state and original_state == "completed"):
        return "provider_completed"
    if provider_state in {"unknown", "not_found"}:
        return "submission_unknown"
    if (provider_state or original_state) in {"pending", "processing", "queued"} or result.get("accepted") is True:
        return "submitted"
    if task_failure == "identity_prior_acquisition_requires_reconciliation":
        # Local overlap with an earlier attempt, *not* a duplicate response from 115.
        return "prior_result_unverified"
    if task_state in {"failed", "completed", "cancelled", "adopted"}:
        return "submission_unknown"
    if prepared and state == "submitting":
        return "submitting"
    return "pending" if state == "pending" and not prepared else "submission_unknown"
