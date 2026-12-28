from typing import Annotated, Any, List, Optional
from uuid import UUID
from dataclasses import asdict
from contextlib import contextmanager

from fastapi import APIRouter, Header, HTTPException, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, UUID4

from app.api_utils import redacted_http_error, to_camel
from app.application.pipeline_delivery_context import frozen_episode_output
from app.application.transfer_recovery import PRIOR_ACQUISITION
from app.application.transfer_evidence import FileReviewNotSubmitted
from app.contracts.api_console import (
    AsyncJobAccepted,
    CandidateCheckResult,
    CandidateRefreshResult,
    TaskActionResult,
    TaskCandidateItem,
)
from app.contracts.api_responses import (
    ExactPriorFilePreflight, FileReviewConflict, FileReviewOperation, FileReviewRejection, TaskResponse, TransferFilePage,
)
from app.services.pan115 import Pan115DirectoryError
from app.services.pan115_guard import (
    Pan115CircuitOpenError, Pan115CredentialError, Pan115PermanentError,
    Pan115RiskError, Pan115TransientError,
)


ReviewRequest = Annotated[UUID4 | None, Header(alias="X-AutoMedia-Review-Request")]


def _file_review_rejected(task_id: str, operation: FileReviewOperation, request_id: UUID | None,
                          exc: FileReviewNotSubmitted) -> JSONResponse:
    error = redacted_http_error(409, exc)
    proof = FileReviewRejection(outcome="not_submitted", taskId=task_id, operation=operation,
                                requestId=str(request_id)) if request_id else None
    body = FileReviewConflict(detail=str(error.detail), reviewRejection=proof)
    return JSONResponse(status_code=409, content=body.model_dump(exclude_none=True), headers={"Cache-Control": "no-store"})


class SelectCandidate(BaseModel):
    candidateId: str
    force: bool = False
    confirmReviewedNumbering: bool = False
    expectedDecisionAt: str | None = Field(default=None, min_length=1, max_length=128)


class ConfirmTransferFile(BaseModel):
    fileId: str
    taskVersion: str | None = None
    transferVersion: str | None = None


class ConfirmPriorFile(BaseModel):
    operationId: str = Field(min_length=8, max_length=100, pattern=r"^[A-Za-z0-9_-]+$")
    reuseToken: str = Field(pattern=r"^[0-9a-f]{64}$")


class AdoptExistingFile(BaseModel):
    fileId: str
    taskVersion: str
    transferVersion: str
    assetId: str
    assetVersionId: str


class ReplaceTransferSource(BaseModel):
    confirmedPackResourceId: str | None = Field(default=None, min_length=1, max_length=128)
    reuseOnly: bool = False
    taskVersion: str
    transferVersion: str


class RecheckTransferFiles(BaseModel):
    taskVersion: str
    transferVersion: str


class BatchTaskCommand(BaseModel):
    taskIds: List[str]


@contextmanager
def _transfer_file_errors():
    try:
        yield
    except KeyError:
        raise HTTPException(404, "任务不存在") from None
    except ValueError as exc:
        raise redacted_http_error(409, exc) from None
    except Pan115CircuitOpenError as exc:
        raise HTTPException(503, "115 请求保护中，请稍后重试",
                            headers={"Retry-After": str(exc.retry_after)}) from None
    except Pan115CredentialError:
        raise HTTPException(409, "115 登录已失效，请在配置中心重新登录") from None
    except (Pan115DirectoryError, Pan115PermanentError):
        raise HTTPException(409, "无法核对原目录，请检查云盘目录与权限") from None
    except (Pan115RiskError, Pan115TransientError):
        raise HTTPException(503, "115 暂时无法核对原目录，请稍后重试") from None


