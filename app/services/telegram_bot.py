"""转发一条带链接的消息给 Bot，它认出能补哪几集。

Bot 一直只出不进：`NotifyRouter` 往外发通知，没有任何一条路收消息。这个模块
补上收的那一半，而且只做一件事——**转发补集**。

为什么只做这一件：`/status`、`/pending` 那类只读命令，人得先想起来去问，而通知
栏本来就在有事的时候主动说；`/retry`、整理临时目录那类带 `danger` 的更不该只隔
一个按钮。只有补集的**输入源本来就在 Telegram**——资源消息是在群里刷到的，现在
的路径是「看到 → 复制 → 回电脑 → 打开网页 → 粘贴」，中间三步全是搬运。

业务逻辑一行都不新写：预览、确认、挑集用的是网页版同样的三个 `PipelineEngine`
方法。这里只负责把它们摆成一段对话。
"""

import asyncio
import logging
import sqlite3
import time
import uuid
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

import httpx

from app.retry_after import sleep_backoff
from app.application.subscription_queries import SubscriptionQueries
from app.config import CredentialStore
from app.domain import extract_resource_references
from app.job_center.read_model import JobReadModel
from app.job_center.store import JobStore
from app.security import redact_sensitive
from app.services.notify import retry_after_seconds, season_line, telegram_retry_after_seconds, valid_bot_token

logger = logging.getLogger("telegram.bot")

# 长轮询失败后的起步退避；服务方给出的更长等待时间优先。
_POLL_BACKOFF_MIN = 5.0


class PollRetryDeferred(RuntimeError):
    def __init__(self, seconds: int, reason: str):
        self.seconds = seconds
        super().__init__(f"getUpdates {reason}，至少等待 {seconds} 秒")


class PollRateLimited(PollRetryDeferred):
    def __init__(self, seconds: int):
        super().__init__(seconds, "限流")


class PollServiceUnavailable(PollRetryDeferred):
    def __init__(self, seconds: int):
        super().__init__(seconds, "服务暂不可用（HTTP 503）")


def _poll_retry_error(response: httpx.Response, body: Any) -> Optional[PollRetryDeferred]:
    retry_after = telegram_retry_after_seconds(response, body)
    if retry_after is not None:
        return PollRateLimited(retry_after)
    # HTTP 503 也可通过 Retry-After 声明等待期（RFC 9110）。普通网关故障不变。
    if response.status_code == 503:
        retry_after = retry_after_seconds(response.headers.get("Retry-After"))
        if retry_after:
            return PollServiceUnavailable(retry_after)
    return None


class ConflictError(RuntimeError):
    """Telegram 说这个 Bot 已经设了 webhook，长轮询和它不能共存。"""

# 会话只需要活到「转发完到确认完」这段。放内存不落库是有意的：原文里含访问码，
# 而重启后重新转发一次几乎没有成本——这和入库通知的攒批状态不一样，那个丢了
# 没人会再触发第二次。
SESSION_TTL_SECONDS = 1800
MAX_SESSIONS = 20
# 转发图文组时 Telegram 把一组拆成多条 update 分别推来，正文往往只挂在第一条
# 上。不合并的话，一次转发会触发好几轮对话。
MEDIA_GROUP_WINDOW = 1.0
# 键盘上最多列这么多部。今天 12 部订阅里真正在等资源的是少数，但订阅会长。
MAX_SCOPE_BUTTONS = 12
# Telegram 的文本消息上限是 4096；留出编辑时追加尾巴的余地。
TEXT_LIMIT = 3500

SCAN_FAILURES = {
    "access_code_invalid": "访问码不对。把带访问码的那条消息再转一次。",
    # 「已失效」是个终局判断，只在 115 明确这么说的时候才写。
    "share_invalid": "这个分享已经失效了，换一个来源吧。",
    # 模糊错误一律不得判定为永久失效——这是项目里的硬规矩，文案也要守住。
    "share_uncertain": "115 这次没说清楚，等一会儿再试。先不当它失效。",
    "no_waiting_episodes": "这部现在没有等资源的集，不用补。",
    "share_url_missing": "这一条没读到分享链接。",
}


