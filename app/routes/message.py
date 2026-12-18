from typing import Any, List, Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel,Field

from app.api_utils import redacted_http_error
from app.application.message_commands import MessageArchiveExpired, MessageOperationConflict, read_receipt
from app.contracts.api_console import MessageCommitResponse, MessagePreviewResponse
from app.pipeline_store import TransferAlreadySubmittedError
from app.contracts.torrent_manifest import MAX_TORRENT_BASE64
from app.services.registered_torrent import lookup_registered_torrent


class MessagePreview(BaseModel):
    text: str=Field(max_length=131072)
    torrentMetadata: str | None = Field(default=None,min_length=1,max_length=MAX_TORRENT_BASE64)
    subscriptionIds: List[str]=Field(max_length=100)


class MessageSelection(BaseModel):
    url: str=Field(min_length=1,max_length=8192)
    torrentFingerprint: str | None = Field(default=None,pattern=r"^[0-9a-f]{64}$")
    subscriptionId: str=Field(min_length=1,max_length=128)
    taskIds: List[str] = Field(default_factory=list,max_length=1000)
    action: Literal["scan_share", "transfer_share", "offline_download"] | None = None


class MessageCommit(BaseModel):
    # 原文跟着确认一起回来：访问码写在链接旁边的正文里，服务端重新读一遍就
    # 能把它补回链接上，不用为了这件事把码送进浏览器再送回来。
    text: str=Field(max_length=131072)
    torrentMetadata: str | None = Field(default=None,min_length=1,max_length=MAX_TORRENT_BASE64)
    selections: List[MessageSelection]=Field(max_length=100)
    operationId: UUID | None = None
    registeredArchive: bool = False


def create_router(services: Any) -> APIRouter:
    router = APIRouter()

    @router.post("/message/preview", response_model=MessagePreviewResponse, response_model_exclude_unset=True)
    async def preview_message(payload: MessagePreview):
        """读一段消息，说它能补什么。只读，不碰 115，不写任何东西。"""

        try:
            preview = await services.api_pipeline.preview_message_links_async(
                payload.text, payload.subscriptionIds,
                **({"torrent_metadata": payload.torrentMetadata} if payload.torrentMetadata is not None else {}),
            )
            rows = preview.get("rows") or []
            if (payload.torrentMetadata is not None or len(payload.subscriptionIds) != 1 or
                    preview.get("linkCount") != 1 or len(rows) != 1 or
                    rows[0].get("transferType") != "magnet" or rows[0].get("issue") != "torrent_metadata_required"):
                return preview
            row = rows[0]
            subscription_id = payload.subscriptionIds[0]
            try:
                proof = await lookup_registered_torrent(subscription_id, row["url"])
            except ValueError:
                row["issueText"] = "已授权的归档未能完成核对；可稍后重新预览或选择其他来源。"
                return preview
            if proof is None:
                return preview
            verified = await services.api_pipeline.preview_message_links_async(
                payload.text, [subscription_id], torrent_metadata=proof["torrentMetadata"],
            )
            checked = verified.get("rows") or []
            if (len(checked) == 1 and checked[0].get("url") == row["url"] and checked[0].get("torrentScope")):
                matches = checked[0].get("matches") or []
                if (len(matches) == 1 and matches[0].get("subscriptionId") == subscription_id
                        and len(matches[0].get("fills") or []) == 1):
                    verified["archiveProof"] = {"sourceHost": proof["sourceHost"]}
                return verified
            return preview
        except KeyError:
            raise HTTPException(404, "订阅不存在") from None
        except ValueError as exc:
            raise redacted_http_error(400, exc) from None

    @router.get("/message/operations/{operation_id}", response_model=MessageCommitResponse, response_model_exclude_unset=True)
    async def get_message_operation(operation_id: UUID):
        receipt = read_receipt(services.api_pipeline.conn, str(operation_id))
        if receipt is None:
            raise HTTPException(404, "暂未找到本次提交回执")
        return receipt

    @router.post("/message/commit", response_model=MessageCommitResponse, response_model_exclude_unset=True)
    async def commit_message(payload: MessageCommit):
        if not payload.selections:
            raise HTTPException(400, "没有选择任何链接")
        try:
            selections = [selection.model_dump(exclude_none=True) for selection in payload.selections]
            if payload.registeredArchive and (payload.torrentMetadata is not None or payload.operationId is None):
                raise ValueError("请从归档重新预览后单独确认下载")
            if payload.torrentMetadata is not None and payload.operationId is None:
                raise ValueError("请在核对种子后单独确认下载")
            if payload.operationId is not None:
                return await services.api_pipeline.commit_message_links_async(
                    payload.text, selections, operation_id=str(payload.operationId),
                    **({"registered_archive": True} if payload.registeredArchive else {}),
                    **({"torrent_metadata": payload.torrentMetadata} if payload.torrentMetadata is not None else {}),
                )
            return await services.api_pipeline.commit_message_links_async(payload.text, selections)
        except MessageArchiveExpired as exc:
            raise redacted_http_error(410, exc) from None
        except MessageOperationConflict as exc:
            raise redacted_http_error(409, exc) from None
        except TransferAlreadySubmittedError as exc:
            raise redacted_http_error(409, exc) from None
        except KeyError:
            raise HTTPException(404, "订阅或任务不存在") from None
        except ValueError as exc:
            raise redacted_http_error(400, exc) from None

    return router
