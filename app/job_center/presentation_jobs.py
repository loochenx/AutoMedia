"""Durable jobs for read-only presentation observation."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from app.application.presentation_observation import (
    PresentationContext,
    PresentationObservation,
    PresentationObservationError,
    PresentationOutcome,
    observe_presentation,
    settings_fingerprint,
)
from app.config import CredentialStore
from app.pipeline_store import iso, parse_iso, utcnow
from app.services.drivemby import DrivembyClient
from app.services.drivemby_observer import DrivembyObserver

from .capabilities import JobExecution

from .constants import _JobDeferred, _json


class PresentationJobs:
    def __init__(
        self,
        execution: JobExecution,
        *,
        config_getter: Callable[[], Any] | None = None,
        credentials_getter: Callable[[], dict[str, str]] | None = None,
        adapter_factory: Any = DrivembyObserver,
        client_factory: Any = DrivembyClient,
    ):
        self.execution = execution
        self.observations = PresentationObservation(execution.conn)
        self.config_getter = config_getter or execution.config
        self.credentials_getter = credentials_getter or CredentialStore.load
        self.adapter_factory = adapter_factory
        self.client_factory = client_factory
        self._observe_lock = asyncio.Lock()

    def enqueue(self, observation_id: str, source: str = "system") -> dict[str, Any]:
        observation = self.observations.state(observation_id)
        if observation["state"] != "pending":
            raise ValueError("当前展示观察不需要执行")
        context = self.observations.context(observation_id)
        # The periodic scheduler remains database-only.  Manual submissions
        # can freeze settings at enqueue; scheduled work freezes them durably
        # at the first execution checkpoint, before any adapter read.
        frozen_settings: str | None = None
        if source != "scheduled":
            credentials = self.credentials_getter()
            if not isinstance(credentials, dict):
                raise PresentationObservationError("presentation_credentials_invalid")
            frozen_settings = settings_fingerprint(self.config_getter(), credentials)
        result = self.execution.jobs.enqueue(
            module="sync",
            kind="presentation_observe",
            title="识别媒体展示状态",
            source=source,
            target_type="presentation_observation",
            target_id=observation_id,
            mode=str(observation["asset_version_id"]),
            priority=45,
            metadata={
                "observationId": observation_id,
                "assetVersionId": observation["asset_version_id"],
                "presentationContext": context.to_metadata(),
                "contextFingerprint": context.fingerprint_sha256,
                "settingsFingerprint": frozen_settings,
            },
            progress_total=1,
            progress_unit="资产",
            indeterminate=True,
        )
        with self.execution.conn:
            changed = self.execution.conn.execute(
                """UPDATE presentation_observation SET job_id=?,updated_at=?
                    WHERE id=? AND state='pending' AND asset_version_id=?
                      AND (job_id IS NULL OR job_id=? OR NOT EXISTS (
                          SELECT 1 FROM job_run previous
                           WHERE previous.id=presentation_observation.job_id
                             AND previous.state IN
                                 ('queued','running','waiting_user','waiting_retry')
                      ))""",
                (
                    result["job"]["id"],
                    iso(),
                    observation_id,
                    observation["asset_version_id"],
                    result["job"]["id"],
                ),
            )
        if changed.rowcount != 1:
            # The job has no external side effect and remains auditable.  A
            # later compaction can retire it; it must not observe a new version.
            if not result["deduplicated"]:
                self.execution.jobs.finish(
                    result["job"]["id"],
                    "cancelled",
                    "展示观察已由另一任务接管",
                    failure_code="presentation_enqueue_conflict",
                )
            raise PresentationObservationError("presentation_enqueue_conflict")
        return result

    def enqueue_due(self, *, limit: int = 100) -> int:
        """Database-only scheduler entry point; no filesystem or HTTP reads."""

        queued = 0
        for observation in self.observations.due(limit=limit):
            try:
                result = self.enqueue(observation["id"], "scheduled")
            except PresentationObservationError as exc:
                if exc.code not in {'presentation_context_changed', 'presentation_context_missing'}:
                    raise
                with self.execution.conn:
                    self.execution.conn.execute("""UPDATE presentation_observation
                        SET state='binding_changed',last_error=?,checked_at=?,updated_at=?
                        WHERE id=? AND state='pending' AND NOT EXISTS (
                            SELECT 1 FROM job_run j WHERE j.id=presentation_observation.job_id
                            AND j.state IN ('queued','running','waiting_user','waiting_resource','waiting_retry'))""",
                        (exc.code, iso(), iso(), observation['id']))
                continue
            queued += int(not result["deduplicated"])
        return queued

    def configuration_changed(self) -> int:
        """Callback for settings publication; re-evaluate explicit config blocks."""

        rows = self.execution.conn.execute(
            """SELECT o.id,o.state,o.job_id,j.state AS job_state
                 FROM presentation_observation o
                 LEFT JOIN job_run j ON j.id=o.job_id
                WHERE o.state IN
                  ('pending','not_configured','reauth_required','binding_changed')"""
        ).fetchall()
        active_pending_ids: list[str] = []
        for row in rows:
            if row["state"] != "pending" or not row["job_id"]:
                continue
            if row["job_state"] in {"queued", "waiting_retry", "waiting_user"}:
                active_pending_ids.append(str(row["id"]))
                self.execution.jobs.finish(
                    row["job_id"],
                    "cancelled",
                    "展示识别配置已变化，改用新配置重新排队",
                    failure_code="presentation_configuration_changed",
                )
            elif row["job_state"] == "running":
                active_pending_ids.append(str(row["id"]))
                self.execution.jobs.request_cancel(row["job_id"])
        with self.execution.conn:
            blocked = self.execution.conn.execute(
                """UPDATE presentation_observation
                      SET state='pending',job_id=NULL,last_error=NULL,updated_at=?
                    WHERE state IN ('not_configured','reauth_required','binding_changed')""",
                (iso(),),
            ).rowcount
            pending = 0
            for observation_id in active_pending_ids:
                pending += self.execution.conn.execute(
                    """UPDATE presentation_observation
                          SET last_error='presentation_configuration_changed',updated_at=?
                        WHERE id=? AND state='pending'""",
                    (iso(), observation_id),
                ).rowcount
        changed = int(blocked) + int(pending)
        self.enqueue_due(limit=max(100, changed))
        return changed

    def retry(self, observation_id: str) -> dict[str, Any]:
        """Explicit callback for an operator-reviewed, still-current asset version."""

        with self.execution.conn:
            changed = self.execution.conn.execute(
                """UPDATE presentation_observation
                      SET state='pending',job_id=NULL,last_error=NULL,updated_at=?
                    WHERE id=? AND (
                      state IN
                        ('manual_review','not_configured','reauth_required','binding_changed')
                      OR (state='pending' AND EXISTS (
                          SELECT 1 FROM job_run terminal
                           WHERE terminal.id=presentation_observation.job_id
                             AND terminal.state IN ('failed','cancelled','succeeded')
                      )))""",
                (iso(), observation_id),
            )
        if changed.rowcount != 1:
            raise ValueError("当前展示观察不可重试")
        return self.enqueue(observation_id, "manual")

    async def execute(self, job: dict[str, Any]) -> None:
        # Both sync workers use the same handler and cooldown. Only a single
        # observation can probe after the deadline, including after a restart.
        async with self._observe_lock:
            await self._execute(job)

    def _defer_rate_limited(self, job_id: str, retry_at: datetime, *, observed: bool) -> None:
        self.execution.jobs.finish(
            job_id, "waiting_retry", "Drivemby 限流，等待共用冷却期结束",
            failure_code="http_429" if observed else "drivemby_rate_limit_cooldown",
            failure_detail="Drivemby 请求受限，展示识别将在冷却后继续。",
            next_run_at=iso(retry_at),
        )
        raise _JobDeferred()

    def _record_rate_limit(self, retry_after: int | None, previous_limits: int) -> datetime:
        count = min(previous_limits + 1, 7)
        now = utcnow()
        delay = max(min(60 * 2 ** (count - 1), 3600), retry_after or 0)
        maximum = (datetime.max.replace(tzinfo=timezone.utc) - now).days * 86400
        retry_at = now + timedelta(seconds=min(delay, maximum))
        with self.execution.conn:
            self.execution.conn.execute(
                """INSERT INTO presentation_rate_limit(id,retry_at,consecutive_limits) VALUES (1,?,?)
                   ON CONFLICT(id) DO UPDATE SET retry_at=excluded.retry_at,
                     consecutive_limits=excluded.consecutive_limits""",
                (iso(retry_at), count),
            )
        return retry_at

    async def _execute(self, job: dict[str, Any]) -> None:
        metadata = _json(job.get("metadata_json"))
        observation_id = metadata.get("observationId")
        asset_version_id = metadata.get("assetVersionId")
        if not isinstance(observation_id, str) or not isinstance(asset_version_id, str):
            raise PresentationObservationError("presentation_job_context_invalid")

        existing = self.observations.state(observation_id)
        if existing["asset_version_id"] != asset_version_id:
            raise PresentationObservationError("presentation_asset_version_changed")
        if existing["state"] != "pending":
            # Restart after the durable observation commit: finish the recovered
            # job without repeating Drivemby or NAS reads.
            return

        frozen = PresentationContext.from_metadata(metadata.get("presentationContext"))
        if (
            frozen.observation_id != observation_id
            or frozen.asset_version_id != asset_version_id
            or metadata.get("contextFingerprint") != frozen.fingerprint_sha256
        ):
            raise PresentationObservationError("presentation_job_context_invalid")
        try:
            context = self.observations.context(observation_id)
        except PresentationObservationError as exc:
            if exc.code not in {"presentation_context_changed", "presentation_context_missing"}:
                raise
            self.observations.commit_invalidated(frozen, job_id=job["id"])
            self.execution.jobs.progress(
                job["id"], "presentation_observed", "展示绑定已变化", 1, 1,
                indeterminate=False,
            )
            return
        if context.fingerprint != frozen.fingerprint:
            self.observations.commit_invalidated(frozen, job_id=job["id"])
            self.execution.jobs.progress(
                job["id"], "presentation_observed", "展示绑定已变化", 1, 1,
                indeterminate=False,
            )
            return
        self.execution.checkpoint(job["id"])
        config = self.config_getter()
        credentials = self.credentials_getter()
        if not isinstance(credentials, dict):
            raise PresentationObservationError("presentation_credentials_invalid")
        current_settings_fingerprint = settings_fingerprint(config, credentials)
        frozen_settings_fingerprint = metadata.get("settingsFingerprint")
        if frozen_settings_fingerprint is None:
            metadata["settingsFingerprint"] = current_settings_fingerprint
            self.execution.jobs.update_metadata(job["id"], metadata)
            frozen_settings_fingerprint = current_settings_fingerprint
        if frozen_settings_fingerprint != current_settings_fingerprint:
            self.observations.commit(
                context,
                PresentationOutcome(
                    "binding_changed", "presentation_settings_changed", iso()
                ),
                job_id=job["id"],
            )
            self.execution.jobs.progress(
                job["id"], "presentation_observed", "展示连接配置已变化", 1, 1,
                indeterminate=False,
            )
            return
        throttle = self.execution.conn.execute(
            "SELECT retry_at,consecutive_limits FROM presentation_rate_limit WHERE id=1"
        ).fetchone()
        observation_config = (
            config.get("drivembyObservation") if isinstance(config, dict) else getattr(config, "drivembyObservation", None)
        )
        if throttle and isinstance(observation_config, dict) and observation_config.get("enabled") is True:
            retry_at = parse_iso(throttle["retry_at"])
            if retry_at and retry_at > utcnow():
                self._defer_rate_limited(job["id"], retry_at, observed=False)
        outcome = await observe_presentation(
            context,
            config,
            credentials,
            current_settings=lambda: (self.config_getter(), self.credentials_getter()),
            adapter_factory=self.adapter_factory,
            client_factory=self.client_factory,
        )
        limited_until = None
        if outcome.reason == "http_429":
            # The provider response is a shared fact even if this particular
            # job was cancelled while its read was in flight.
            limited_until = self._record_rate_limit(outcome.retry_after, throttle["consecutive_limits"] if throttle else 0)
        self.execution.checkpoint(job["id"])
        # Re-read all receipt/root/version facts after the awaited network and
        # NAS HEAD sequence. commit() repeats the same check under BEGIN IMMEDIATE.
        try:
            current = self.observations.context(observation_id)
        except PresentationObservationError as exc:
            if exc.code not in {"presentation_context_changed", "presentation_context_missing"}:
                raise
            outcome = self.observations.commit_invalidated(context, job_id=job["id"])
        else:
            if current.fingerprint != context.fingerprint:
                outcome = self.observations.commit_invalidated(context, job_id=job["id"])
            else:
                self.observations.commit(context, outcome, job_id=job["id"])
        if outcome.state == "pending":
            if limited_until is not None:
                self._defer_rate_limited(job["id"], limited_until, observed=True)
            delay = max(30, min(int(outcome.retry_after or 60), 3600))
            self.execution.jobs.finish(
                job["id"],
                "waiting_retry",
                "展示识别证据尚未就绪，稍后继续只读核验",
                failure_code=outcome.reason,
                next_run_at=iso(utcnow() + timedelta(seconds=delay)),
            )
            raise _JobDeferred()
        if throttle and outcome.state == "indexed":
            with self.execution.conn:
                self.execution.conn.execute("DELETE FROM presentation_rate_limit WHERE id=1")
        self.execution.jobs.progress(
            job["id"],
            "presentation_observed",
            "已记录展示识别结果",
            1,
            1,
            indeterminate=False,
        )