def _clip(text: str) -> str:
    return text if len(text) <= TEXT_LIMIT else text[:TEXT_LIMIT] + "…"


def render_scope_card(
    link_count: int,
    options: Sequence[Dict[str, Any]],
    chosen: Set[str],
    token: str,
) -> Tuple[str, Dict[str, Any]]:
    """第一屏：认出几条链接，问补给哪几部。

    只列**当前有缺集的**订阅，并且**仍然由人指名作用域**——和网页版同一条规矩，
    「认错作品」不能由系统悄悄决定，那是这个功能唯一会出大错的地方。
    """

    if not options:
        return "已识别链接，暂无可补集的订阅。", {"inline_keyboard": []}
    lines = [f"认出 {link_count} 条链接。补给哪几部？"]
    rows: List[List[Dict[str, str]]] = []
    pair: List[Dict[str, str]] = []
    for index, option in enumerate(options):
        mark = "✓ " if option["id"] in chosen else ""
        pair.append({
            "text": f"{mark}{option['title']}",
            "callback_data": f"s:{token}:{index}",
        })
        if len(pair) == 2:
            rows.append(pair)
            pair = []
    if pair:
        rows.append(pair)
    rows.append([{
        "text": f"开始比对（{len(chosen)} 部）" if chosen else "先选一部",
        "callback_data": f"s:{token}:go",
    }])
    return "\n".join(lines), {"inline_keyboard": rows}


def render_preview_card(
    preview: Dict[str, Any], token: str,
) -> Tuple[str, Dict[str, Any]]:
    """第二屏：每条链接能补什么，以及资源库是不是早就有了。

    URL 只写不带访问码的那一版，访问码只说有没有——沿用预览接口定好的口径，
    卡片是会留在聊天记录里的。
    """

    rows = preview.get("rows") or []
    if not rows:
        return "这段消息里没有能补的链接。", {"inline_keyboard": []}
    lines: List[str] = []
    actionable = 0
    for row in rows:
        known = row.get("knownResource")
        lines.append(f"· {row['transferLabel']} · {row['url']}")
        if row["state"] != "matched":
            lines.append("  和你选的这几部都对不上")
        else:
            # 名字对不上只是一句提醒，不拦提交。电影那条路服务端已经拦掉了
            # ——对不上就根本不算命中，压根到不了这里；剩下的分享+剧集要过一
            # 次目录扫描，文件名的集号才是真闸门，比标题严得多。消息里压根没
            # 写作品名时连这句提醒都不说：没说不等于说错。
            said = row.get("structuredTitle")
            for match in row["matches"]:
                fills = len(match["fills"])
                note = (
                    "" if match["titleAgrees"] or not said
                    else f"（消息里写的是《{said}》）"
                )
                lines.append(f"  → {match['title']}：可补 {fills} 集{note}")
            if not known:
                actionable += 1
        if row.get("hasAccessCode"):
            lines.append("  带访问码，已一并读到")
        if known:
            seen = str(known.get("firstSeenAt") or "")[:10]
            lines.append(f"  ⚠ 资源库已有（{seen} 收录）")
    buttons = [{"text": "算了", "callback_data": f"c:{token}:no"}]
    if actionable > 0:
        buttons.insert(0, {"text": "确认", "callback_data": f"c:{token}:ok"})
    elif any(row.get("knownResource") for row in rows):
        lines.append("")
        lines.append("这些资源库里都有了，扫一遍只会白花 115 的限速预算。")
        buttons.insert(0, {"text": "仍然比对", "callback_data": f"c:{token}:ok"})
    return _clip("\n".join(lines)), {"inline_keyboard": [buttons]}


