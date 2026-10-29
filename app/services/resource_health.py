"""Shared resource health semantics for detail projection and light statistics."""

from datetime import datetime
from collections.abc import Collection


def health_is_current(expires_at: str | None, now: datetime) -> bool:
    if not expires_at:
        return True
    try:
        expires = datetime.fromisoformat(expires_at)
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=now.tzinfo)
        return expires > now
    except ValueError:
        return False


def resource_link_state(
    transfer_type: str,
    *,
    permanent: bool,
    suspected: bool,
    active_count: int,
    active_states: Collection[str],
) -> str:
    if transfer_type != "share":
        return "not_applicable"
    if permanent:
        return "permanent_invalid"
    if suspected:
        return "suspected_invalid"
    if not active_count:
        return "no_active_source"
    if "ok" in active_states:
        return "ok"
    if not active_states:
        return "unchecked"
    if all(state == "bad" for state in active_states):
        return "bad"
    if "locked" in active_states:
        return "locked"
    if "uncertain" in active_states:
        return "uncertain"
    return "unsupported"
