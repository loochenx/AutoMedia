"""Organize one task or a bounded batch without retaining the pipeline engine."""

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Dict

from app.application.organizer_evidence import (
    OrganizerEvidenceError,
    encode as encode_organizer_intent,
    final_result as organizer_final_result,
    validate_intent as validate_organizer_intent,
)
from app.application.pipeline_delivery_context import DeliveryContextError, FrozenDeliveryContext, FrozenDeliveryContextV2, output_task_projection
from app.contracts.episode_identity import EpisodeIdentityError
from app.contracts.episode_source import OriginalFileObservation
from app.file_work import filesystem_work
from app.application.transfer_recovery import verify_recovered_source
from app.domain import TaskState
from app.pipeline_store import PipelineStore, utcnow
from app.services.local_media import LocalMediaWrites
from app.services.organizer import AutoOrganizer, decision_lines
from app.services.pan115 import CloudFile, Pan115Client


logger = logging.getLogger("pipeline")
Task = dict[str, Any]


@dataclass(frozen=True, slots=True)
class OrganizeDependencies:
    store: PipelineStore
    config: Any
    organizer: AutoOrganizer
    delivery_context: Callable[[Task], FrozenDeliveryContext]
    require_cloud_path: Callable[[Task, str, str, TaskState], bool]
    drive: Callable[[str], tuple[Task, Pan115Client]]
    category: Callable[[Task], str]