def render_pick_card(
    title: str,
    preview: Dict[str, Any],
    token: str,
) -> Tuple[str, Dict[str, Any]]:
    """扫描读完之后：这个包能补哪几集，剩下的谁需要你定。

    集号复用入库通知那套区间写法。补完这几集入库时，攒批通知会在同一个聊天里
    回一条「🎬 X · 入库 N 集」——排版一致，三条消息才像同一件事的三个阶段。
    """

    rows = preview.get("rows") or []
    matched = [row for row in rows if row.get("status") == "matched"]
    seasons: Dict[int, List[int]] = {}
    for row in matched:
        seasons.setdefault(int(row.get("season") or 0), []).append(
            int(row.get("episode") or 0)
        )
    lines = [f"{title} · 这个包能补 {len(matched)} 集"]
    lines.extend(season_line(season, seasons[season]) for season in sorted(seasons))

    undecided = [
        row for row in rows
        if row.get("status") in {"merged", "season_unknown"} and row.get("options") is not None
    ]
    merged = sum(1 for row in undecided if row["status"] == "merged")
    unknown = sum(1 for row in undecided if row["status"] == "season_unknown")
    if merged or unknown:
        parts = []
        if merged:
            parts.append(f"{merged} 集是多集合并文件")
        if unknown:
            parts.append(f"{unknown} 集文件名没写季号")
        lines.append(f"另有 {merged + unknown} 集要你定：{'，'.join(parts)}")
    if preview.get("truncatedNote"):
        lines.append(str(preview["truncatedNote"]))
    if not matched:
        lines[0] = f"{title} · 这个包里没有对得上的集"

    buttons: List[Dict[str, str]] = []
    if matched:
        buttons.append({
            "text": f"全部收下 {len(matched)} 集",
            "callback_data": f"p:{token}:ok",
        })
    return _clip("\n".join(lines)), {"inline_keyboard": [buttons] if buttons else []}


def render_scan_failure(title: str, error: Optional[Dict[str, Any]]) -> str:
    """扫描失败要说人话。

    `_share_cherry_pick` 抛的错本来就是分类的，统一回一句「扫描失败」等于把
    「访问码不对」和「分享已失效」这两个完全不同的下一步抹平。
    """

    code = str((error or {}).get("code") or "")
    said = SCAN_FAILURES.get(code)
    if said:
        return f"{title} · {said}"
    detail = redact_sensitive(str((error or {}).get("message") or "")).strip()
    return f"{title} · 扫描没能完成。{detail}" if detail else f"{title} · 扫描没能完成。"


@dataclass
class Session:
    """一次转发从头走到尾要记住的东西。"""

    token: str
    chat_id: str
    text: str
    created: float
    message_id: Optional[int] = None
    options: List[Dict[str, Any]] = field(default_factory=list)
    chosen: Set[str] = field(default_factory=set)
    preview: Optional[Dict[str, Any]] = None


@dataclass
class ScanWatch:
    """一个还没读完的扫描作业，和它该回到哪条聊天。"""

    token: str
    job_id: str
    subscription_id: str
    title: str
    chat_id: str
    preview: Optional[Dict[str, Any]] = None
    # 卡片发出去之后 watch 还留在队列里，为的是按钮按下时能找回这次扫描——不
    # 是等着再读一遍。这个字段就是「已经发过了」的记号。
    card_message_id: Optional[int] = None
    created: float = field(default_factory=time.monotonic)


