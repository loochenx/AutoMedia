"""Evidence for read models only: never an authorization, a retry decision or a clock."""
from __future__ import annotations


def transfer_observation(
    *, state: str | None, phase: str | None, prepared: bool,
    provider_state: str | None, has_remote_id: bool,
    task_state: str | None, task_failure: str | None,
) -> str | None:
    # v25 populated every transfer row with 'submitted', even before a permit.
    if phase != "submitted":
        return phase or state
    if state in {"failed", "cancelled", "completed", "timed_out"}:
        return state
    if provider_state in {"duplicate", "already_received"}:
        return "duplicate_unresolved"
    if provider_state == "failed":
        return "failed"
    if provider_state == "completed":
        return "provider_completed"
    if provider_state in {"unknown", "not_found"}:
        return "submission_unknown"
    if provider_state in {"pending", "processing", "queued"} or has_remote_id:
        return "submitted"
    if task_failure == "identity_prior_acquisition_requires_reconciliation":
        # Local overlap with an earlier attempt, *not* a duplicate response from 115.
        return "prior_result_unverified"
    if task_state in {"failed", "completed", "cancelled", "adopted"}:
        return "submission_unknown"
    if prepared and state == "submitting":
        return "submitting"
    return "pending" if state == "pending" and not prepared else "submission_unknown"