class OrganizeStage:
    def __init__(self, dependencies: OrganizeDependencies):
        self.dependencies = dependencies
        self.store = dependencies.store
        self.config = dependencies.config
        self.organizer = dependencies.organizer

    # 一轮整理最多认领这么多条同目标目录的任务。每条要 2 次读（1 秒一次）加
    # 1 次改名（3 秒一次），批尾再加一次合并搬运和一次核对，25 条约 129 秒，
    # 对 acquire_next 的 180 秒租约还留着余量，也不至于让一个整季包把 worker
    # 独占十几分钟。
    ORGANIZE_BATCH_LIMIT = 25

    def _identity_file(self,task: Task,context: FrozenDeliveryContext) -> OriginalFileObservation | None:
        if not isinstance(context,FrozenDeliveryContextV2):
            return None
        from app.services.episode_identity.execution_files import validated_output_task
        from app.services.episode_identity.files import assert_task_file_evidence
        if self.store.conn.in_transaction:
            raise RuntimeError('organize_identity_requires_idle_connection')
        self.store.conn.execute('BEGIN')
        try:
            validated_output_task(self.store.conn,task)
            return assert_task_file_evidence(self.store.conn,task['id'])
        finally:
            self.store.conn.rollback()

    async def _verify_identity_source(self,task: Task,context: FrozenDeliveryContext,client: Any) -> None:
        if not isinstance(context,FrozenDeliveryContextV2):
            return
        from app.services.episode_identity.execution_files import validated_output_task
        from app.services.episode_identity.files import assert_same_received_content,assert_task_file_evidence
        def read(own,stop):
            own.execute('BEGIN')
            try:
                validated_output_task(own,task)
                value=assert_task_file_evidence(own,task['id'])
                if stop.is_set():raise InterruptedError('organize_identity_cancelled')
                return value
            finally:own.rollback()
        original=await filesystem_work(self.store.conn,lambda:None,read)
        if task.get('organizer_intent_json'):
            return # The recoverable organizer journal validates the current location.
        if task['cloud_path']!=str(PurePosixPath(context.transfer_target_dir)/original.original_relative_path):
            raise EpisodeIdentityError('original_file_selection_changed')
        listed=await client.list(str(PurePosixPath(task['cloud_path']).parent),strict=True,fresh=True,max_items=10001)
        if len(listed)>10000:
            raise EpisodeIdentityError('original_file_limit')
        found=[file for file in listed if file.id==original.file_id and not file.is_directory]
        if len(found)!=1 or found[0].path!=task['cloud_path'] or found[0].pickcode!=task['pickcode']:
            raise EpisodeIdentityError('original_file_content_changed')
        assert_same_received_content(original,{'id':found[0].id,'size':found[0].size,'sha1':getattr(found[0],'sha1',None)})

    async def run(self, task: Dict[str, Any]) -> None:
        if self.dependencies.delivery_context(task) is None:
            raise DeliveryContextError("delivery_context_invalid")
        if not self.dependencies.require_cloud_path(
            task, "targetDir", "organize", TaskState.PENDING_ORGANIZE
        ):
            return
        _, client = self.dependencies.drive(task["cloud_drive_id"])
        result = await self.organize_one(task, client, defer_move=False)
        self.finish_organize(task, result)

    async def organize_one(
        self, task: Dict[str, Any], client: Any, *, defer_move: bool
    ) -> Dict[str, Any]:
        context = self.dependencies.delivery_context(task)
        await self._verify_identity_source(task,context,client)
        await verify_recovered_source(self.store.conn, task, client)
        task = self.store.transition(
            task["id"], TaskState.ORGANIZING, "organize", "开始整理本任务文件"
        )
        side_effect_fence = None
        source_value = task.get("transferred_cloud_file_id") or task.get("cloud_file_id")
        if not isinstance(source_value, str) or not source_value:
            raise DeliveryContextError("delivery_transfer_file_unconfirmed")
        source_id: str = source_value
        if task.get("transferred_cloud_file_id") is None:
            task = self.store.set_fields(task["id"], transferred_cloud_file_id=source_id)
        elif task["transferred_cloud_file_id"] != task.get("cloud_file_id"):
            raise DeliveryContextError("delivery_organizer_source_changed")

        def assert_active() -> None:
            current = self.store.get_task(task["id"])
            if (
                current["state"] != TaskState.ORGANIZING.value
                or current.get("delivery_hold_reason")
                or current.get("transferred_cloud_file_id") != source_id
                or (current.get("cloud_file_id") != source_id)
            ):
                raise DeliveryContextError("delivery_task_inactive")
            if self.dependencies.delivery_context(current) != context:
                raise DeliveryContextError("delivery_context_changed")
            self._identity_file(current,context)

        side_effect_fence = assert_active
        subscription = json.loads(context.naming_json)
        source = CloudFile(
            task["cloud_file_id"],
            Path(task["cloud_path"]).name,
            task["cloud_path"],
            0,
            False,
            pickcode=task.get("pickcode"),
        )
        category = self.dependencies.category(subscription)
        organizer_options: Dict[str, Any] = {
            "metadata": {
                "title": subscription.get("title"),
                "release_date": subscription.get("release_date"),
                "first_air_date": subscription.get("first_air_date"),
                "tmdb_id": subscription.get("tmdb_id"),
            },
            "rule": self.config.organizeDedupeRule,
            "defer_move": defer_move,
        }
        if side_effect_fence is not None:
            organizer_options["side_effect_fence"] = side_effect_fence
            prepared_raw = task.get("organizer_intent_json")
            if prepared_raw is not None:
                try:
                    prepared = validate_organizer_intent(
                        json.loads(prepared_raw),
                        transfer_job_id=task["transfer_job_id"],
                        source_id=source_id,
                        source_path=task["cloud_path"],
                        source_pickcode=task["pickcode"],
                        rule=self.config.organizeDedupeRule,
                    )
                except (json.JSONDecodeError, OrganizerEvidenceError, TypeError, KeyError):
                    raise DeliveryContextError("delivery_organizer_intent_invalid") from None
                self._identity_intent(task,context,prepared)
                organizer_options["prepared_intent"] = prepared
            else:

                def prepare_intent(value: Dict[str, Any]) -> Dict[str, Any]:
                    assert_active()
                    candidate = {**value, "transferJobId": task["transfer_job_id"]}
                    try:
                        validated = validate_organizer_intent(
                            candidate,
                            transfer_job_id=task["transfer_job_id"],
                            source_id=source_id,
                            source_path=task["cloud_path"],
                            source_pickcode=task["pickcode"],
                            rule=self.config.organizeDedupeRule,
                        )
                    except (OrganizerEvidenceError, TypeError, KeyError):
                        raise DeliveryContextError("delivery_organizer_intent_invalid") from None
                    self._identity_intent(task,context,validated)
                    self.store.set_fields(
                        task["id"], organizer_intent_json=encode_organizer_intent(validated)
                    )
                    assert_active()
                    return validated

                organizer_options["prepare_intent"] = prepare_intent
        result = await self.organizer.organize_task_file(
            client, source, output_task_projection(task,context), category, context.cloud_root, **organizer_options
        )
        move = result.get("pendingMove")
        if move:
            self.store.set_fields(task["id"], cloud_path=move["currentPath"])
        return result

    def _identity_intent(self,task: Task,context: FrozenDeliveryContext,intent: Task) -> None:
        original=self._identity_file(task,context)
        if original is None:
            return
        if (intent['source']['id']!=original.file_id
                or original.size is not None and intent['source']['size']!=original.size):
            raise EpisodeIdentityError('original_file_content_changed')
        if intent['keptExisting'] or intent['deletions']:
            # The inventory reuse boundary must supply current root/version/
            # digest evidence before these decisions can become provider writes.
            raise EpisodeIdentityError('identity_library_asset_unconfirmed')

    def finish_organize(self, task: Dict[str, Any], result: Dict[str, Any]) -> None:
        task = self.store.get_task(task["id"])
        removed = list(result.get("removed") or [])
        payload: Dict[str, Any] = {"cloud_path": result["cloudPath"], "attempt_count": 0}
        if result.get("cloudFileId"):
            payload["cloud_file_id"] = result["cloudFileId"]
        if result.get("pickcode"):
            payload["pickcode"] = result["pickcode"]
        self.dependencies.delivery_context(task)
        if task["state"] != TaskState.ORGANIZING.value or task.get("delivery_hold_reason"):
            raise DeliveryContextError("delivery_task_inactive")
        try:
            intent = validate_organizer_intent(
                json.loads(task["organizer_intent_json"]),
                transfer_job_id=task["transfer_job_id"],
                source_id=task["transferred_cloud_file_id"],
                source_path=task["cloud_path"],
                source_pickcode=task["pickcode"],
                rule=self.config.organizeDedupeRule,
            )
        except (json.JSONDecodeError, OrganizerEvidenceError, TypeError, KeyError):
            raise DeliveryContextError("delivery_organizer_intent_invalid") from None
        expected = organizer_final_result(intent)
        if result != expected:
            raise DeliveryContextError("delivery_organizer_result_changed")
        proof = expected.get("organizerProof")
        if proof is not None:
            payload["organizer_proof_json"] = encode_organizer_intent(
                {**proof, "transferJobId": task["transfer_job_id"]}
            )
        elif task.get("organizer_proof_json") is not None:
            raise DeliveryContextError("delivery_organizer_proof_stale")
        payload["organizer_intent_json"] = None
        if removed:
            LocalMediaWrites(self.store.conn, self.config).remove_replaced(
                self.config.localMediaRoot, self.config.targetDir, removed
            )
        basis = "画质" if self.config.organizeDedupeRule == "quality" else "体积"
        if result.get("keptExisting"):
            headline = f"媒体库已有同集的{basis}不低于本次文件，已保留原文件、删除本次转存件"
        elif removed:
            headline = f"本次文件{basis}更好，已替换媒体库中的同集文件（{len(removed)} 个）"
        else:
            headline = "115 文件已按标准目录整理"
        message = "\n".join([headline, *decision_lines(result.get("decision"))])
        self.store.transition(
            task["id"], TaskState.PENDING_STRM, "organize", message, payload, utcnow()
        )