class TelegramBotInbox:
    """长轮询 Telegram，把转发来的消息走成一次补集。

    长轮询而不是 webhook：NAS 没有给 Telegram 回调的稳定公网入口。
    offset 也不落库——Telegram 自己记着确认位点，下一次带 `offset=last+1`
    就等于确认了上一批。
    """

    @property
    def pipeline(self) -> Any:
        return self._pipeline if self._pipeline is not None else self.services.pipeline

    def __init__(self, services: Any, conn: sqlite3.Connection, *, pipeline=None):
        self.services = services
        self._pipeline = pipeline
        self.conn = conn
        # 读作业状态走自己的连接。API 的那条是给 HTTP 请求的，后台任务不借——
        # test_runtime_owners_use_distinct_sqlite_connections 守着这条。
        self.jobs = JobReadModel(
            conn,
            JobStore(conn),
            manual_pack_gaps=lambda sub_id: self.pipeline.manual_pack_gaps(sub_id),
        )
        self.subscription_queries = SubscriptionQueries(conn, lambda: self.services.config)
        self.task: Optional[asyncio.Task] = None
        self.scan_task: Optional[asyncio.Task] = None
        self._poll_client: Optional[httpx.AsyncClient] = None
        self._poll_proxy: Optional[str] = None
        self.sessions: Dict[str, Session] = {}
        self.watches: List[ScanWatch] = []
        # 补集绝大多数时候是同一部长番，下次直接预勾上。
        self.last_scope: List[str] = []
        self._groups: Dict[str, Dict[str, Any]] = {}
        # 冷启动时 Telegram 会把最多 24 小时内没确认的更新一次给过来。升级不该
        # 把历史当成新事件重放一遍——和入库通知迁移里回填 notified_at 同一个道理。
        self._started_at = time.time()

    # ---------- 生命周期 ----------

    def start(self) -> None:
        if not self.services.config.enableTgIntake:
            return
        if not CredentialStore.get("telegram.bot.token") or not self._allowed_chat():
            logger.info("Telegram Bot 收消息未配置（缺 Token 或 Chat ID），已跳过")
            return
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self._update_loop())
        if self.scan_task is None or self.scan_task.done():
            self.scan_task = asyncio.create_task(self._scan_loop())

    def cancel(self) -> None:
        """停掉轮询，但不等它收尾——`reload_config` 是同步的。"""

        for task in (self.task, self.scan_task):
            if task:
                task.cancel()
        self.task = None
        self.scan_task = None

    def reload(self) -> None:
        """开关刚被拨动过，跟上。"""

        if self.services.config.enableTgIntake:
            self.start()
        else:
            self.cancel()

    async def stop(self) -> None:
        tasks = [task for task in (self.task, self.scan_task) if task]
        self.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError, Exception):
                await task

    @staticmethod
    def _allowed_chat() -> str:
        return str(CredentialStore.get("telegram.bot.chat.default") or "")

    # ---------- Telegram API ----------

    def _client(self) -> httpx.AsyncClient:
        proxy = (self.services.http_proxy or "").strip()
        options: Dict[str, Any] = {
            "limits": httpx.Limits(max_keepalive_connections=2, max_connections=4),
            "timeout": 60.0,
        }
        if proxy:
            options["proxy"] = proxy
        return httpx.AsyncClient(**options)

    async def _close_poll_client(self) -> None:
        client, self._poll_client = self._poll_client, None
        self._poll_proxy = None
        if client is not None:
            await client.aclose()

    async def _call(self, method: str, payload: Dict[str, Any]) -> Any:
        token = CredentialStore.get("telegram.bot.token")
        if not token:
            raise RuntimeError("Telegram Bot Token 未配置")
        if not valid_bot_token(token):
            raise RuntimeError("Telegram Bot Token 格式无效")
        if method == "getUpdates":
            proxy = (self.services.http_proxy or "").strip()
            if self._poll_client is None or self._poll_proxy != proxy:
                await self._close_poll_client()
                self._poll_client = self._client()
                self._poll_proxy = proxy
            try:
                response = await self._poll_client.post(
                    f"https://api.telegram.org/bot{token}/{method}", json=payload,
                )
            except httpx.TransportError:
                # 代理偶发断线后丢弃旧连接；下一轮重新建隧道。
                await self._close_poll_client()
                raise
        else:
            async with self._client() as client:
                response = await client.post(
                    f"https://api.telegram.org/bot{token}/{method}", json=payload,
                )
        if response.status_code == 409:
            # 设了 webhook 就不能同时长轮询。替人删掉他的 webhook 不是我们该做的
            # 决定，所以只说清楚，然后退避。
            raise ConflictError(
                "Telegram 说这个 Bot 已经设了 webhook，长轮询收不到消息。"
                "请先在 Telegram 侧删掉 webhook。"
            )
        try:
            body = response.json()
        except ValueError as exc:
            # 代理或网关插进来的错误页不是 JSON。带上状态码，别让调用方只拿到
            # 一句「Expecting value: line 1 column 1」。
            if method == "getUpdates":
                retry_error = _poll_retry_error(response, None)
                if retry_error is not None:
                    raise retry_error from None
            raise RuntimeError(f"{method} 返回了非 JSON 响应（HTTP {response.status_code}）") from exc
        if method == "getUpdates":
            retry_error = _poll_retry_error(response, body)
            if retry_error is not None:
                raise retry_error
        if not isinstance(body, dict):
            raise RuntimeError(f"{method} 返回了无效的响应结构（HTTP {response.status_code}）")
        if not body.get("ok"):
            # ``description`` 缺席时从前抛的是 ``RuntimeError("")``，轮询循环把它
            # 原样打进日志，于是留下 95 条「Telegram 收消息轮询失败：」——后面
            # 什么都没有，谁也说不出发生了什么。错误码至少能查。
            reason = redact_sensitive(str(body.get("description") or "")).strip()
            code = body.get("error_code")
            raise RuntimeError(
                reason or f"{method} 被 Telegram 回绝（error_code={code or response.status_code}）"
            )
        result = body.get("result")
        if method == "getUpdates" and not (
            response.is_success and body["ok"] is True and isinstance(result, list)
            and all(isinstance(u, dict) and type(u.get("update_id")) is int for u in result)
        ):
            raise RuntimeError(f"getUpdates 返回了无效的更新列表（HTTP {response.status_code}）")
        return result

    async def _send(self, chat_id: str, text: str, markup: Any = None) -> Optional[int]:
        payload: Dict[str, Any] = {"chat_id": chat_id, "text": text}
        if markup:
            payload["reply_markup"] = markup
        result = await self._call("sendMessage", payload)
        return int(result["message_id"]) if result else None

    async def _edit(
        self, chat_id: str, message_id: int, text: str, markup: Any = None,
    ) -> None:
        """就地改同一条卡片。

        四步全在一条消息里翻页，聊天记录只留一条。这是 Bot 相对网页唯一的界面
        优势，用足它。
        """

        payload: Dict[str, Any] = {
            "chat_id": chat_id, "message_id": message_id, "text": text,
        }
        payload["reply_markup"] = markup or {"inline_keyboard": []}
        await self._call("editMessageText", payload)

    # ---------- 轮询 ----------

    async def _update_loop(self) -> None:
        offset: Optional[int] = None
        backoff = _POLL_BACKOFF_MIN
        failures = 0
        try:
            while True:
                try:
                    # 有图文组在等齐的时候把长轮询缩短，别让一组消息卡满 30 秒。
                    timeout = 1 if self._groups else 30
                    updates = await self._call(
                        "getUpdates",
                        {"offset": offset, "timeout": timeout, "allowed_updates":
                            ["message", "callback_query"]},
                    )
                    if failures:
                        # 只表示取更新恢复；不代表消息分发或通知送达。
                        logger.info("Telegram Bot 收消息轮询恢复（此前连续失败 %d 次）", failures)
                        failures = 0
                    backoff = _POLL_BACKOFF_MIN
                except asyncio.CancelledError:
                    raise
                except ConflictError as exc:
                    failures += 1
                    logger.error("%s", exc)
                    await asyncio.sleep(60)
                    continue
                except Exception as exc:
                    # 类型名一定要有：``str(exc)`` 在 httpx 的超时类异常上本来就是
                    # 空的，只打它等于什么都没记。每次失败保留原因，连续失败
                    # 只给头一条打堆栈；没有服务端等待提示时按 5–120 秒退避。
                    failures += 1
                    detail = redact_sensitive(str(exc)).strip()
                    logger.warning(
                        "Telegram 收消息轮询失败：%s",
                        f"{type(exc).__name__}: {detail}" if detail else type(exc).__name__,
                        exc_info=failures == 1,
                    )
                    delay = max(backoff, exc.seconds) if isinstance(exc, PollRetryDeferred) else backoff
                    await sleep_backoff(delay)
                    backoff = min(backoff * 2, 120)
                    continue
                for update in updates:
                    offset = int(update["update_id"]) + 1
                    try:
                        await self._dispatch(update)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        logger.exception("Telegram 更新处理失败")
                try:
                    await self._flush_groups()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("Telegram 媒体组刷新失败")
        finally:
            await self._close_poll_client()

    async def _scan_loop(self) -> None:
        while True:
            await asyncio.sleep(5)
            await self._sweep()
            for watch in list(self.watches):
                try:
                    await self._poll_scan(watch)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("补集扫描跟进失败：%s", watch.job_id)
                    if watch in self.watches:
                        self.watches.remove(watch)

    # ---------- 分发 ----------

    async def _dispatch(self, update: Dict[str, Any]) -> None:
        if "callback_query" in update:
            await self._on_callback(update["callback_query"])
            return
        message = update.get("message")
        if not message:
            return
        chat_id = str((message.get("chat") or {}).get("id") or "")
        # 白名单对不上就静默丢弃，连回复都不发：回一句「无权使用」等于向陌生人
        # 确认这个 Bot 是活的。
        if not chat_id or chat_id != self._allowed_chat():
            return
        if float(message.get("date") or 0) < self._started_at:
            return
        text = str(message.get("text") or message.get("caption") or "")
        group = message.get("media_group_id")
        if group:
            slot = self._groups.setdefault(
                str(group), {"chat_id": chat_id, "parts": [], "due": 0.0},
            )
            slot["parts"].append(text)
            slot["due"] = time.monotonic() + MEDIA_GROUP_WINDOW
            return
        await self._on_text(chat_id, text)

    async def _flush_groups(self) -> None:
        now = time.monotonic()
        for key, slot in list(self._groups.items()):
            if slot["due"] > now:
                continue
            del self._groups[key]
            try:
                await self._on_text(
                    str(slot["chat_id"]),
                    "\n".join(part for part in slot["parts"] if part),
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Telegram 媒体组消息处理失败：%s", key)

    # ---------- 第一屏 ----------

    async def _on_text(self, chat_id: str, text: str) -> None:
        if not text.strip():
            return
        if not extract_resource_references(text):
            # 一条链接都没有就不回复：把闲聊变成回声没有意义。
            return
        await self._sweep()
        session = self._new_session(chat_id, text)
        session.options = self._scope_options()
        session.chosen = {
            option["id"] for option in session.options
            if option["id"] in self.last_scope
        }
        body, markup = render_scope_card(
            len(extract_resource_references(text)),
            session.options, session.chosen, session.token,
        )
        session.message_id = await self._send(chat_id, body, markup)

    def _scope_options(self) -> List[Dict[str, Any]]:
        """现在还缺东西的订阅——口径和网页的挑选列表完全一致。

        以前这里数的是「有几条任务停在等待资源」，网页数的是「TMDB 标记已播
        出、而媒体库里没有的集」。两个数不一样：周更的国漫常常片源比 TMDB 的
        播出标记先到，那一集有任务在等，却不算「缺」。同一件事在两个入口列出
        两份名单，比哪一份更准都更糟，所以这里直接用网页那个查询。
        """

        options: List[Dict[str, Any]] = []
        for item in self.subscription_queries.list():
            waiting = int(item.get("missing_count") or 0)
            if waiting > 0:
                options.append({
                    "id": item["id"], "title": item["title"], "waiting": waiting,
                })
        options.sort(key=lambda option: -option["waiting"])
        return options[:MAX_SCOPE_BUTTONS]

    # ---------- 按钮 ----------

    async def _on_callback(self, query: Dict[str, Any]) -> None:
        message = query.get("message") or {}
        chat_id = str((message.get("chat") or {}).get("id") or "")
        if not chat_id or chat_id != self._allowed_chat():
            return
        data = str(query.get("data") or "")
        await self._answer(query.get("id"))
        parts = data.split(":")
        if len(parts) != 3:
            return
        kind, token, arg = parts
        await self._sweep()
        session = self.sessions.get(token)
        watch = next((item for item in self.watches if item.token == token), None)
        if session is None and watch is None:
            await self._send(chat_id, "这条已经过期了，重新转发一次就行。")
            return
        if kind == "s" and session:
            await self._on_scope(session, arg)
        elif kind == "c" and session:
            await self._on_confirm(session, arg)
        elif kind == "p" and watch:
            await self._on_take_all(watch, message.get("message_id"))

    async def _answer(self, callback_id: Any) -> None:
        if not callback_id:
            return
        try:
            await self._call("answerCallbackQuery", {"callback_query_id": callback_id})
        except Exception:
            logger.debug("answerCallbackQuery 失败，忽略")

    async def _on_scope(self, session: Session, arg: str) -> None:
        if arg != "go":
            try:
                option = session.options[int(arg)]
            except (ValueError, IndexError):
                return
            session.chosen ^= {option["id"]}
            body, markup = render_scope_card(
                len(extract_resource_references(session.text)),
                session.options, session.chosen, session.token,
            )
            await self._edit(session.chat_id, session.message_id or 0, body, markup)
            return
        if not session.chosen:
            return
        self.last_scope = [
            option["id"] for option in session.options if option["id"] in session.chosen
        ]
        try:
            session.preview = await self.pipeline.preview_message_links_async(
                session.text, self.last_scope,
            )
        except Exception as exc:
            await self._edit(
                session.chat_id, session.message_id or 0,
                f"读不出来：{redact_sensitive(str(exc))}",
            )
            return
        body, markup = render_preview_card(session.preview, session.token)
        await self._edit(session.chat_id, session.message_id or 0, body, markup)

    async def _on_confirm(self, session: Session, arg: str) -> None:
        message_id = session.message_id or 0
        if arg != "ok" or not session.preview:
            self.sessions.pop(session.token, None)
            await self._edit(session.chat_id, message_id, "好，这条不动。")
            return
        selections = _selections(session.preview)
        if not selections:
            self.sessions.pop(session.token, None)
            await self._edit(session.chat_id, message_id, "没有可以补的链接。")
            return
        try:
            # 原文跟着确认一起回去：115 分享离了访问码没用，而码是写在链接旁边的
            # 散文里的，重读同一段原文能把它捞回来，全程没出过服务端。
            result = await self.pipeline.commit_message_links_async(
                session.text, selections,
            )
        except Exception as exc:
            await self._edit(
                session.chat_id, message_id, f"没能提交：{redact_sensitive(str(exc))}",
            )
            return
        lines: List[str] = []
        if result["attachedTaskCount"]:
            lines.append(f"已挂上 {result['attachedTaskCount']} 集，流水线接手了。")
        for job in result["scanJobs"]:
            lines.append(f"正在读 {job['title']} 的分享目录，读完告诉你。")
            self.watches.append(ScanWatch(
                token=uuid.uuid4().hex[:8],
                job_id=str(job["jobId"]),
                subscription_id=str(job["subscriptionId"]),
                title=str(job["title"]),
                chat_id=session.chat_id,
            ))
        self.sessions.pop(session.token, None)
        await self._edit(
            session.chat_id, message_id, "\n".join(lines) or "没有需要做的事。",
        )

    # ---------- 扫描读完之后 ----------

    async def _poll_scan(self, watch: ScanWatch) -> None:
        if watch.card_message_id is not None:
            # 卡片已经发出去了，剩下的只等按钮。少了这一句，每 5 秒就重发一张
            # 一模一样的卡片，直到有人去点它为止——真发生过一次。
            return
        scan = self.jobs.pack_scan(watch.job_id, watch.subscription_id)
        state = str(scan.get("state") or "")
        if state in {"queued", "running"}:
            return
        if watch in self.watches:
            self.watches.remove(watch)
        if state != "succeeded" or not scan.get("preview"):
            await self._send(
                watch.chat_id, render_scan_failure(watch.title, scan.get("error")),
            )
            return
        watch.preview = scan["preview"]
        # 卡片发出去之后按钮还要用它找回这次扫描，所以先放回去再发。
        self.watches.append(watch)
        body, markup = render_pick_card(
            watch.title, watch.preview, watch.token,
        )
        watch.card_message_id = await self._send(watch.chat_id, body, markup)
        if not (markup.get("inline_keyboard") or [[]])[0] and watch in self.watches:
            self.watches.remove(watch)

    async def _on_take_all(self, watch: ScanWatch, message_id: Optional[int]) -> None:
        preview = watch.preview or {}
        rows = [
            row for row in (preview.get("rows") or [])
            if row.get("status") == "matched" and row.get("fileId")
        ]
        if watch in self.watches:
            self.watches.remove(watch)
        if not rows:
            return
        try:
            # 这里也不碰 115：转存写成 pending，由引擎自己的转存步接手，保留它
            # 原本的基线快照、超时和失败处理。
            result = await self.pipeline.commit_manual_pack_async(
                watch.subscription_id, str(preview.get("url") or ""),
                [
                    {
                        "taskId": row["taskId"],
                        "fileId": row["fileId"],
                        "fileName": row.get("fileName") or row["fileId"],
                    }
                    for row in rows
                ],
            )
        except Exception as exc:
            await self._send(
                watch.chat_id,
                f"{watch.title} · 没能排上转存：{redact_sensitive(str(exc))}",
            )
            return
        said = f"{watch.title} · 已排上 {result.get('episodeCount', len(rows))} 集转存。"
        if message_id:
            await self._edit(watch.chat_id, message_id, said)
        else:
            await self._send(watch.chat_id, said)

    # ---------- 会话 ----------

    def _new_session(self, chat_id: str, text: str) -> Session:
        if len(self.sessions) >= MAX_SESSIONS:
            oldest = min(self.sessions.values(), key=lambda item: item.created)
            self.sessions.pop(oldest.token, None)
        session = Session(
            token=uuid.uuid4().hex[:8], chat_id=chat_id, text=text,
            created=time.monotonic(),
        )
        self.sessions[session.token] = session
        return session

    def _expire(self) -> List[Tuple[str, int]]:
        """会话和扫描跟进都只留 30 分钟，并说出哪几条卡片该跟着走。

        扫描跟进原来一条都不丢：没人点的那张卡，它的 watch 会跟着进程活到重
        启，连着扫描结果一起占在内存里。现在和会话同一个待遇。
        """

        cutoff = time.monotonic() - SESSION_TTL_SECONDS
        doomed: List[Tuple[str, int]] = []
        for token, session in list(self.sessions.items()):
            if session.created < cutoff:
                del self.sessions[token]
                if session.message_id:
                    doomed.append((session.chat_id, session.message_id))
        for watch in list(self.watches):
            if watch.created < cutoff:
                self.watches.remove(watch)
                if watch.card_message_id:
                    doomed.append((watch.chat_id, watch.card_message_id))
        return doomed

    async def _sweep(self) -> None:
        """过期的卡片直接从聊天里删掉，不留一颗按下去只会说「已过期」的按钮。

        中途这几张卡是操作台，不是记录：真正做成了什么由入库通知另说一条，翻
        聊天记录时看那条就够了。

        删不掉是常事：Telegram 只让删 48 小时内自己发的，人手先删过的也会回
        「message to delete not found」。所以一条删不掉既不能影响后面几条，更
        不能往上抛——`_scan_loop` 里调这个方法的那一句在 try 外面，抛上去整条
        扫描跟进循环就没了，要重启才回来。
        """

        for chat_id, message_id in self._expire():
            try:
                await self._call(
                    "deleteMessage",
                    {"chat_id": chat_id, "message_id": message_id},
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.info("过期卡片删不掉：%s", redact_sensitive(str(exc)))


def _selections(preview: Dict[str, Any]) -> List[Dict[str, Any]]:
    """预览结果里可以直接提交的那些行。

    分享+剧集只交链接和订阅号，具体哪一集要等目录扫描说了算；离线链接自己就
    写着集号，所以带上 ``taskIds``。这两种置信度不同，是预览接口有意分开的。

    「能不能补」由服务端一处说了算，这里不再自己判一遍：电影靠标题闸门，分享
    +剧集靠随后的目录扫描。在这儿补一道标题检查，只会把「转发一条光秃秃的链
    接」这个最常见的用法判死——那种消息本来就没写作品名。
    """

    selections: List[Dict[str, Any]] = []
    for row in preview.get("rows") or []:
        if row.get("state") != "matched":
            continue
        for match in row.get("matches") or []:
            selection: Dict[str, Any] = {
                "url": row["url"], "subscriptionId": match["subscriptionId"],
            }
            if not (row["transferType"] == "share" and match.get("kind") != "movie"):
                selection["taskIds"] = [
                    fill["taskId"] for fill in match.get("fills") or []
                ]
            selections.append(selection)
    return selections
