import asyncio
import logging
import random
import re
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

import httpx

from app.db import Database
from app.services.http_clients import ClientSlot
from app.retry_after import WAIT_SLICE, bounded_seconds, not_before, retry_seconds, sleep_backoff
from app.profiling import TIMINGS, aspan


logger = logging.getLogger("pan115.guard")
RISK_PATTERN = re.compile(r"请求.{0,4}频繁|访问.{0,4}频繁|操作.{0,4}频繁|风控|risk control", re.I)
CREDENTIAL_PATTERN = re.compile(r"未登录|登录已失效|请重新登录|cookie.{0,6}失效|凭证.{0,6}失效", re.I)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def provider_message_text(payload: Any) -> str:
    """115 自己说的话，不含它列出来的内容。

    风控和掉登录读取响应的诊断字段（``error``、``msg``……），文件名和
    分享标题不参与判断。以前
    是把整份载荷 ``str()`` 之后搜关键字，于是目录里一个叫「金融风控实战」的
    文件就能把账号熔断半小时，一个叫「未登录的访客」的剧集能把凭证标成失效。
    """
    if isinstance(payload, str):
        return payload[:2000]
    if not isinstance(payload, dict):
        return ""
    # Some endpoints return user-controlled names at the top level as well.
    # Only documented diagnostic fields are provider messages.
    fields = ("error", "error_msg", "error_message", "msg", "message", "errmsg", "error_description", "detail")
    parts = []
    for name in fields:
        value = payload.get(name)
        if isinstance(value, str):
            parts.append(value[:512])
        elif name == "error" and isinstance(value, dict):
            parts.extend(value[key][:512] for key in fields if isinstance(value.get(key), str))
    return " ".join(parts)[:2000]


def _response_message_text(response: httpx.Response) -> str:
    """同上，但从一个原始响应出发：不是 JSON 的（拦截页、网关报错）整段都算。"""
    try:
        payload = response.json()
    except (ValueError, TypeError):
        return response.text[:2000]
    return provider_message_text(payload)


class Pan115CircuitOpenError(RuntimeError):
    def __init__(self, retry_after: int):
        self.retry_after = max(1, int(retry_after))
        super().__init__(f"115 请求保护已开启，请在 {self.retry_after} 秒后重试")


class Pan115CredentialError(RuntimeError):
    pass


class Pan115RiskError(RuntimeError):
    def __init__(self, message: str, retry_after: Optional[float] = None):
        super().__init__(message)
        # 115 自己说的「等这么久」。只用来延长熔断，不用来缩短：风控保护的
        # 下限是我们对账号安全的判断，provider 没有资格把它调低。
        self.retry_after = retry_after


class Pan115TransientError(RuntimeError):
    """115 这一侧暂时坏了——5xx、连接被掐断、协议层截断。

    和 :class:`Pan115PermanentError` 的区别就是「再发一次有没有意义」。
    这一类由协调器自己退避重试，压根不用惊动上层。
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: Optional[int] = None,
        endpoint: str = "",
        retry_after: Optional[float] = None,
    ):
        super().__init__(message)
        self.status_code = status_code
        self.endpoint = endpoint
        self.retry_after = retry_after


class Pan115PermanentError(RuntimeError):
    """115 明确拒绝了这次请求，同一个请求再发一次还是同一个结果。

    404、400、403 这些都归这里。以前它们从 ``raise_for_status`` 出来是一个裸
    的 ``httpx.HTTPStatusError``，上层认不出来，只能按「临时错误」排 5/15/60
    分钟三轮重试——三轮之后仍然是同一个 404，中间白等一小时。

    ``endpoint`` 只留 host + path：query 里有 pickcode 和时间戳，不进异常文本，
    也就不会跟着 ``str(exc)`` 落进任务时间线。
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int,
        endpoint: str = "",
        code: str = "provider_rejected",
    ):
        super().__init__(message)
        self.status_code = status_code
        self.endpoint = endpoint
        self.code = code


def endpoint_label(response: httpx.Response) -> str:
    """请求打到哪个端点，去掉 query。

    ``response.request`` 在没有绑定请求的 ``httpx.Response`` 上会抛
    ``RuntimeError``（测试里手搓响应就是这样），所以这里不能想当然。
    """
    try:
        url = response.request.url
    except (RuntimeError, AttributeError):
        return ""
    return f"{url.host}{url.path}"


