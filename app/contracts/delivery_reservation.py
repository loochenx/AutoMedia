"""Frozen inputs and decisions for pre-provider delivery reservations."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


DEFAULT_VERSION_INTENT = "default"


@dataclass(frozen=True, slots=True)
class ReservationRequest:
    task_id: str
    root_id: str
    binding_version: int
    drive_id: str
    media_kind: str
    tmdb_id: int
    season: int | None
    episode: int | None
    source_sha256: str
    version_intent: str = DEFAULT_VERSION_INTENT


@dataclass(frozen=True, slots=True)
class DeliveryReservation:
    id: str
    root_id: str
    binding_version: int
    drive_id: str
    identity_key: str
    media_kind: str
    tmdb_id: int
    season: int | None
    episode: int | None
    version_intent: str
    chosen_source_sha256: str
    owner_task_id: str | None
    phase: str
    transfer_job_id: str | None
    attempt_generation: int
    submit_attempt_count: int
    submission_started_at: str | None
    lease_owner: str | None
    lease_until: str | None


@dataclass(frozen=True, slots=True)
class ReservationDecision:
    reservation: DeliveryReservation
    task_id: str | None
    action: str


@dataclass(frozen=True, slots=True)
class ReconciliationEvidence:
    resolver: str
    evidence_kind: str
    evidence_ref: str
    failure_code: str
    observed_at: datetime


@dataclass(frozen=True, slots=True)
class ResolutionDecision:
    resolution_id: str
    reservation: DeliveryReservation
    outcome: str
    reason: str
