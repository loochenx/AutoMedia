"""Durable delivery reservations before the single allowed provider submit.

This module owns no provider client.  The caller persists a reservation and
calls :meth:`authorize_submit` immediately before its existing 115 operation.
After authorization, every restart or expired lease requires reconciliation;
there is no timeout path back to another submit.
"""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import contextmanager, nullcontext
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Iterator
from uuid import UUID, uuid4

from app.contracts.delivery_reservation import (
    DEFAULT_VERSION_INTENT,
    DeliveryReservation,
    ReconciliationEvidence,
    ReservationDecision,
    ReservationRequest,
    ResolutionDecision,
)

if TYPE_CHECKING:
    from app.contracts.episode_identity import Resolution
    from app.services.episode_identity.submission import ProviderSubmission

_SHA256 = re.compile(r"[0-9a-f]{64}")
_SAFE_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}")
_SAFE_KIND = re.compile(r"[a-z][a-z0-9_]{0,63}")
_TERMINAL_TRANSFER_STATES = frozenset({"completed", "failed", "cancelled"})
_CONFIRMED_NO_EFFECT_FAILURES = {
    "share_receive_rejected": frozenset({"4200045"}),
    "share_not_receivable": frozenset({"4100018"}),
    "access_code_invalid": None,
    "share_invalid": None,
    "share_expired": None,
    "share_cancelled": None,
    "share_preflight_failed": None,
}
TRANSFER_RECONCILIATION_CODES = frozenset({
    "share_unavailable_uncertain",
    "offline_unconfirmed",
    "provider_unconfirmed",
    "duplicate_unresolved",
    "provider_receive_failed",
    "provider_target_mismatch",
    "provider_completed_no_files",
    "transfer_timeout",
    "provider_rejected",
    "offline_provider_failed",
    "reservation_reconciliation_required",
    "identity_prior_acquisition_requires_reconciliation",
    "identity_equivalent_reservation_requires_reconciliation",
})