def _retry_after_seconds(response: httpx.Response) -> Optional[float]:
    raw = response.headers.get("Retry-After")
    seconds = retry_seconds(raw, utcnow())
    return seconds if seconds is not None else bounded_seconds(raw)


def safe_error_text(exc: BaseException) -> str:
    """异常的可读原因，且不把整条 URL 带出来。

    ``httpx`` 的 ``HTTPStatusError`` 文本长这样：``Client error '404 Not Found'
    for url '<整条 URL，含 query>'``，而 115 的 query 里有 pickcode 和签名。
    全局的 ``SensitiveDataFilter`` 认的是已知键名，不认「整条 URL 本就不该出现
    在这里」，所以在源头换成自己的文本，日志和任务时间线一起受益。
    """
    endpoint = getattr(exc, "endpoint", "")
    message = str(exc).strip() or type(exc).__name__
    return f"{message}（{endpoint}）" if endpoint else message


def failure_code_for(exc: BaseException) -> str:
    """一个稳定、能读懂的失败码。

    自带 ``code`` 的异常说了算；剩下的里面，连接类的两种值得有自己的名字。
    再剩下的才退回类名——``connecterror`` 这种东西出现在界面上，等于什么也
    没说。
    """
    code = getattr(exc, "code", None)
    if isinstance(code, str) and code:
        return code
    if isinstance(exc, httpx.TimeoutException):
        return "provider_timeout"
    if isinstance(exc, (httpx.NetworkError, httpx.RemoteProtocolError)):
        return "provider_unreachable"
    return type(exc).__name__.lower()


@dataclass(order=True)
class _QueueItem:
    priority: int
    sequence: int
    kind: str = field(compare=False)
    operation: Callable[[], Awaitable[Any]] = field(compare=False)
    future: asyncio.Future = field(compare=False)
    cache_key: Optional[str] = field(default=None, compare=False)
    cache_ttl: float = field(default=0, compare=False)
    cache_predicate: Optional[Callable[[Any], bool]] = field(default=None, compare=False)
    authenticated: bool = field(default=False, compare=False)


