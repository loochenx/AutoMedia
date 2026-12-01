"""Independent, read-only presentation observation for delivered STRM assets."""

from __future__ import annotations

import json
import hashlib
import sqlite3
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from app.services.drivemby import DrivembyClient, DrivembyError
from app.services.drivemby_observation_config import binding_for
from app.services.drivemby_observer import DrivembyObserver, FileExpectation


class PresentationObservationError(RuntimeError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class PresentationContext:
    observation_id: str
    root_id: str
    root_path: str
    root_binding_version: int
    asset_version_id: str
    source_receipt_id: str
    receipt_binding_version: int
    task_id: str
    tmdb_id: int
    media_kind: str
    season: int
    episode: int
    ref: str
    strm_sha256: str
    verified_at: str

    @property
    def fingerprint(self) -> tuple[Any, ...]:
        return tuple(asdict(self).values())

    @property
    def fingerprint_sha256(self) -> str:
        return hashlib.sha256(
            json.dumps(
                asdict(self), ensure_ascii=False, sort_keys=True, separators=(",", ":")
            ).encode()
        ).hexdigest()

    def to_metadata(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_metadata(cls, value: Any) -> PresentationContext:
        if not isinstance(value, dict) or set(value) != set(cls.__dataclass_fields__):
            raise PresentationObservationError("presentation_job_context_invalid")
        try:
            result = cls(
                observation_id=str(value["observation_id"]),
                root_id=str(value["root_id"]),
                root_path=str(value["root_path"]),
                root_binding_version=int(value["root_binding_version"]),
                asset_version_id=str(value["asset_version_id"]),
                source_receipt_id=str(value["source_receipt_id"]),
                receipt_binding_version=int(value["receipt_binding_version"]),
                task_id=str(value["task_id"]),
                tmdb_id=int(value["tmdb_id"]),
                media_kind=str(value["media_kind"]),
                season=int(value["season"]),
                episode=int(value["episode"]),
                ref=str(value["ref"]),
                strm_sha256=str(value["strm_sha256"]),
                verified_at=str(value["verified_at"]),
            )
        except (KeyError, TypeError, ValueError):
            raise PresentationObservationError(
                "presentation_job_context_invalid"
            ) from None
        if (
            not result.observation_id
            or not result.root_id
            or not Path(result.root_path).is_absolute()
            or result.root_binding_version < 1
            or result.receipt_binding_version < 1
            or not result.asset_version_id
            or not result.source_receipt_id
            or not result.task_id
        ):
            raise PresentationObservationError("presentation_job_context_invalid")
        return result


@dataclass(frozen=True)
class PresentationOutcome:
    state: str
    reason: str
    observed_at: str
    retry_after: int | None = None


_AUTH_REASONS = frozenset(
    {
        "authentication_required",
        "connection_missing",
        "account_changed_or_missing",
        "http_401",
        "http_403",
    }
)
_BINDING_REASONS = frozenset(
    {
        "binding_changed",
        "invalid_nas_binding",
        "presentation_context_changed",
        "presentation_settings_changed",
        "active_size_root_changed",
        "active_size_binding_changed",
    }
)
_RETRY_REASONS = frozenset(
    {
        "catalog_size_pending",
        "active_size_evidence_pending",
        "active_size_evidence_expired",
        "active_size_evidence_changed",
        "file_entry_unavailable",
        "network_unavailable",
        "http_408",
        "http_500",
        "http_502",
        "http_503",
        "http_504",
    }
)


def _stamp(value: datetime | None = None) -> str:
    return (value or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()


def _config_value(config: Any, name: str, default: Any = None) -> Any:
    if isinstance(config, dict):
        return config.get(name, default)
    return getattr(config, name, default)


def _observation_config(config: Any) -> dict[str, Any]:
    candidate = _config_value(config, "drivembyObservation")
    return dict(candidate) if isinstance(candidate, dict) else {}


def settings_fingerprint(config: Any, credentials: dict[str, str]) -> str:
    """Return a non-secret identity for the settings used by one observation.

    The token itself is never persisted in job metadata.  Its digest is still
    enough to reject a result when the account connection rotates while the
    observer is waiting on remote or NAS reads.
    """

    observation = _observation_config(config)
    values = {
        "observation": observation,
        "userId": credentials.get("drivemby.user_id") or "",
        "connectionRevision": credentials.get("drivemby.connection_revision") or "",
        "accessTokenSha256": hashlib.sha256(
            (credentials.get("drivemby.access_token") or "").encode()
        ).hexdigest(),
    }
    return hashlib.sha256(
        json.dumps(
            values, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode()
    ).hexdigest()


def classify_result(status: str, reason: str, retry_after: int | None = None) -> PresentationOutcome:
    """Map adapter evidence to the durable public observation vocabulary."""

    stamp = _stamp()
    if status == "confirmed" and reason == "file_evidence_matches":
        return PresentationOutcome("indexed", reason, stamp)
    if reason in _AUTH_REASONS:
        return PresentationOutcome("reauth_required", reason, stamp)
    if reason in _BINDING_REASONS:
        return PresentationOutcome("binding_changed", reason, stamp)
    if reason == "http_429":
        return PresentationOutcome("pending", reason, stamp, max(30, retry_after or 60))
    if reason in _RETRY_REASONS or reason.startswith("active_size_evidence_"):
        delay = max(30, min(int(retry_after or 60), 3600))
        return PresentationOutcome("pending", reason, stamp, delay)
    # Unknown or contradictory evidence blocks. It must never become indexed
    # merely because a future adapter reason is not yet known here.
    return PresentationOutcome("manual_review", reason or "unrecognized_result", stamp)


class PresentationObservation:
    """Own durable observation facts; perform no provider or filesystem writes."""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def due(self, *, limit: int = 100) -> list[dict[str, Any]]:
        return [
            dict(row)
            for row in self.conn.execute(
                """SELECT o.* FROM presentation_observation o
                   LEFT JOIN job_run j ON j.id=o.job_id
                   WHERE o.state='pending'
                     AND (o.job_id IS NULL OR j.id IS NULL OR j.state='succeeded'
                          OR (j.state='cancelled' AND
                              o.last_error='presentation_configuration_changed'))
                   ORDER BY o.created_at,o.id LIMIT ?""",
                (max(1, min(int(limit), 1000)),),
            ).fetchall()
        ]

    def state(self, observation_id: str) -> dict[str, Any]:
        row = self.conn.execute(
            "SELECT * FROM presentation_observation WHERE id=?", (observation_id,)
        ).fetchone()
        if row is None:
            raise PresentationObservationError("presentation_observation_missing")
        return dict(row)

    def context(self, observation_id: str, *, require_pending: bool = True) -> PresentationContext:
        row = self.conn.execute(
            """SELECT o.id AS observation_id,o.root_id,o.asset_version_id,
                      o.source_receipt_id,o.state AS observation_state,
                      r.path,r.expected_sha256,r.binding_version AS receipt_binding_version,
                      r.root_id AS receipt_root_id,r.asset_id AS receipt_asset_id,
                      r.asset_version_id AS receipt_asset_version_id,
                      r.verified_at,r.task_id,r.completion_policy,
                      root.path AS root_path,root.binding_version AS root_binding_version,
                      asset.id AS asset_id,asset.root_id AS asset_root_id,
                      asset.current_version_id,
                      task.tmdb_id,task.media_kind,task.season,task.episode,
                      task.delivery_receipt_id,task.completion_policy AS task_policy
                 FROM presentation_observation o
                 JOIN asset_delivery_receipt r ON r.id=o.source_receipt_id
                 JOIN asset_root root ON root.id=o.root_id
                 JOIN asset_version version ON version.id=o.asset_version_id
                 JOIN media_asset asset ON asset.id=version.asset_id
                 JOIN pipeline_task task ON task.id=r.task_id
                WHERE o.id=?""",
            (observation_id,),
        ).fetchone()
        if row is None:
            raise PresentationObservationError("presentation_context_missing")
        value = dict(row)
        if require_pending and value["observation_state"] != "pending":
            raise PresentationObservationError("presentation_observation_not_pending")
        if (
            value["asset_version_id"] != value["current_version_id"]
            or value["asset_version_id"] != value["receipt_asset_version_id"]
            or value["root_id"] != value["receipt_root_id"]
            or value["root_id"] != value["asset_root_id"]
            or value["asset_id"] != value["receipt_asset_id"]
            or value["root_binding_version"] != value["receipt_binding_version"]
            or value["delivery_receipt_id"] != value["source_receipt_id"]
            or value["completion_policy"] != "asset_delivery_v1"
            or value["task_policy"] != "asset_delivery_v1"
        ):
            raise PresentationObservationError("presentation_context_changed")
        try:
            root = Path(value["root_path"])
            if not root.is_absolute():
                raise ValueError
            return PresentationContext(
                observation_id=str(value["observation_id"]),
                root_id=str(value["root_id"]),
                root_path=str(root),
                root_binding_version=int(value["root_binding_version"]),
                asset_version_id=str(value["asset_version_id"]),
                source_receipt_id=str(value["source_receipt_id"]),
                receipt_binding_version=int(value["receipt_binding_version"]),
                task_id=str(value["task_id"]),
                tmdb_id=int(value["tmdb_id"]),
                media_kind=str(value["media_kind"]),
                season=int(value["season"] or 0),
                episode=int(value["episode"] or 0),
                ref=str(value["path"]),
                strm_sha256=str(value["expected_sha256"]),
                verified_at=str(value["verified_at"]),
            )
        except (TypeError, ValueError):
            raise PresentationObservationError("presentation_context_invalid") from None

    def commit(
        self,
        context: PresentationContext,
        outcome: PresentationOutcome,
        *,
        job_id: str,
    ) -> None:
        if outcome.state not in {
            "pending",
            "indexed",
            "reauth_required",
            "binding_changed",
            "manual_review",
            "not_configured",
        }:
            raise PresentationObservationError("presentation_outcome_invalid")
        if self.conn.in_transaction:
            raise RuntimeError("presentation_commit_requires_transaction_boundary")
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            current = self.context(context.observation_id)
            if current.fingerprint != context.fingerprint:
                raise PresentationObservationError("presentation_context_changed")
            self._commit_locked(context, outcome, job_id=job_id)
            self.conn.commit()
        except BaseException:
            self.conn.rollback()
            raise

    def commit_invalidated(
        self,
        context: PresentationContext,
        *,
        job_id: str,
        reason: str = "presentation_context_changed",
    ) -> PresentationOutcome:
        """Record a frozen context becoming stale without accepting its result."""

        outcome = PresentationOutcome("binding_changed", reason, _stamp())
        if self.conn.in_transaction:
            raise RuntimeError("presentation_commit_requires_transaction_boundary")
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            anchor = self.conn.execute(
                """SELECT root_id,asset_version_id,source_receipt_id,state
                     FROM presentation_observation WHERE id=?""",
                (context.observation_id,),
            ).fetchone()
            if anchor is None or (
                anchor["root_id"] != context.root_id
                or anchor["asset_version_id"] != context.asset_version_id
                or anchor["source_receipt_id"] != context.source_receipt_id
                or anchor["state"] != "pending"
            ):
                raise PresentationObservationError("presentation_context_changed")
            self._commit_locked(context, outcome, job_id=job_id)
            self.conn.commit()
            return outcome
        except BaseException:
            self.conn.rollback()
            raise

    def _commit_locked(
        self,
        context: PresentationContext,
        outcome: PresentationOutcome,
        *,
        job_id: str,
    ) -> None:
        metadata_row = self.conn.execute(
            "SELECT metadata_json FROM job_run WHERE id=?", (job_id,)
        ).fetchone()
        if metadata_row is None:
            raise PresentationObservationError("presentation_job_missing")
        try:
            metadata = json.loads(metadata_row[0] or "{}")
        except (TypeError, ValueError):
            metadata = {}
        if not isinstance(metadata, dict):
            metadata = {}
        metadata.update(
            {
                "observationId": context.observation_id,
                "assetVersionId": context.asset_version_id,
                "presentationStatus": outcome.state,
                "presentationReason": outcome.reason,
                "presentationObservedAt": outcome.observed_at,
            }
        )
        changed = self.conn.execute(
                """UPDATE presentation_observation
                      SET state=?,job_id=?,metadata_json=?,result_json=?,
                          last_error=?,checked_at=?,updated_at=?
                    WHERE id=? AND state='pending' AND asset_version_id=?
                      AND source_receipt_id=?""",
                (
                    outcome.state,
                    job_id,
                    json.dumps(
                        {
                            "schema": 1,
                            "rootId": context.root_id,
                            "assetVersionId": context.asset_version_id,
                            "sourceReceiptId": context.source_receipt_id,
                        },
                        separators=(",", ":"),
                    ),
                    json.dumps(
                        {
                            "schema": 1,
                            "status": outcome.state,
                            "reason": outcome.reason,
                            "observedAt": outcome.observed_at,
                        },
                        separators=(",", ":"),
                    ),
                    None if outcome.state == "indexed" else outcome.reason,
                    outcome.observed_at,
                    outcome.observed_at,
                    context.observation_id,
                    context.asset_version_id,
                    context.source_receipt_id,
                ),
            )
        if changed.rowcount != 1:
            raise PresentationObservationError("presentation_context_changed")
        self.conn.execute(
            "UPDATE job_run SET metadata_json=?,updated_at=? WHERE id=?",
            (json.dumps(metadata, ensure_ascii=False), outcome.observed_at, job_id),
        )


async def observe_presentation(
    context: PresentationContext,
    config: Any,
    credentials: dict[str, str],
    *,
    current_settings: Callable[[], tuple[Any, dict[str, str]]],
    adapter_factory: Any = DrivembyObserver,
    client_factory: Any = DrivembyClient,
) -> PresentationOutcome:
    """Read Drivemby and the bound NAS; never follow the STRM redirect CDN."""

    observation = _observation_config(config)
    if observation.get("enabled") is not True:
        return PresentationOutcome("not_configured", "drivemby_not_configured", _stamp())
    try:
        binding = binding_for(observation)
    except (DrivembyError, KeyError, TypeError, ValueError):
        return PresentationOutcome("binding_changed", "invalid_nas_binding", _stamp())
    if str(binding.local_root) != context.root_path:
        return PresentationOutcome("binding_changed", "binding_changed", _stamp())
    token = credentials.get("drivemby.access_token")
    user_id = credentials.get("drivemby.user_id")
    if not token or not user_id:
        return PresentationOutcome("reauth_required", "connection_missing", _stamp())

    frozen_settings = settings_fingerprint(config, credentials)
    expected = FileExpectation(
        task_id=context.task_id,
        source_id=binding.source_id,
        tmdb_id=context.tmdb_id,
        kind=context.media_kind,
        season=context.season,
        episode=context.episode,
        ref=context.ref,
        sha256=context.strm_sha256,
        written_at=context.verified_at,
    )
    try:
        async with client_factory() as client:
            client.token, client.user_id = token, user_id
            result = await adapter_factory(client, binding).confirm(expected)
    except DrivembyError as exc:
        outcome = classify_result("pending", exc.code, exc.retry_after)
    else:
        outcome = classify_result(result.status, result.reason, result.retry_after)

    latest_config, latest_credentials = current_settings()
    if (
        not isinstance(latest_credentials, dict)
        or settings_fingerprint(latest_config, latest_credentials) != frozen_settings
    ):
        return PresentationOutcome("binding_changed", "presentation_settings_changed", _stamp())
    return outcome