class DeliveryReservationError(ValueError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _stamp(value: datetime | None = None) -> str:
    current = value or datetime.now(timezone.utc)
    if current.tzinfo is None:
        raise DeliveryReservationError("reservation_time_naive")
    return current.astimezone(timezone.utc).isoformat()


def _uuid(value: str, code: str) -> str:
    try:
        parsed = UUID(value)
    except (ValueError, AttributeError):
        raise DeliveryReservationError(code) from None
    if str(parsed) != value:
        raise DeliveryReservationError(code)
    return value


def _reservation(row: sqlite3.Row | dict) -> DeliveryReservation:
    value = dict(row)
    return DeliveryReservation(
        id=value["id"], root_id=value["root_id"],
        binding_version=int(value["binding_version"]), drive_id=value["drive_id"],
        identity_key=value["identity_key"], media_kind=value["media_kind"],
        tmdb_id=int(value["tmdb_id"]), season=value["season"], episode=value["episode"],
        version_intent=value["version_intent"],
        chosen_source_sha256=value["chosen_source_sha256"],
        owner_task_id=value["owner_task_id"], phase=value["phase"],
        transfer_job_id=value["transfer_job_id"],
        attempt_generation=int(value["attempt_generation"]),
        submit_attempt_count=int(value["submit_attempt_count"]),
        submission_started_at=value["submission_started_at"],
        lease_owner=value["lease_owner"], lease_until=value["lease_until"],
    )


@contextmanager
def _transaction(conn: sqlite3.Connection) -> Iterator[None]:
    if conn.in_transaction:
        raise RuntimeError("delivery_reservation_requires_dedicated_connection")
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


class DeliveryReservationService:
    """Database-only reservation boundary for later pipeline integration."""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    @staticmethod
    def can_rotate_failure_code(failure_code: str | None) -> bool:
        """Whether this code can enter the stricter persisted no-effect check."""
        return str(failure_code or "") in _CONFIRMED_NO_EFFECT_FAILURES

    @staticmethod
    def requires_manual_reconciliation(task: dict) -> bool:
        """Hide stale retry flags for provider outcomes that remain uncertain."""
        return bool(
            task.get("delivery_reservation_id")
            and task.get("failure_stage") == "transfer"
            and str(task.get("failure_code") or "")
            in TRANSFER_RECONCILIATION_CODES
        )

    @staticmethod
    def _identity(request: ReservationRequest) -> str:
        if request.tmdb_id <= 0:
            raise DeliveryReservationError("reservation_identity_invalid")
        if request.media_kind == "movie":
            if request.season is not None or request.episode is not None:
                raise DeliveryReservationError("reservation_identity_invalid")
            return f"movie:{request.tmdb_id}"
        if request.media_kind != "tv":
            raise DeliveryReservationError("reservation_identity_invalid")
        if (
            not isinstance(request.season, int) or request.season < 0
            or not isinstance(request.episode, int) or request.episode < 1
        ):
            raise DeliveryReservationError("reservation_identity_invalid")
        return f"tv:{request.tmdb_id}:s{request.season}:e{request.episode}"

    @staticmethod
    def _version_intent(value: str) -> str:
        if value == DEFAULT_VERSION_INTENT:
            return value
        prefix = "explicit:"
        if not value.startswith(prefix):
            raise DeliveryReservationError("reservation_version_intent_invalid")
        _uuid(value.removeprefix(prefix), "reservation_version_intent_invalid")
        return value

    @classmethod
    def _validate_request(cls, request: ReservationRequest) -> tuple[str, str]:
        if request.binding_version < 1:
            raise DeliveryReservationError("reservation_binding_invalid")
        if (
            not request.drive_id or len(request.drive_id) > 128
            or any(ord(char) < 32 for char in request.drive_id)
        ):
            raise DeliveryReservationError("reservation_drive_invalid")
        if not _SHA256.fullmatch(request.source_sha256):
            raise DeliveryReservationError("reservation_source_invalid")
        return cls._identity(request), cls._version_intent(request.version_intent)

    def get(self, reservation_id: str) -> DeliveryReservation:
        row = self.conn.execute(
            "SELECT * FROM delivery_reservation WHERE id=?", (reservation_id,),
        ).fetchone()
        if row is None:
            raise DeliveryReservationError("reservation_missing")
        return _reservation(row)

    def _active_claims(self, reservation_id: str) -> list[sqlite3.Row]:
        return self.conn.execute(
            """SELECT * FROM delivery_reservation_claim
               WHERE reservation_id=? AND state='active' ORDER BY joined_at,task_id""",
            (reservation_id,),
        ).fetchall()

    def _repair_owner(self, reservation: DeliveryReservation) -> DeliveryReservation:
        active = self._active_claims(reservation.id)
        owner = reservation.owner_task_id
        if owner and reservation.phase in {"reserved", "bound"} and not self._submit_started(reservation):
            from app.services.episode_eligibility import subscription_wants_task

            if not subscription_wants_task(self.conn, owner):
                eligible = [
                    row for row in active
                    if subscription_wants_task(self.conn, row["task_id"])
                ]
                if eligible:
                    successor = next(
                        (row for row in eligible if row["source_sha256"] == reservation.chosen_source_sha256),
                        eligible[0],
                    )
                    if successor["source_sha256"] != reservation.chosen_source_sha256:
                        # There is no consumed permit. The old transfer can still
                        # be used by another episode's independent reservation.
                        self.conn.execute(
                            """UPDATE delivery_reservation SET owner_task_id=?,chosen_source_sha256=?,
                               transfer_job_id=NULL,phase='reserved' WHERE id=?""",
                            (successor["task_id"], successor["source_sha256"], reservation.id),
                        )
                    else:
                        self.conn.execute("UPDATE delivery_reservation SET owner_task_id=? WHERE id=?",
                                          (successor["task_id"], reservation.id))
                    return self.get(reservation.id)
        active_ids = {row["task_id"] for row in active}
        if owner not in active_ids:
            from app.services.episode_identity.permit import task_identity_context
            next_participant = active[0] if active else None
            owner = next_participant["task_id"] if next_participant is not None else None
            source = reservation.chosen_source_sha256
            if (next_participant is not None and next_participant["source_sha256"] != source
                    and reservation.phase in {"reserved", "bound"}
                    and task_identity_context(self.conn, next_participant["task_id"]) is not None
                    and not self._submit_started(reservation)):
                # Before a permit the next_participant can use its own proposal. The
                # original transfer row and links remain available to its pack.
                self.conn.execute(
                    "UPDATE delivery_reservation SET transfer_job_id=NULL,phase='reserved' WHERE id=?",
                    (reservation.id,),
                )
                source = next_participant["source_sha256"]
            self.conn.execute(
                "UPDATE delivery_reservation SET owner_task_id=?,chosen_source_sha256=? WHERE id=?",
                (owner, source, reservation.id),
            )
            reservation = self.get(reservation.id)
        return reservation

    def _decision(self, reservation: DeliveryReservation,
                  task_id: str | None = None) -> ReservationDecision:
        active = self._active_claims(reservation.id)
        if reservation.phase == "completed":
            action = "completed"
        elif not active:
            action = "no_active_claims"
        elif reservation.phase == "reserved":
            action = "create_transfer" if task_id == reservation.owner_task_id else "wait_owner"
        elif reservation.phase == "bound":
            action = "authorize_submit" if task_id == reservation.owner_task_id else "wait_owner"
        elif reservation.phase == "submitted":
            action = "await_transfer"
        elif reservation.phase == "failed":
            action = "manual_review"
        else:
            action = "recover_required"
        return ReservationDecision(reservation=reservation, task_id=task_id, action=action)

    def reserve(self, request: ReservationRequest, *, now: datetime | None = None,
                identity_proof: Resolution | None = None) -> ReservationDecision:
        """Create or join the lifetime reservation for one media/version identity."""
        identity_key, version_intent = self._validate_request(request)
        stamp = _stamp(now)
        with _transaction(self.conn):
            root = self.conn.execute(
                "SELECT binding_version FROM asset_root WHERE id=?", (request.root_id,),
            ).fetchone()
            if root is None:
                raise DeliveryReservationError("reservation_root_missing")
            if int(root["binding_version"]) != request.binding_version:
                raise DeliveryReservationError("reservation_binding_changed")
            task_row = self.conn.execute(
                "SELECT * FROM pipeline_task WHERE id=?", (request.task_id,),
            ).fetchone()
            if task_row is None:
                raise DeliveryReservationError("reservation_task_missing")
            task = dict(task_row)
            if task.get("completion_policy") != "asset_delivery_v1":
                raise DeliveryReservationError("reservation_policy_not_enabled")
            predecessor = task.get("replaces_task_id")
            if predecessor and version_intent != f"explicit:{predecessor}":
                raise DeliveryReservationError("reservation_replacement_identity_conflict")
            task_identity = (
                f"movie:{int(task['tmdb_id'])}" if task["media_kind"] == "movie"
                else f"tv:{int(task['tmdb_id'])}:s{int(task['season'])}:e{int(task['episode'])}"
            )
            if task_identity != identity_key or task["media_kind"] != request.media_kind:
                raise DeliveryReservationError("reservation_task_identity_conflict")
            prior_claim = self.conn.execute(
                """SELECT claim.*,reservation.*
                   FROM delivery_reservation_claim claim
                   JOIN delivery_reservation reservation ON reservation.id=claim.reservation_id
                   WHERE claim.task_id=?""", (request.task_id,),
            ).fetchone()
            if prior_claim is not None:
                prior = _reservation(prior_claim)
                identity_conflict = (
                    prior.root_id != request.root_id
                    or prior.binding_version != request.binding_version
                    or prior.drive_id != request.drive_id
                    or prior.identity_key != identity_key
                    or prior.version_intent != version_intent
                )
                source_changed = prior_claim["source_sha256"] != request.source_sha256
                source_change_allowed = (
                    source_changed
                    and prior.phase == "reserved"
                    and prior.transfer_job_id is None
                    and prior.submit_attempt_count == 0
                    and task["state"] == "pending_transfer"
                )
                if identity_conflict or (source_changed and not source_change_allowed):
                    raise DeliveryReservationError("reservation_task_claim_conflict")
                if task["state"] == "cancelled":
                    raise DeliveryReservationError("reservation_task_cancelled")
                if source_change_allowed:
                    self.conn.execute(
                        """UPDATE delivery_reservation_claim SET source_sha256=?,updated_at=?
                           WHERE reservation_id=? AND task_id=?""",
                        (request.source_sha256, stamp, prior.id, request.task_id),
                    )
                    if prior.owner_task_id == request.task_id:
                        self.conn.execute(
                            """UPDATE delivery_reservation SET chosen_source_sha256=?,updated_at=?
                               WHERE id=?""",
                            (request.source_sha256, stamp, prior.id),
                        )
                if prior_claim["state"] == "cancelled":
                    self.conn.execute(
                        """UPDATE delivery_reservation_claim
                           SET state='active',cancelled_at=NULL,updated_at=? WHERE task_id=?""",
                        (stamp, request.task_id),
                    )
                if identity_proof is not None:
                    self._attach_proof(prior.id, request.task_id, identity_proof)
                prior = self._repair_owner(self.get(prior.id))
                return self._decision(prior, request.task_id)
            if task["state"] != "pending_transfer":
                raise DeliveryReservationError("reservation_task_state_conflict")
            existing_task_reservation = task.get("delivery_reservation_id")
            if existing_task_reservation:
                raise DeliveryReservationError("reservation_task_claim_conflict")
            row = self.conn.execute(
                """SELECT * FROM delivery_reservation
                   WHERE root_id=? AND binding_version=? AND drive_id=?
                     AND identity_key=? AND version_intent=?""",
                (
                    request.root_id, request.binding_version, request.drive_id,
                    identity_key, version_intent,
                ),
            ).fetchone()
            if row is None:
                reservation_id = str(uuid4())
                self.conn.execute(
                    """INSERT INTO delivery_reservation
                       (id,root_id,binding_version,drive_id,identity_key,media_kind,
                        tmdb_id,season,episode,version_intent,chosen_source_sha256,
                        owner_task_id,phase,created_at,updated_at)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?, 'reserved',?,?)""",
                    (
                        reservation_id, request.root_id, request.binding_version,
                        request.drive_id, identity_key, request.media_kind, request.tmdb_id,
                        request.season, request.episode, version_intent,
                        request.source_sha256, request.task_id, stamp, stamp,
                    ),
                )
                reservation = self.get(reservation_id)
            else:
                reservation = _reservation(row)
            subscription_id = task.get("subscription_id")
            if not isinstance(subscription_id, str) or not subscription_id:
                raise DeliveryReservationError("reservation_subscription_missing")
            self.conn.execute(
                """INSERT INTO delivery_reservation_claim
                   (reservation_id,task_id,subscription_id,source_sha256,state,joined_at,updated_at)
                   VALUES (?,?,?,?,'active',?,?)""",
                (
                    reservation.id, request.task_id, subscription_id,
                    request.source_sha256, stamp, stamp,
                ),
            )
            changed = self.conn.execute(
                """UPDATE pipeline_task SET delivery_reservation_id=?,updated_at=?
                   WHERE id=? AND delivery_reservation_id IS NULL""",
                (reservation.id, stamp, request.task_id),
            )
            if changed.rowcount != 1:
                raise DeliveryReservationError("reservation_task_claim_conflict")
            if identity_proof is not None:
                self._attach_proof(reservation.id, request.task_id, identity_proof)
            reservation = self._repair_owner(self.get(reservation.id))
            return self._decision(reservation, request.task_id)

    def _attach_proof(self, reservation_id: str, task_id: str, proof: Resolution) -> None:
        from app.contracts.episode_identity import EpisodeIdentityError
        from app.services.episode_identity.permit import attach_identity_proof

        try:
            attach_identity_proof(self.conn, reservation_id, task_id, proof)
        except EpisodeIdentityError as exc:
            raise DeliveryReservationError(str(exc)) from None

    def bind_transfer(self, reservation_id: str, task_id: str, transfer_job_id: str,
                      *, now: datetime | None = None) -> ReservationDecision:
        """Bind the one existing transfer row; never creates or submits it."""
        stamp = _stamp(now)
        with _transaction(self.conn):
            reservation = self._repair_owner(self.get(reservation_id))
            if reservation.transfer_job_id is not None:
                if reservation.transfer_job_id != transfer_job_id:
                    raise DeliveryReservationError("reservation_transfer_conflict")
                return self._decision(reservation, task_id)
            claim = self.conn.execute(
                """SELECT state FROM delivery_reservation_claim
                   WHERE reservation_id=? AND task_id=?""", (reservation_id, task_id),
            ).fetchone()
            if claim is None or claim["state"] != "active" or reservation.owner_task_id != task_id:
                raise DeliveryReservationError("reservation_owner_required")
            if reservation.phase != "reserved":
                raise DeliveryReservationError("reservation_phase_conflict")
            transfer = self.conn.execute(
                "SELECT * FROM transfer_job WHERE id=?", (transfer_job_id,),
            ).fetchone()
            linked = self.conn.execute(
                """SELECT 1 FROM transfer_job_task
                   WHERE transfer_job_id=? AND task_id=?""", (transfer_job_id, task_id),
            ).fetchone()
            if transfer is None or linked is None:
                raise DeliveryReservationError("reservation_transfer_missing")
            if transfer["drive_id"] != reservation.drive_id:
                raise DeliveryReservationError("reservation_transfer_drive_conflict")
            source_hashes = {transfer["url_hash"], transfer["share_hash"]}
            if reservation.chosen_source_sha256 not in source_hashes:
                raise DeliveryReservationError("reservation_transfer_source_conflict")
            transfer_state = str(transfer["state"])
            if transfer_state == "pending":
                phase = "bound"
            elif transfer_state == "completed" and transfer["receive_phase"] == "completed":
                phase = "completed"
            else:
                phase = "reconcile_required"
            self.conn.execute(
                """UPDATE delivery_reservation
                   SET transfer_job_id=?,phase=?,updated_at=? WHERE id=? AND phase='reserved'""",
                (transfer_job_id, phase, stamp, reservation_id),
            )
            return self._decision(self.get(reservation_id), task_id)

    def _has_effectful_equivalent_episode(self, reservation: DeliveryReservation) -> bool:
        """Only compare confirmed native aliases, inside the existing submit transaction."""
        if reservation.media_kind != "tv" or not self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='episode_external_alias'",
        ).fetchone():
            return False
        return self.conn.execute(
            """SELECT 1
               FROM episode_external_alias current
               JOIN episode_external_series ns ON ns.tmdb_id=current.tmdb_id
               JOIN episode_identity episode ON episode.id=current.episode_id
                   AND episode.series_id=ns.series_id
               JOIN episode_external_alias peer ON peer.episode_id=current.episode_id
                   AND peer.state='active' AND (peer.season=0)=(current.season=0)
               JOIN episode_external_series peer_ns ON peer_ns.tmdb_id=peer.tmdb_id
                   AND peer_ns.series_id=ns.series_id
               JOIN delivery_reservation other ON other.identity_key=
                   printf('tv:%d:s%d:e%d',peer.tmdb_id,peer.season,peer.episode)
               LEFT JOIN transfer_job peer_transfer ON peer_transfer.id=other.transfer_job_id
               LEFT JOIN episode_reservation_binding own_binding ON own_binding.reservation_id=?
               LEFT JOIN episode_reservation_binding peer_binding ON peer_binding.reservation_id=other.id
               WHERE current.tmdb_id=? AND current.season=? AND current.episode=?
                   AND current.state='active'
                   AND other.id<>? AND other.root_id=? AND other.binding_version=?
                   AND other.drive_id=? AND other.version_intent=?
                   AND (own_binding.reservation_id IS NULL OR peer_binding.reservation_id IS NULL
                        OR (own_binding.scope_sha256=peer_binding.scope_sha256
                            AND own_binding.policy_sha256=peer_binding.policy_sha256))
                   AND (peer_transfer.state IN ('submitting','transferring','completed')
                        OR NULLIF(peer_transfer.provider_receive_id,'') IS NOT NULL
                        OR other.submit_attempt_count>0 OR other.phase IN
                        ('reconcile_required','submitted','completed') OR EXISTS (
                        SELECT 1 FROM delivery_transfer_submit_guard guard
                        WHERE guard.transfer_job_id=other.transfer_job_id))
               LIMIT 1""",
            (reservation.id, reservation.tmdb_id, reservation.season, reservation.episode, reservation.id,
             reservation.root_id, reservation.binding_version, reservation.drive_id,
             reservation.version_intent),
        ).fetchone() is not None

    def authorize_submit(
        self, reservation_id: str, task_id: str, worker_id: str,
        *, lease_until: datetime, now: datetime | None = None,
    ) -> ReservationDecision:
        """Consume the only submit permit and close cancellation atomically.

        ``transferring`` starts at this local write boundary, before provider
        I/O.  It means that a submit permit has been consumed; it does not
        claim that the provider accepted the request.  A crash from this point
        remains reconcile-only and must never return to an automatic submit.
        """
        stamp = _stamp(now)
        current = datetime.fromisoformat(stamp)
        if (
            not _SAFE_TOKEN.fullmatch(worker_id) or "://" in worker_id
            or lease_until.tzinfo is None
            or not current < lease_until.astimezone(timezone.utc) <= current + timedelta(minutes=15)
        ):
            raise DeliveryReservationError("reservation_lease_invalid")
        with _transaction(self.conn):
            from app.services.episode_eligibility import subscription_wants_task

            if not subscription_wants_task(self.conn, task_id):
                raise DeliveryReservationError("reservation_demand_changed")
            reservation = self._repair_owner(self.get(reservation_id))
            if reservation.phase != "bound":
                return self._decision(reservation, task_id)
            claim = self.conn.execute(
                """SELECT 1 FROM delivery_reservation_claim
                   WHERE reservation_id=? AND task_id=? AND state='active'""",
                (reservation_id, task_id),
            ).fetchone()
            if claim is None or reservation.owner_task_id != task_id:
                raise DeliveryReservationError("reservation_owner_required")
            task = self.conn.execute(
                """SELECT state,completion_policy,delivery_reservation_id,
                          delivery_hold_reason
                   FROM pipeline_task WHERE id=?""",
                (task_id,),
            ).fetchone()
            if task is None:
                raise DeliveryReservationError("reservation_task_missing")
            if task["delivery_hold_reason"]:
                raise DeliveryReservationError("reservation_task_held")
            if (
                task["completion_policy"] != "asset_delivery_v1"
                or task["delivery_reservation_id"] != reservation_id
            ):
                raise DeliveryReservationError("reservation_task_claim_conflict")
            if task["state"] == "cancelled":
                raise DeliveryReservationError("reservation_task_cancelled")
            if task["state"] != "pending_transfer":
                raise DeliveryReservationError("reservation_task_state_conflict")
            guard = self.conn.execute(
                "SELECT * FROM delivery_transfer_submit_guard WHERE transfer_job_id=?",
                (reservation.transfer_job_id,),
            ).fetchone()
            if guard is not None:
                self.conn.execute(
                    """UPDATE delivery_reservation
                       SET phase='reconcile_required',updated_at=? WHERE id=?""",
                    (stamp, reservation_id),
                )
                action = (
                    "wait_shared_transfer"
                    if guard["leader_reservation_id"] != reservation_id
                    else "recover_required"
                )
                return ReservationDecision(
                    reservation=self.get(reservation_id), task_id=task_id,
                    action=action,
                )
            transfer = self.conn.execute(
                "SELECT * FROM transfer_job WHERE id=?", (reservation.transfer_job_id,),
            ).fetchone()
            if transfer is None:
                raise DeliveryReservationError("reservation_transfer_missing")
            from app.services.episode_identity.cutover import prior_request
            if prior_request(self.conn, transfer, task_id):
                raise DeliveryReservationError("reservation_reconciliation_required")
            if transfer["state"] != "pending" or reservation.submit_attempt_count != 0:
                self.conn.execute(
                    """UPDATE delivery_reservation
                       SET phase='reconcile_required',updated_at=? WHERE id=?""",
                    (stamp, reservation_id),
                )
                return self._decision(self.get(reservation_id), task_id)
            linked = self.conn.execute(
                """SELECT 1 FROM transfer_job_task
                   WHERE transfer_job_id=? AND task_id=?""",
                (reservation.transfer_job_id, task_id),
            ).fetchone()
            if linked is None:
                raise DeliveryReservationError("reservation_transfer_missing")
            # A different underlying transfer cannot consume a second permit for a
            # confirmed equivalent episode and the same legacy delivery scope.
            if self._has_effectful_equivalent_episode(reservation):
                raise DeliveryReservationError("identity_equivalent_reservation_requires_reconciliation")
            self.conn.execute(
                """INSERT INTO delivery_transfer_submit_guard
                   (transfer_job_id,leader_reservation_id,authorized_at)
                   VALUES (?,?,?)""",
                (reservation.transfer_job_id, reservation_id, stamp),
            )
            self._verify_identity_submission(reservation, task_id, new_authorization=True)
            changed_reservation = self.conn.execute(
                """UPDATE delivery_reservation
                   SET phase='reconcile_required',submit_attempt_count=1,
                       submission_started_at=?,lease_owner=?,lease_until=?,updated_at=?
                   WHERE id=? AND phase='bound' AND submit_attempt_count=0""",
                (
                    stamp, worker_id, lease_until.astimezone(timezone.utc).isoformat(),
                    stamp, reservation_id,
                ),
            )
            changed_transfer = self.conn.execute(
                """UPDATE transfer_job SET state='submitting'
                   WHERE id=? AND state='pending'""",
                (reservation.transfer_job_id,),
            )
            changed_task = self.conn.execute(
                """UPDATE pipeline_task SET state='transferring',updated_at=?
                   WHERE id=? AND state='pending_transfer'
                     AND delivery_reservation_id=?
                     AND delivery_hold_reason IS NULL""",
                (stamp, task_id, reservation_id),
            )
            if (
                changed_reservation.rowcount != 1
                or changed_transfer.rowcount != 1
                or changed_task.rowcount != 1
            ):
                raise DeliveryReservationError("reservation_submit_conflict")
            return ReservationDecision(
                reservation=self.get(reservation_id), task_id=task_id, action="submit_once",
            )

    def _verify_identity_submission(
        self, reservation: DeliveryReservation, task_id: str,
        *, new_authorization: bool,
    ) -> ProviderSubmission | None:
        from app.services.episode_identity.permit import assert_identity_permit
        from app.contracts.episode_identity import EpisodeIdentityError
        try:
            proof = assert_identity_permit(self.conn, reservation.id, task_id, new_authorization=new_authorization)
            if proof is None:
                return None
            from app.services.episode_identity.submission import authorized_request, freeze_submission

            transfer = self.conn.execute(
                """SELECT id,url,drive_id,target_dir,transfer_type,selected_file_ids_json
                   FROM transfer_job WHERE id=?""", (reservation.transfer_job_id,),
            ).fetchone()
            if new_authorization:
                freeze_submission(self.conn, transfer, task_id, proof, reservation.chosen_source_sha256)
                return None
            if reservation.lease_until is None or datetime.fromisoformat(reservation.lease_until) <= datetime.now(timezone.utc):
                raise EpisodeIdentityError("reservation_reconciliation_required")
            return authorized_request(self.conn, transfer, task_id, proof)
        except (EpisodeIdentityError,ValueError,KeyError,TypeError) as exc:
            code=str(exc) if isinstance(exc,EpisodeIdentityError) else 'identity_submit_proof_invalid'
            raise DeliveryReservationError(code) from None

    def assert_submit_active(self, reservation_id: str, task_id: str) -> ProviderSubmission | None:
        """Verify every durable permit fact immediately before provider submit."""
        with _transaction(self.conn):
            reservation = self.get(reservation_id)
            if (
                reservation.owner_task_id != task_id
                or reservation.phase != "reconcile_required"
                or reservation.submit_attempt_count != 1
                or not reservation.transfer_job_id
            ):
                raise DeliveryReservationError("reservation_submit_inactive")
            claim = self.conn.execute(
                """SELECT 1 FROM delivery_reservation_claim
                   WHERE reservation_id=? AND task_id=? AND state='active'""",
                (reservation_id, task_id),
            ).fetchone()
            task = self.conn.execute(
                """SELECT state,completion_policy,delivery_reservation_id,
                          delivery_hold_reason
                   FROM pipeline_task WHERE id=?""",
                (task_id,),
            ).fetchone()
            guard = self.conn.execute(
                """SELECT leader_reservation_id FROM delivery_transfer_submit_guard
                   WHERE transfer_job_id=?""",
                (reservation.transfer_job_id,),
            ).fetchone()
            transfer = self.conn.execute(
                "SELECT * FROM transfer_job WHERE id=?",
                (reservation.transfer_job_id,),
            ).fetchone()
            from app.services.episode_identity.cutover import prior_request
            if transfer is not None and prior_request(self.conn, transfer, task_id):
                raise DeliveryReservationError("reservation_reconciliation_required")
            linked = self.conn.execute(
                """SELECT 1 FROM transfer_job_task
                   WHERE transfer_job_id=? AND task_id=?""",
                (reservation.transfer_job_id, task_id),
            ).fetchone()
            if task is not None and task["delivery_hold_reason"]:
                raise DeliveryReservationError("reservation_task_held")
            if (
                claim is None
                or task is None
                or task["state"] != "transferring"
                or task["completion_policy"] != "asset_delivery_v1"
                or task["delivery_reservation_id"] != reservation_id
                or guard is None
                or guard["leader_reservation_id"] != reservation_id
                or transfer is None
                or transfer["state"] != "submitting"
                or linked is None
            ):
                raise DeliveryReservationError("reservation_submit_inactive")
            return self._verify_identity_submission(reservation, task_id, new_authorization=False)

    def record_outcome(
        self, reservation_id: str, transfer_job_id: str, callback_id: str, outcome: str,
        *, now: datetime | None = None,
    ) -> ReservationDecision:
        """Record an idempotent local callback after the existing transfer row is updated."""
        _uuid(callback_id, "reservation_callback_invalid")
        if outcome not in {"accepted", "uncertain", "completed", "failed"}:
            raise DeliveryReservationError("reservation_outcome_invalid")
        stamp = _stamp(now)
        with _transaction(self.conn):
            reservation = self.get(reservation_id)
            if reservation.transfer_job_id != transfer_job_id:
                raise DeliveryReservationError("reservation_transfer_conflict")
            prior = self.conn.execute(
                "SELECT * FROM delivery_reservation_callback WHERE callback_id=?",
                (callback_id,),
            ).fetchone()
            if prior is not None:
                if (
                    prior["reservation_id"] != reservation_id
                    or prior["transfer_job_id"] != transfer_job_id
                    or prior["outcome"] != outcome
                ):
                    raise DeliveryReservationError("reservation_callback_conflict")
                return self._decision(reservation)
            transfer = self.conn.execute(
                "SELECT * FROM transfer_job WHERE id=?", (transfer_job_id,),
            ).fetchone()
            if transfer is None:
                raise DeliveryReservationError("reservation_transfer_missing")
            if outcome == "completed":
                if transfer["state"] != "completed" or transfer["receive_phase"] != "completed":
                    raise DeliveryReservationError("reservation_transfer_not_completed")
                phase = "completed"
            elif reservation.phase == "completed":
                phase = "completed"
            elif outcome == "accepted":
                if transfer["state"] not in {"submitting", "transferring"}:
                    raise DeliveryReservationError("reservation_transfer_state_conflict")
                phase = "submitted"
            elif outcome == "failed":
                if transfer["state"] not in {"failed", "cancelled"}:
                    raise DeliveryReservationError("reservation_transfer_state_conflict")
                phase = "failed"
            else:
                phase = "reconcile_required"
            if (
                phase != "completed" and reservation.phase == "bound"
                and reservation.submit_attempt_count == 0
            ):
                raise DeliveryReservationError("reservation_submit_not_authorized")
            self.conn.execute(
                """INSERT INTO delivery_reservation_callback
                   (callback_id,reservation_id,transfer_job_id,outcome,recorded_at)
                   VALUES (?,?,?,?,?)""",
                (callback_id, reservation_id, transfer_job_id, outcome, stamp),
            )
            self.conn.execute(
                """UPDATE delivery_reservation
                   SET phase=?,last_error_code=?,updated_at=?,
                       lease_owner=CASE WHEN ?='completed' THEN NULL ELSE lease_owner END,
                       lease_until=CASE WHEN ?='completed' THEN NULL ELSE lease_until END WHERE id=?""",
                (
                    phase, transfer["failure_code"] if phase == "failed" else None,
                    stamp, phase, phase, reservation_id,
                ),
            )
            return self._decision(self.get(reservation_id))

    def record_preflight_failure(
        self, reservation_id: str, transfer_job_id: str,
        *, now: datetime | None = None,
    ) -> ReservationDecision:
        """Close a bound reservation when share preflight fails before any submit permit."""
        stamp = _stamp(now)
        with _transaction(self.conn):
            reservation = self.get(reservation_id)
            if reservation.transfer_job_id != transfer_job_id:
                raise DeliveryReservationError("reservation_transfer_conflict")
            if reservation.phase == "failed" and reservation.submit_attempt_count == 0:
                return self._decision(reservation)
            if reservation.phase != "bound" or reservation.submit_attempt_count != 0:
                raise DeliveryReservationError("reservation_submit_already_started")
            guard = self.conn.execute(
                "SELECT 1 FROM delivery_transfer_submit_guard WHERE transfer_job_id=?",
                (transfer_job_id,),
            ).fetchone()
            if guard is not None:
                raise DeliveryReservationError("reservation_submit_already_started")
            transfer = self.conn.execute(
                "SELECT * FROM transfer_job WHERE id=?", (transfer_job_id,),
            ).fetchone()
            if transfer is None:
                raise DeliveryReservationError("reservation_transfer_missing")
            if transfer["state"] not in {"failed", "cancelled"}:
                raise DeliveryReservationError("reservation_transfer_state_conflict")
            transfer_keys = set(transfer.keys())
            remote_facts = bool(
                transfer["provider_receive_id"]
                or self._json_values(transfer["provider_file_refs_json"])
                or self._json_values(transfer["discovered_files_json"])
                or self._submit_remote_identity(transfer["submit_result_json"])
                or (
                    "request_receipt_json" in transfer_keys
                    and transfer["request_receipt_json"]
                )
            )
            if remote_facts:
                raise DeliveryReservationError("reservation_remote_fact_present")
            self.conn.execute(
                """UPDATE delivery_reservation
                   SET phase='failed',last_error_code=?,updated_at=? WHERE id=?""",
                (transfer["failure_code"], stamp, reservation_id),
            )
            return self._decision(self.get(reservation_id))

    def cancel_claim(self, reservation_id: str, task_id: str,
                     *, now: datetime | None = None) -> ReservationDecision:
        stamp = _stamp(now)
        with _transaction(self.conn):
            reservation = self.get(reservation_id)
            reservation = self._cancel_claim_locked(reservation, task_id, stamp)
            return self._decision(reservation, task_id)

    def _submit_started(self, reservation: DeliveryReservation) -> bool:
        if reservation.submit_attempt_count > 0:
            return True
        if not reservation.transfer_job_id:
            return False
        transfer = self.conn.execute(
            "SELECT state FROM transfer_job WHERE id=?",
            (reservation.transfer_job_id,),
        ).fetchone()
        guard = self.conn.execute(
            "SELECT 1 FROM delivery_transfer_submit_guard WHERE transfer_job_id=?",
            (reservation.transfer_job_id,),
        ).fetchone()
        return guard is not None or bool(
            transfer and transfer["state"] in {"submitting", "transferring"}
        )

    def _cancel_claim_locked(
        self, reservation: DeliveryReservation, task_id: str, stamp: str,
    ) -> DeliveryReservation:
        if self._submit_started(reservation):
            raise DeliveryReservationError("reservation_task_cancel_unsafe")
        claim = self.conn.execute(
            """SELECT state,source_sha256 FROM delivery_reservation_claim
               WHERE reservation_id=? AND task_id=?""",
            (reservation.id, task_id),
        ).fetchone()
        if claim is None:
            raise DeliveryReservationError("reservation_claim_missing")
        if claim["state"] == "active":
            self.conn.execute(
                """UPDATE delivery_reservation_claim
                   SET state='cancelled',cancelled_at=?,updated_at=?
                   WHERE reservation_id=? AND task_id=?""",
                (stamp, stamp, reservation.id, task_id),
            )
        return self._repair_owner(self.get(reservation.id))

    def cancel_task_claim(
        self, task_id: str, *, now: datetime | None = None,
    ) -> ReservationDecision:
        """Atomically cancel one safe task and its reservation claim.

        The shared transfer and every other claim are immutable here.  This
        mirrors ``PipelineStore.cancel`` while keeping the claim, owner repair,
        task transition and audit event in one write transaction.
        """
        stamp = _stamp(now)
        with _transaction(self.conn):
            return self._cancel_task_claim_locked(task_id, stamp)

    def cancel_task_claim_in_transaction(
        self, task_id: str, *, now: datetime | None = None, detail: str | None = None,
    ) -> ReservationDecision:
        """Cancel through a caller-owned ``BEGIN IMMEDIATE`` transaction."""
        if not self.conn.in_transaction:
            raise RuntimeError("reservation_cancel_requires_transaction")
        return self._cancel_task_claim_locked(task_id, _stamp(now), detail=detail)

    def can_cancel_task_claim(self, task_id: str) -> bool:
        try:
            task, reservation, claim = self._task_reservation_claim(task_id)
        except DeliveryReservationError:
            return False
        if task["state"] == "cancelled":
            return claim["state"] == "cancelled"
        if not self._task_cancellation_base_safe(task, claim):
            return False
        return (not self._submit_started(reservation)) or (
            task["state"] == "failed"
            and self._confirmed_no_effect_failure(task, reservation)
        )

    def _task_reservation_claim(
        self, task_id: str,
    ) -> tuple[dict, DeliveryReservation, sqlite3.Row]:
        task_row = self.conn.execute(
            "SELECT * FROM pipeline_task WHERE id=?", (task_id,),
        ).fetchone()
        if task_row is None:
            raise DeliveryReservationError("reservation_task_missing")
        task = dict(task_row)
        reservation_id = str(task.get("delivery_reservation_id") or "").strip()
        if not reservation_id:
            raise DeliveryReservationError("reservation_task_claim_missing")
        reservation = self.get(reservation_id)
        claim = self.conn.execute(
            """SELECT state,source_sha256 FROM delivery_reservation_claim
               WHERE reservation_id=? AND task_id=?""",
            (reservation_id, task_id),
        ).fetchone()
        if claim is None:
            raise DeliveryReservationError("reservation_claim_missing")
        return task, reservation, claim

    @staticmethod
    def _task_cancellation_base_safe(task: dict, claim: sqlite3.Row) -> bool:
        return bool(
            task["state"] in {
                "pending_search", "waiting_resource", "awaiting_selection",
                "pending_transfer", "failed",
            }
            and task.get("completion_policy") == "asset_delivery_v1"
            and not task.get("delivery_hold_reason")
            and claim["state"] == "active"
        )

    def _cancel_task_claim_locked(
        self, task_id: str, stamp: str, *, detail: str | None = None,
    ) -> ReservationDecision:
        task, reservation, claim = self._task_reservation_claim(task_id)
        if task["state"] == "cancelled":
            if claim["state"] != "cancelled":
                raise DeliveryReservationError("reservation_cancel_state_conflict")
            return self._decision(reservation, task_id)
        if not self._task_cancellation_base_safe(task, claim):
            raise DeliveryReservationError("reservation_task_cancel_unsafe")
        if self._submit_started(reservation):
            if task["state"] != "failed" or not self._confirmed_no_effect_failure(
                task, reservation,
            ):
                raise DeliveryReservationError("reservation_task_cancel_unsafe")
            self.conn.execute(
                """UPDATE delivery_reservation_claim
                   SET state='cancelled',cancelled_at=?,updated_at=?
                   WHERE reservation_id=? AND task_id=? AND state='active'""",
                (stamp, stamp, reservation.id, task_id),
            )
            reservation = self._repair_owner(self.get(reservation.id))
        else:
            reservation = self._cancel_claim_locked(reservation, task_id, stamp)
        self.conn.execute(
            """UPDATE pipeline_task
               SET state='cancelled',failure_stage=NULL,failure_code=NULL,
                   failure_detail=NULL,retryable=0,lease_until=NULL,next_run_at=NULL,
                   updated_at=? WHERE id=?""",
            (stamp, task_id),
        )
        self.conn.execute(
            """INSERT INTO pipeline_event
               (id,task_id,subscription_id,stage,from_state,to_state,
                level,detail,created_at)
               VALUES (?,?,?,'cancel',?,'cancelled','info',?,?)""",
            (
                str(uuid4()), task_id, task["subscription_id"], task["state"],
                detail or ("用户取消了已确认未产生远端副作用的失败任务"
                if self._submit_started(reservation)
                else "用户取消了尚未执行的任务"),
                stamp,
            ),
        )
        return self._decision(reservation, task_id)

    def prepare_confirmed_no_effect_retry(
        self, task_id: str, *, now: datetime | None = None, commit: bool = True,
    ) -> ReservationDecision:
        """Rotate a consumed permit only after an explicit, proven rejection."""
        stamp = _stamp(now)
        if not commit and not self.conn.in_transaction:
            raise RuntimeError("delivery_reservation_requires_transaction")
        with _transaction(self.conn) if commit else nullcontext():
            task, reservation, claim = self._task_reservation_claim(task_id)
            if (
                task["state"] != "failed" or not bool(task.get("retryable"))
                or task.get("completion_policy") != "asset_delivery_v1"
                or task.get("delivery_hold_reason") or claim["state"] != "active"
            ):
                raise DeliveryReservationError("reservation_retry_unsafe")
            if (
                reservation.phase == "reserved"
                and reservation.transfer_job_id is None
                and reservation.submit_attempt_count == 0
            ):
                audit = self.conn.execute(
                    "SELECT last_error_code FROM delivery_reservation WHERE id=?",
                    (reservation.id,),
                ).fetchone()
                if (
                    reservation.attempt_generation > 1
                    and audit is not None
                    and audit["last_error_code"] == task.get("failure_code")
                ):
                    return self._decision(reservation, task_id)
                raise DeliveryReservationError("reservation_retry_unsafe")
            if not self._confirmed_no_effect_failure(task, reservation):
                raise DeliveryReservationError("reservation_retry_unsafe")
            from app.services.episode_identity.permit import task_identity_context
            if task_identity_context(self.conn, task_id) is not None:
                self.conn.execute(
                    "UPDATE episode_transfer_submission SET no_effect_at=? WHERE transfer_job_id=? AND no_effect_at IS NULL",
                    (stamp, reservation.transfer_job_id),
                )
            changed = self.conn.execute(
                """UPDATE delivery_reservation
                   SET phase='reserved',transfer_job_id=NULL,owner_task_id=?,
                       chosen_source_sha256=?,
                       attempt_generation=attempt_generation+1,submit_attempt_count=0,
                       submission_started_at=NULL,lease_owner=NULL,lease_until=NULL,
                       updated_at=?
                   WHERE id=? AND phase='failed'""",
                (task_id, claim["source_sha256"], stamp, reservation.id),
            )
            if changed.rowcount != 1:
                raise DeliveryReservationError("reservation_retry_conflict")
            return self._decision(self.get(reservation.id), task_id)

    def _confirmed_no_effect_failure(
        self, task: dict, reservation: DeliveryReservation,
    ) -> bool:
        transfer_id = reservation.transfer_job_id or task.get("transfer_job_id")
        if not transfer_id:
            return False
        transfer = self.conn.execute(
            "SELECT * FROM transfer_job WHERE id=?", (transfer_id,),
        ).fetchone()
        if transfer is None:
            return False
        transfer_columns = set(transfer.keys())
        failure_code = str(transfer["failure_code"] or "")
        failure_allowed = failure_code in _CONFIRMED_NO_EFFECT_FAILURES
        allowed_codes = _CONFIRMED_NO_EFFECT_FAILURES.get(failure_code)
        remote_facts = bool(
            transfer["provider_receive_id"]
            or self._json_values(transfer["provider_file_refs_json"])
            or self._json_values(transfer["discovered_files_json"])
            or self._submit_remote_identity(transfer["submit_result_json"])
        )
        return bool(
            reservation.phase in {"failed", "reserved"}
            and transfer["state"] in {"failed", "cancelled"}
            and failure_allowed
            and (
                allowed_codes is None
                or str(
                    transfer["provider_code"]
                    if "provider_code" in transfer_columns else ""
                ) in allowed_codes
            )
            and task.get("failure_code") == failure_code
            and not remote_facts
        )

    def status(self, reservation_id: str, task_id: str | None = None) -> ReservationDecision:
        """Return recovery guidance without expiring or mutating a lease."""
        return self._decision(self.get(reservation_id), task_id)

    def resolve_no_effect(
        self, reservation_id: str, transfer_job_id: str, evidence: ReconciliationEvidence,
        *, now: datetime | None = None,
    ) -> ResolutionDecision:
        """Audit a no-effect request; the first release keeps all cases in manual review."""
        stamp = _stamp(now)
        observed = _stamp(evidence.observed_at)
        if (
            not _SAFE_TOKEN.fullmatch(evidence.resolver) or "://" in evidence.resolver
            or not _SAFE_KIND.fullmatch(evidence.evidence_kind)
            or not _SAFE_TOKEN.fullmatch(evidence.evidence_ref)
            or "://" in evidence.evidence_ref
            or not _SAFE_KIND.fullmatch(evidence.failure_code)
        ):
            raise DeliveryReservationError("reservation_evidence_invalid")
        with _transaction(self.conn):
            reservation = self.get(reservation_id)
            if reservation.transfer_job_id != transfer_job_id:
                raise DeliveryReservationError("reservation_transfer_conflict")
            transfer = self.conn.execute(
                "SELECT * FROM transfer_job WHERE id=?", (transfer_job_id,),
            ).fetchone()
            if transfer is None:
                raise DeliveryReservationError("reservation_transfer_missing")
            remote_facts = bool(
                transfer["provider_receive_id"]
                or self._json_values(transfer["provider_file_refs_json"])
                or self._json_values(transfer["discovered_files_json"])
                or self._submit_remote_identity(transfer["submit_result_json"])
            )
            if transfer["state"] not in _TERMINAL_TRANSFER_STATES:
                reason = "transfer_not_terminal"
            elif transfer["state"] == "completed":
                reason = "transfer_completed_fact"
            elif remote_facts:
                reason = "remote_fact_present"
            elif not transfer["failure_code"] or transfer["failure_code"] != evidence.failure_code:
                reason = "failure_evidence_mismatch"
            else:
                # No failure code is allow-listed in B2.  A later integration
                # may promote specifically verified provider branches without
                # weakening this default.
                reason = "failure_code_not_proven_no_effect"
            resolution_id = str(uuid4())
            self.conn.execute(
                """INSERT INTO delivery_reservation_resolution
                   (id,reservation_id,transfer_job_id,resolver,evidence_kind,evidence_ref,
                    failure_code,observed_at,outcome,reason,created_at)
                   VALUES (?,?,?,?,?,?,?,?,'manual_review',?,?)""",
                (
                    resolution_id, reservation_id, transfer_job_id, evidence.resolver,
                    evidence.evidence_kind, evidence.evidence_ref, evidence.failure_code,
                    observed, reason, stamp,
                ),
            )
            return ResolutionDecision(
                resolution_id=resolution_id, reservation=reservation,
                outcome="manual_review", reason=reason,
            )

    @staticmethod
    def _json_values(raw: str | None) -> list:
        try:
            value = json.loads(raw or "null")
        except (TypeError, ValueError):
            return ["invalid"]
        return value if isinstance(value, list) else []

    @staticmethod
    def _submit_remote_identity(raw: str | None) -> bool:
        try:
            value = json.loads(raw or "null")
        except (TypeError, ValueError):
            return True
        result = value.get("result") if isinstance(value, dict) else None
        return bool(
            isinstance(result, dict)
            and (
                result.get("provider_receive_id") or result.get("providerReceiveId")
                or result.get("provider_file_refs") or result.get("providerFileRefs")
                or result.get("duplicate")
            )
        )

    def dump(self, reservation_id: str) -> dict:
        """Small test/integration view with no source URL or provider credentials."""
        reservation = self.get(reservation_id)
        return {
            "reservation": asdict(reservation),
            "claims": [dict(row) for row in self.conn.execute(
                """SELECT reservation_id,task_id,subscription_id,source_sha256,state,
                          joined_at,cancelled_at,updated_at
                   FROM delivery_reservation_claim WHERE reservation_id=?
                   ORDER BY joined_at,task_id""", (reservation_id,),
            )],
        }