class Pan115RequestCoordinator:
    """Serializes every request for one 115 account and stops on risk signals."""

    READ_INTERVAL = 1.0
    WRITE_INTERVAL = 3.0
    RETRY_DELAYS = (5.0, 15.0)

    def __init__(self, drive_id: str, conn: Optional[sqlite3.Connection] = None):
        self.drive_id = drive_id
        self.http = ClientSlot()
        self._owns_conn = conn is None
        self.conn = conn or Database.connect()
        self.queue: asyncio.PriorityQueue[_QueueItem] = asyncio.PriorityQueue()
        self.sequence = 0
        self.worker_task: Optional[asyncio.Task] = None
        self.last_request_monotonic = 0.0
        self.last_request_at: Optional[datetime] = None
        self.cache: Dict[str, Tuple[float, Any]] = {}
        self.inflight: Dict[str, asyncio.Future] = {}
        self.circuit_until: Optional[datetime] = None
        self._risk_hold = False
        self.credential_valid: Optional[bool] = None
        self.risk_count = 0
        self.last_risk_at: Optional[datetime] = None
        self.closed = False
        self._current: Optional[_QueueItem] = None
        self._ensure_runtime_table()
        self._load_state()

    def _ensure_runtime_table(self) -> None:
        # Runtime normally reaches a fully migrated database.  Keeping this
        # tiny compatibility guard makes standalone clients/tests safe without
        # reopening the legacy global connection or running all migrations.
        self.conn.execute(
            """CREATE TABLE IF NOT EXISTS pan115_runtime_state (
                drive_id TEXT PRIMARY KEY,
                circuit_state TEXT NOT NULL DEFAULT 'closed',
                circuit_until DATETIME,
                risk_count INTEGER NOT NULL DEFAULT 0,
                last_risk_at DATETIME,
                last_request_at DATETIME,
                credential_valid BOOLEAN,
                queue_depth INTEGER NOT NULL DEFAULT 0,
                updated_at DATETIME NOT NULL
            )"""
        )
        self.conn.commit()

    def _load_state(self) -> None:
        row = self.conn.execute(
            "SELECT * FROM pan115_runtime_state WHERE drive_id = ?", (self.drive_id,)
        ).fetchone()
        if not row:
            return
        if row["circuit_until"]:
            try:
                until = datetime.fromisoformat(row["circuit_until"])
                if until.tzinfo is not None:
                    self.circuit_until = until
                    self._risk_hold = row["circuit_state"] == "open"
            except ValueError:
                self.circuit_until = None
        if row["last_risk_at"]:
            try:
                last = datetime.fromisoformat(row["last_risk_at"])
                self.last_risk_at = last if last.tzinfo is not None else None
            except ValueError:
                self.last_risk_at = None
        self.risk_count = int(row["risk_count"] or 0)
        if row["last_request_at"]:
            try:
                self.last_request_at = datetime.fromisoformat(row["last_request_at"])
            except ValueError:
                self.last_request_at = None
        if row["credential_valid"] is not None:
            self.credential_valid = bool(row["credential_valid"])

    def _persist_state(self) -> None:
        now = utcnow().isoformat()
        circuit_state = "open" if self.retry_after() > 0 and self._risk_hold else "closed"
        with self.conn:
            self.conn.execute(
                """INSERT INTO pan115_runtime_state
                   (drive_id, circuit_state, circuit_until, risk_count, last_risk_at,
                    last_request_at, credential_valid, queue_depth, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(drive_id) DO UPDATE SET
                     circuit_state = excluded.circuit_state,
                     circuit_until = excluded.circuit_until,
                     risk_count = excluded.risk_count,
                     last_risk_at = excluded.last_risk_at,
                     last_request_at = excluded.last_request_at,
                     credential_valid = excluded.credential_valid,
                     queue_depth = excluded.queue_depth,
                     updated_at = excluded.updated_at""",
                (
                    self.drive_id,
                    circuit_state,
                    self.circuit_until.isoformat() if self.circuit_until else None,
                    self.risk_count,
                    self.last_risk_at.isoformat() if self.last_risk_at else None,
                    self.last_request_at.isoformat() if self.last_request_at else None,
                    None if self.credential_valid is None else int(self.credential_valid),
                    self.queue.qsize(),
                    now,
                ),
            )

    def retry_after(self) -> int:
        if not self.circuit_until:
            self._risk_hold = False
            return 0
        delta = (self.circuit_until - utcnow()).total_seconds()
        if delta <= 0:
            self.circuit_until = None
            self._risk_hold = False
            return 0
        return int(delta) + 1

    def status(self) -> Dict[str, Any]:
        return {
            "driveId": self.drive_id,
            "queueDepth": self.queue.qsize(),
            "circuitState": "open" if self.retry_after() and self._risk_hold else "closed",
            "circuitRetryAfter": self.retry_after(),
            "credentialValid": self.credential_valid,
            "riskCount": self.risk_count,
            "lastRiskAt": self.last_risk_at.isoformat() if self.last_risk_at else None,
            "lastRequestAt": self.last_request_at.isoformat() if self.last_request_at else None,
        }

    def _evict_expired_cache(self) -> None:
        """把已经过期的条目丢掉，在写入新条目之前顺手做。

        过期只让读缓存不再命中，并不会让条目消失——``invalidate_*`` 是这里
        唯一的删除路径，而它们只删被写操作弄脏的那几个键。剩下的每一条都留着
        一整份 API 响应：一次目录列表最多 1000 个文件。目录换一个 cid、分享换
        一个 hash 就是一个新键，键空间跟着盘的内容一起长，只增不减。

        照 ``pan115._store_direct_link`` 的做法：缓存只在事件循环线程里写，
        写入本身不含 await，扫一遍字典不会被别的协程从中间切开。
        """
        now = time.monotonic()
        for key, (expires_at, _value) in list(self.cache.items()):
            if expires_at <= now:
                self.cache.pop(key, None)

    def invalidate_cache(self, *keys: str) -> None:
        """Drop read results made stale by a successful write operation."""
        for key in keys:
            self.cache.pop(key, None)

    def invalidate_cache_prefix(self, *prefixes: str) -> None:
        """Drop a whole family of read results at once.

        A directory listing is cached one key per page, so the write that
        changed the directory has no single key to drop -- it has to drop
        every page, or the pages left behind keep answering with the
        directory as it stood before the write.
        """

        for prefix in prefixes:
            for key in [item for item in self.cache if item.startswith(prefix)]:
                self.cache.pop(key, None)

    def set_credential_status(self, valid: Optional[bool]) -> None:
        """Persist an explicit capability-probe result for the dashboard."""
        self.credential_valid = valid
        self._persist_state()

    async def execute(
        self,
        operation: Callable[[], Awaitable[Any]],
        *,
        kind: str = "read",
        priority: int = 20,
        cache_key: Optional[str] = None,
        cache_ttl: float = 0,
        cache_predicate: Optional[Callable[[Any], bool]] = None,
        bypass_cache: bool = False,
        authenticated: bool = False,
    ) -> Any:
        if self.closed:
            raise RuntimeError("115 request coordinator is closed")
        retry_after = self.retry_after()
        if retry_after:
            raise Pan115CircuitOpenError(retry_after)
        if self.credential_valid is False:
            raise Pan115CredentialError("115 凭证已失效，请重新登录")

        # A fresh read still belongs to this account's one guarded queue.  It
        # only opts out of result sharing: neither a cached response nor an
        # older in-flight request is evidence that the provider currently has
        # the row the caller is rechecking.
        effective_cache_key = None if bypass_cache else cache_key
        now = time.monotonic()
        if effective_cache_key:
            cached = self.cache.get(effective_cache_key)
            if cached and cached[0] > now:
                return cached[1]
            if effective_cache_key in self.inflight:
                return await asyncio.shield(self.inflight[effective_cache_key])

        loop = asyncio.get_running_loop()
        future = loop.create_future()
        self.sequence += 1
        item = _QueueItem(
            priority,
            self.sequence,
            kind,
            operation,
            future,
            effective_cache_key,
            cache_ttl,
            cache_predicate,
            authenticated,
        )
        if effective_cache_key:
            self.inflight[effective_cache_key] = future
        await self.queue.put(item)
        self._ensure_worker()
        self._persist_queue_state()
        try:
            return await asyncio.shield(future)
        finally:
            if (
                effective_cache_key
                and self.inflight.get(effective_cache_key) is future
            ):
                self.inflight.pop(effective_cache_key, None)

    def _ensure_worker(self) -> None:
        if self.worker_task is None or self.worker_task.done():
            self.worker_task = asyncio.create_task(self._worker(), name=f"pan115-{self.drive_id}")

    async def _worker(self) -> None:
        while not self.closed:
            item = await self.queue.get()
            self._current = item
            try:
                retry_after = self.retry_after()
                if retry_after:
                    raise Pan115CircuitOpenError(retry_after)
                interval = self.WRITE_INTERVAL if item.kind == "write" else self.READ_INTERVAL
                wait_for = interval - (time.monotonic() - self.last_request_monotonic)
                # 记 0 也有意义：队列空转时这里本来就不用等，把这些样本算进去
                # 才知道限速真正拦下了多大比例的时间。
                TIMINGS.record(f"pan115.wait.{item.kind}", max(0.0, wait_for))
                if wait_for > 0:
                    await asyncio.sleep(wait_for)

                result = None
                for attempt in range(3):
                    if self.credential_valid is False:
                        raise Pan115CredentialError("115 凭证已失效，请重新登录")
                    self.last_request_monotonic = time.monotonic()
                    self.last_request_at = utcnow()
                    try:
                        async with aspan(f"pan115.request.{item.kind}"):
                            result = await item.operation()
                        self._inspect_response(result, authenticated=item.authenticated)
                        if self.credential_valid is None:
                            self.credential_valid = True
                        break
                    except (Pan115RiskError, Pan115CredentialError, Pan115PermanentError):
                        # 前两个要熔断/停号，第三个再发一次也是同样的回答——
                        # 三种都不该消耗重试额度。
                        raise
                    except (
                        httpx.TimeoutException,
                        httpx.NetworkError,
                        httpx.RemoteProtocolError,
                        Pan115TransientError,
                    ) as exc:
                        hinted = bounded_seconds(getattr(exc, "retry_after", None))
                        if hinted:
                            # Persist even short waits: stopping a sleeping worker
                            # must not allow queued reads/writes to retry early.
                            self._extend_hold(not_before(utcnow(), hinted))
                            self._persist_queue_state()
                        if hinted and hinted > WAIT_SLICE:
                            # Release the worker, preserve the ambiguous write error.
                            raise
                        if item.kind in ("write","observation") or attempt >= 2:
                            raise
                        delay = self.RETRY_DELAYS[attempt] + random.uniform(0.0, 1.0)
                        if hinted:
                            # 115 给了 Retry-After 就听它的，但不许它把间隔调
                            # 得比我们自己的退避更短。
                            delay = max(delay, float(hinted))
                        logger.warning(
                            "115 请求暂时失败，%.1f 秒后重试（第 %d 次）：%s",
                            delay, attempt + 1, safe_error_text(exc),
                        )
                        await sleep_backoff(delay)
                if (
                    item.cache_key
                    and item.cache_ttl > 0
                    and (item.cache_predicate is None or item.cache_predicate(result))
                ):
                    self._evict_expired_cache()
                    self.cache[item.cache_key] = (time.monotonic() + item.cache_ttl, result)
                if not item.future.done():
                    item.future.set_result(result)
            except Pan115CredentialError as exc:
                self.credential_valid = False
                if not item.future.done():
                    item.future.set_exception(exc)
            except Pan115RiskError as exc:
                retry_after = self._trip_circuit(getattr(exc, "retry_after", None))
                if not item.future.done():
                    item.future.set_exception(Pan115CircuitOpenError(retry_after))
            except Exception as exc:
                if not item.future.done():
                    item.future.set_exception(exc)
            finally:
                self.queue.task_done()
                if self._current is item and item.future.done():
                    self._current = None
                self._persist_queue_state()

    def _persist_queue_state(self) -> None:
        # A queued write may already run. A dashboard write failure must not
        # detach the caller from the real outcome, or kill the only worker.
        try:
            self._persist_state()
        except sqlite3.Error:
            logger.exception("115 请求保护状态写入失败")

    def _inspect_response(self, response: Any, *, authenticated: bool = False) -> None:
        """把一个响应判成四类之一：正常、凭证没了、风控、坏了但可以再试。

        HTTP 状态码的判定原本在协调器**外面**（``pan115._request`` 的
        ``raise_for_status``），带来两个毛病，都在这里一并收掉：

        * 5xx 从这里看是「成功」，于是被写进缓存，接下来一整个 TTL 里每一次
          重试都直接吃到那份 5xx；
        * 4xx 变成裸的 ``httpx.HTTPStatusError``，上层认不出类型，只能按临时
          错误排队重试，而 404 重试多少次都还是 404。
        """
        if not isinstance(response, httpx.Response):
            return
        status = response.status_code
        endpoint = endpoint_label(response)
        retry_after = _retry_after_seconds(response)
        if status == 401:
            raise Pan115CredentialError("115 凭证已失效，请重新登录")
        if status in {405, 429}:
            raise Pan115RiskError("115 返回请求频率限制", retry_after)
        if status >= 500:
            # 5xx 配风控文案的情况没见过，但真出现了就得按风控收——退避重试
            # 只会把限流撞得更紧。
            if RISK_PATTERN.search(_response_message_text(response)):
                raise Pan115RiskError("115 返回风控提示", retry_after)
            raise Pan115TransientError(
                f"115 服务端暂时不可用（HTTP {status}）",
                status_code=status,
                endpoint=endpoint,
                retry_after=retry_after,
            )
        if status >= 400:
            if retry_after is not None or RISK_PATTERN.search(_response_message_text(response)):
                raise Pan115RiskError("115 返回请求频率限制", retry_after)
            raise Pan115PermanentError(
                f"115 拒绝了这次请求（HTTP {status}）",
                status_code=status,
                endpoint=endpoint,
            )
        # 到这里状态码是正常的。这时候还挂着 ``Retry-After``，就只剩软限流一种
        # 解释了。放在 5xx 判定之后是有意的：原来的写法把带 ``Retry-After`` 的
        # 503 一律当风控，一次网关抽风就能换来 30 分钟熔断。
        if retry_after is not None:
            raise Pan115RiskError("115 返回请求频率限制", retry_after)
        message = _response_message_text(response)
        if RISK_PATTERN.search(message):
            raise Pan115RiskError("115 返回风控提示")
        if authenticated and CREDENTIAL_PATTERN.search(message):
            raise Pan115CredentialError("115 凭证已失效，请重新登录")

    def inspect_payload(self, payload: Any, check_credentials: bool = True) -> None:
        text = provider_message_text(payload)
        if RISK_PATTERN.search(text):
            retry_after = self._trip_circuit()
            raise Pan115CircuitOpenError(retry_after)
        if check_credentials and CREDENTIAL_PATTERN.search(text):
            self.credential_valid = False
            self._persist_state()
            raise Pan115CredentialError("115 凭证已失效，请重新登录")

    def _extend_hold(self, until: datetime) -> None:
        if self.circuit_until is None or self.circuit_until < until:
            self.circuit_until = until

    def _trip_circuit(self, retry_after: Optional[float] = None) -> int:
        now = utcnow()
        repeated = bool(self.last_risk_at and now - self.last_risk_at <= timedelta(hours=24))
        duration = timedelta(hours=2) if repeated else timedelta(minutes=30)
        if (hint := bounded_seconds(retry_after)):
            # 只许延长。115 说 60 秒而我们打算停 30 分钟时，停 30 分钟——这个
            # 下限是我们对账号安全的判断，provider 没有资格把它调低。
            duration = max(duration, timedelta(seconds=hint))
        self.risk_count = self.risk_count + 1 if repeated else 1
        self.last_risk_at = now
        self._risk_hold = True
        self._extend_hold(not_before(now, duration.total_seconds()))
        self._persist_queue_state()
        logger.error("115 risk protection opened for drive %s until %s", self.drive_id, self.circuit_until)
        return max(int(duration.total_seconds()), int((self.circuit_until - now).total_seconds()) if self.circuit_until else 0)

    async def close(self) -> None:
        self.closed = True
        if self.worker_task:
            self.worker_task.cancel()
            try:
                await self.worker_task
            except asyncio.CancelledError:
                pass
        # 被取消的那一个请求还有人在等：worker 是在 ``await item.operation()``
        # 里被掐断的，``CancelledError`` 不走上面任何一个 ``except``，future
        # 就永远悬着——改一次云盘配置就能让流水线挂死在这里。
        current, self._current = self._current, None
        if current is not None and not current.future.done():
            current.future.set_exception(RuntimeError("115 coordinator stopped"))
        while not self.queue.empty():
            item = self.queue.get_nowait()
            if not item.future.done():
                item.future.set_exception(RuntimeError("115 coordinator stopped"))
            self.queue.task_done()
        try:
            await self.http.close()
        finally:
            if self._owns_conn:
                self.conn.close()


