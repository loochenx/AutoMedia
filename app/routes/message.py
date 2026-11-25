from typing import Any, List

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.api_utils import redacted_http_error
from app.contracts.api_console import MessageCommitResponse, MessagePreviewResponse
from app.pipeline_store import TransferAlreadySubmittedError


class MessagePreview(BaseModel):
    text: str
    subscriptionIds: List[str]


class MessageSelection(BaseModel):
    url: str
    subscriptionId: str
    taskIds: List[str] = []


class MessageCommit(BaseModel):
    # 原文跟着确认一起回来：访问码写在链接旁边的正文里，服务端重新读一遍就
    # 能把它补回链接上，不用为了这件事把码送进浏览器再送回来。
    text: str
    selections: List[MessageSelection]


def create_router(services: Any) -> APIRouter:
    router = APIRouter()

    @router.post("/message/preview", response_model=MessagePreviewResponse, response_model_exclude_unset=True)
    async def preview_message(payload: MessagePreview):
        """读一段消息，说它能补什么。只读，不碰 115，不写任何东西。"""

        try:
            return services.api_pipeline.preview_message_links(
                payload.text, payload.subscriptionIds,
            )
        except KeyError:
            raise HTTPException(404, "订阅不存在") from None
        except ValueError as exc:
            raise redacted_http_error(400, exc) from None

    @router.post("/message/commit", response_model=MessageCommitResponse, response_model_exclude_unset=True)
    async def commit_message(payload: MessageCommit):
        if not payload.selections:
            raise HTTPException(400, "没有选择任何链接")
        try:
            return services.api_pipeline.commit_message_links(
                payload.text,
                [selection.model_dump() for selection in payload.selections],
            )
        except TransferAlreadySubmittedError as exc:
            raise redacted_http_error(409, exc) from None
        except KeyError:
            raise HTTPException(404, "订阅或任务不存在") from None
        except ValueError as exc:
            raise redacted_http_error(400, exc) from None

    return router