def create_router(services: Any) -> APIRouter:
    router = APIRouter()

    @router.get("/tasks", response_model=list[TaskResponse], response_model_exclude_unset=True)
    async def tasks(state: Optional[str] = None, subscriptionId: Optional[str] = None, failureStage: Optional[str] = None, limit: int = 200):
        return to_camel(services.api_pipeline.store.list_tasks(state, subscriptionId, limit, failureStage))

    @router.get("/tasks/{task_id}", response_model=TaskResponse, response_model_exclude_unset=True)
    async def task_detail(task_id: str):
        try: task = services.api_pipeline.store.get_task(task_id)
        except KeyError: raise HTTPException(404, "任务不存在") from None
        item = to_camel(task)
        if (output := frozen_episode_output(task)) is not None:
            item["episodeOutput"] = output
        return {**item, "events": to_camel(services.api_pipeline.store.events(task_id)), "candidates": to_camel(services.api_pipeline.store.candidates(task_id))}

    @router.post("/tasks/{task_id}/retry", response_model=TaskActionResult, response_model_exclude_unset=True)
    async def retry_task(task_id: str):
        try:
            task = to_camel(services.api_pipeline.retry_task(task_id))
            return {**task, "jobId": f"media:{task_id}"}
        except KeyError: raise HTTPException(404, "任务不存在") from None
        except ValueError as exc: raise redacted_http_error(409, exc) from None

    @router.post("/tasks/batch-retry", response_model=AsyncJobAccepted, response_model_exclude_unset=True)
    async def batch_retry(payload: BatchTaskCommand, response: Response):
        response.status_code = 202
        return services.api_jobs.enqueue_batch_retry(payload.taskIds, "manual")

    @router.post("/tasks/{task_id}/cancel", response_model=TaskResponse, response_model_exclude_unset=True)
    async def cancel_task(task_id: str):
        try: return to_camel(services.api_pipeline.store.cancel(task_id))
        except KeyError: raise HTTPException(404, "任务不存在") from None
        except ValueError as exc: raise redacted_http_error(409, exc) from None

    @router.get("/tasks/{task_id}/candidates", response_model=list[TaskCandidateItem], response_model_exclude_unset=True)
    async def candidates(task_id: str):
        return to_camel(services.api_pipeline.store.candidates(task_id))

    @router.post("/tasks/{task_id}/candidates/refresh", response_model=CandidateRefreshResult, response_model_exclude_unset=True)
    async def refresh_candidates(task_id: str):
        try:
            return to_camel(services.api_pipeline.refresh_task_candidates(task_id))
        except KeyError:
            raise HTTPException(404, "任务不存在") from None
        except ValueError as exc:
            raise redacted_http_error(409, exc) from None

    @router.post("/tasks/{task_id}/candidates/check", response_model=CandidateCheckResult, response_model_exclude_unset=True)
    async def check_candidates(task_id: str):
        try:
            services.api_pipeline.store.get_task(task_id)
        except KeyError:
            raise HTTPException(404, "任务不存在") from None
        candidates = services.api_pipeline.store.candidates(task_id, internal=True)[:100]
        if not candidates:
            return {"checked": 0, "candidates": []}
        share_candidates = [item for item in candidates if item.get("transfer_type") == "share"]
        skipped = [item for item in candidates if item.get("transfer_type") in {"ed2k", "magnet"}]
        if not share_candidates:
            return {
                "checked": 0,
                "skipped": len(skipped),
                "skippedTransferTypes": sorted({item.get("transfer_type") for item in skipped}),
                "candidates": to_camel(services.api_pipeline.store.candidates(task_id)),
            }
        try:
            await services.api_pipeline.check_links(share_candidates)
        except Exception as exc:
            raise HTTPException(502, "盘搜链接检测暂时不可用") from exc
        return {
            "checked": len(share_candidates),
            "skipped": len(skipped),
            "skippedTransferTypes": sorted({item.get("transfer_type") for item in skipped}),
            "candidates": to_camel(services.api_pipeline.store.candidates(task_id)),
        }

    @router.get("/tasks/{task_id}/prior-file-preflight", response_model=ExactPriorFilePreflight)
    async def exact_prior_file_preflight(task_id: str):
        """单文件复用的本地预检；不访问 115、不发放入库授权、不回退目录扫描。"""
        with _transfer_file_errors():
            return services.api_pipeline.transfer_recovery.exact_prior_file_preflight(task_id)

    @router.get("/tasks/{task_id}/transfer-files", response_model=TransferFilePage, response_model_exclude_unset=True)
    async def transfer_files(task_id: str, verify: bool = False):
        """本次转存回来的视频文件，供人指认哪一个是这一集。"""
        with _transfer_file_errors():
            recovery = services.api_pipeline.transfer_recovery
            conn = recovery.conn
            own_snapshot = not conn.in_transaction
            if own_snapshot:
                conn.execute("BEGIN")
            try:
                review = recovery.review(task_id)
                result = {
                    "files": [] if review.reason_code in {"manifest_truncated", PRIOR_ACQUISITION}
                    else services.api_pipeline.unmatched_transfer_files(task_id),
                    "recovery": to_camel(asdict(review)),
                }
                if not verify and review.transfer_id:
                    related = recovery.related_file_tasks(review.transfer_id)
                    if related:
                        result["relatedFileTasks"] = to_camel(related)
            finally:
                if own_snapshot:
                    conn.rollback()
            if verify:
                result['remoteCheck'] = to_camel(asdict(await recovery.inspect_remote(task_id)))
            return result

    @router.post("/tasks/{task_id}/confirm-prior-file", response_model=TaskActionResult,
                 response_model_exclude_unset=True, status_code=202)
    async def confirm_prior_file(task_id: str, payload: ConfirmPriorFile):
        with _transfer_file_errors():
            task = to_camel(await services.api_pipeline.transfer_recovery.confirm_prior_file(
                task_id, payload.operationId, payload.reuseToken,
            ))
            return {**task, "jobId": f"media:{task_id}"}

    @router.post("/tasks/{task_id}/recheck-transfer-files", status_code=204)
    async def recheck_transfer_files(task_id: str, payload: RecheckTransferFiles):
        with _transfer_file_errors():
            await services.api_pipeline.transfer_recovery.recheck_manifest(
                task_id, task_version=payload.taskVersion, transfer_version=payload.transferVersion,
            )
            return Response(status_code=204)

    @router.post("/tasks/{task_id}/confirm-file", response_model=TaskActionResult, response_model_exclude_unset=True,
                 responses={409: {"model": FileReviewConflict}})
    async def confirm_transfer_file(task_id: str, payload: ConfirmTransferFile, review_request: ReviewRequest = None):
        """自动比对拦下之后的唯一放行口：由人指认包里的某个文件。

        文件必须出现在这次转存自己记下的清单里，所以这里放行的只是「选哪一个」，
        改不了「转存收到了什么」。
        """
        try:
            task = to_camel(
                await services.api_pipeline.transfer_recovery.confirm(
                    task_id, payload.fileId,
                    task_version=payload.taskVersion, transfer_version=payload.transferVersion,
                )
            )
            return {**task, "jobId": f"media:{task_id}"}
        except KeyError:
            raise HTTPException(404, "任务不存在") from None
        except FileReviewNotSubmitted as exc:
            return _file_review_rejected(task_id, "confirm-file", review_request, exc)
        except ValueError as exc:
            raise redacted_http_error(409, exc) from None
        except Pan115CircuitOpenError as exc:
            raise HTTPException(503, "115 请求保护中，请稍后重试",
                                headers={"Retry-After": str(exc.retry_after)}) from None
        except Pan115CredentialError:
            raise HTTPException(409, "115 登录已失效，请在配置中心重新登录") from None
        except (Pan115DirectoryError, Pan115PermanentError):
            raise HTTPException(409, "无法核对原文件，请检查云盘目录与权限") from None
        except (Pan115RiskError, Pan115TransientError):
            raise HTTPException(503, "115 暂时无法核对原文件，请稍后重试") from None

    @router.post("/tasks/{task_id}/adopt-existing", response_model=TaskActionResult, response_model_exclude_unset=True,
                 responses={409: {"model": FileReviewConflict}})
    async def adopt_existing(task_id: str, payload: AdoptExistingFile, review_request: ReviewRequest = None):
        try:
            task = await services.api_pipeline.transfer_recovery.local_adoption.adopt(
                task_id,payload.fileId,task_version=payload.taskVersion,transfer_version=payload.transferVersion,
                asset_id=payload.assetId,asset_version_id=payload.assetVersionId,
            )
            return {**to_camel(task),'jobId':f'media:{task_id}'}
        except KeyError:
            raise HTTPException(404,'任务或库存证据不存在') from None
        except FileReviewNotSubmitted as exc:
            return _file_review_rejected(task_id, "adopt-existing", review_request, exc)
        except ValueError as exc:
            raise redacted_http_error(409,exc) from None

    @router.post("/tasks/{task_id}/replace-source", status_code=202, response_model=TaskActionResult, response_model_exclude_unset=True,
                 responses={409: {"model": FileReviewConflict}})
    async def replace_source(task_id: str, payload: ReplaceTransferSource, review_request: ReviewRequest = None):
        try:
            replacement = services.api_pipeline.transfer_recovery.replace_source(
                task_id, task_version=payload.taskVersion, transfer_version=payload.transferVersion,
                confirmed_pack=payload.confirmedPackResourceId, reuse_only=payload.reuseOnly,
            )
            return {**to_camel(replacement), "jobId": f"media:{replacement['id']}"}
        except KeyError:
            raise HTTPException(404, "任务不存在") from None
        except FileReviewNotSubmitted as exc:
            return _file_review_rejected(task_id, "replace-source", review_request, exc)
        except ValueError as exc:
            raise redacted_http_error(409, exc) from None

    @router.post("/tasks/{task_id}/select-candidate", response_model=TaskActionResult, response_model_exclude_unset=True)
    async def choose_candidate(task_id: str, payload: SelectCandidate):
        try:
            task = to_camel(services.api_pipeline.store.select_candidate(
                task_id, payload.candidateId, payload.force,
                confirm_reviewed_numbering=payload.confirmReviewedNumbering,
                **({"expected_decision_at": payload.expectedDecisionAt} if payload.expectedDecisionAt is not None else {}),
            ))
            return {**task, "jobId": f"media:{task_id}"}
        except KeyError: raise HTTPException(404, "任务或候选资源不存在") from None
        except ValueError as exc: raise redacted_http_error(409, exc) from None

    return router