class Pan115GuardRegistry:
    _coordinators: Dict[str, Pan115RequestCoordinator] = {}

    @classmethod
    def get(cls, drive_id: str, conn: Optional[sqlite3.Connection] = None) -> Pan115RequestCoordinator:
        """按账号取单例。``conn`` 只为兼容旧调用方保留，不再使用。

        协调器比任何一个调用方活得久，也被所有调用方共用：谁先来就借谁的连接，
        等于让流水线、作业和 HTTP 请求互相在对方的连接上 ``commit``，借到的
        若是请求级连接，请求一结束它就是关着的。所以它只用自己的连接。
        """
        coordinator = cls._coordinators.get(drive_id)
        if coordinator is None or coordinator.closed:
            coordinator = Pan115RequestCoordinator(drive_id)
            cls._coordinators[drive_id] = coordinator
        return coordinator

    @classmethod
    def statuses(cls) -> List[Dict[str, Any]]:
        return [coordinator.status() for coordinator in cls._coordinators.values()]

    @classmethod
    def _clear_runtime_state(cls, drive_id: str) -> None:
        conn = Database.connect()
        try:
            with conn:
                conn.execute(
                    "UPDATE pan115_runtime_state SET credential_valid = NULL, circuit_state = 'closed', "
                    "circuit_until = NULL, updated_at = ? WHERE drive_id = ?",
                    (utcnow().isoformat(), drive_id),
                )
        finally:
            conn.close()

    @classmethod
    async def reset(cls, drive_id: str) -> None:
        cls._clear_runtime_state(drive_id)
        coordinator = cls._coordinators.pop(drive_id, None)
        if coordinator:
            await coordinator.close()
        cls._clear_runtime_state(drive_id)

    @classmethod
    async def close_all(cls) -> None:
        coordinators = list(cls._coordinators.values())
        cls._coordinators.clear()
        for coordinator in coordinators:
            await coordinator.close()
