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
from app.profiling import TIMINGS, aspan


logger = logging.getLogger("pan115.guard")
RISK_PATTERN = re.compile(r"请求.{0,4}频繁|访问.{0,4}频繁|操作.{0,4}频繁|风控|risk control", re.I)
CREDENTIAL_PATTERN = re.compile(r"未登录|登录已失效|请重新登录|cookie.{0,6}失效|凭证.{0,6}失效", re.I)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Pan115CircuitOpenError(RuntimeError):
    def __init__(self, retry_after: int):
        self.retry_after = max(1, int(retry_after))
        super().__init__(f"115 请求保护已开启，请在 {self.retry_after} 秒后重试")


class Pan115CredentialError(RuntimeError):
    pass


class Pan115RiskError(RuntimeError):
    pass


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


class Pan115RequestCoordinator:
    """Serializes every request for one 115 account and stops on risk signals."""

    READ_INTERVAL = 1.0
    WRITE_INTERVAL = 3.0
    RETRY_DELAYS = (5.0, 15.0)

    def __init__(self, drive_id: str, conn: Optional[sqlite3.Connection] = None):
        self.drive_id = drive_id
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
        self.credential_valid: Optional[bool] = None
        self.risk_count = 0
        self.last_risk_at: Optional[datetime] = None
        self.closed = False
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
                self.circuit_until = datetime.fromisoformat(row["circuit_until"])
            except ValueError:
                self.circuit_until = None
        if row["last_risk_at"]:
            try:
                self.last_risk_at = datetime.fromisoformat(row["last_risk_at"])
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
        circuit_state = "open" if self.retry_after() > 0 else "closed"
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
            return 0
        delta = (self.circuit_until - utcnow()).total_seconds()
        if delta <= 0:
            self.circuit_until = None
            return 0
        return int(delta) + 1

    def status(self) -> Dict[str, Any]:
        return {
            "driveId": self.drive_id,
            "queueDepth": self.queue.qsize(),
            "circuitState": "open" if self.retry_after() else "closed",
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
    ) -> Any:
        if self.closed:
            raise RuntimeError("115 request coordinator is closed")
        retry_after = self.retry_after()
        if retry_after:
            raise Pan115CircuitOpenError(retry_after)
        if self.credential_valid is False:
            raise Pan115CredentialError("115 凭证已失效，请重新登录")

        now = time.monotonic()
        if cache_key:
            cached = self.cache.get(cache_key)
            if cached and cached[0] > now:
                return cached[1]
            if cache_key in self.inflight:
                return await asyncio.shield(self.inflight[cache_key])

        loop = asyncio.get_running_loop()
        future = loop.create_future()
        self.sequence += 1
        item = _QueueItem(
            priority,
            self.sequence,
            kind,
            operation,
            future,
            cache_key,
            cache_ttl,
            cache_predicate,
        )
        if cache_key:
            self.inflight[cache_key] = future
        await self.queue.put(item)
        self._ensure_worker()
        self._persist_state()
        try:
            return await asyncio.shield(future)
        finally:
            if cache_key and self.inflight.get(cache_key) is future:
                self.inflight.pop(cache_key, None)

    def _ensure_worker(self) -> None:
        if self.worker_task is None or self.worker_task.done():
            self.worker_task = asyncio.create_task(self._worker(), name=f"pan115-{self.drive_id}")

    async def _worker(self) -> None:
        while not self.closed:
            item = await self.queue.get()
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
                    self.last_request_monotonic = time.monotonic()
                    self.last_request_at = utcnow()
                    try:
                        async with aspan(f"pan115.request.{item.kind}"):
                            result = await item.operation()
                        self._inspect_response(result)
                        self.credential_valid = True
                        break
                    except (Pan115RiskError, Pan115CredentialError):
                        raise
                    except (httpx.TimeoutException, httpx.NetworkError) as exc:
                        if attempt >= 2:
                            raise
                        delay = self.RETRY_DELAYS[attempt] + random.uniform(0.0, 1.0)
                        logger.warning("115 transient request failure; retrying in %.1fs: %s", delay, exc)
                        await asyncio.sleep(delay)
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
            except Pan115RiskError:
                retry_after = self._trip_circuit()
                if not item.future.done():
                    item.future.set_exception(Pan115CircuitOpenError(retry_after))
            except Exception as exc:
                if not item.future.done():
                    item.future.set_exception(exc)
            finally:
                self.queue.task_done()
                self._persist_state()

    def _inspect_response(self, response: Any) -> None:
        if not isinstance(response, httpx.Response):
            return
        if response.status_code == 401:
            raise Pan115CredentialError("115 凭证已失效，请重新登录")
        if response.status_code in {405, 429} or response.headers.get("Retry-After"):
            raise Pan115RiskError("115 返回请求频率限制")
        if RISK_PATTERN.search(response.text[:1000]):
            raise Pan115RiskError("115 返回风控提示")

    def inspect_payload(self, payload: Any, check_credentials: bool = True) -> None:
        text = str(payload)[:2000]
        if RISK_PATTERN.search(text):
            retry_after = self._trip_circuit()
            raise Pan115CircuitOpenError(retry_after)
        if check_credentials and CREDENTIAL_PATTERN.search(text):
            self.credential_valid = False
            self._persist_state()
            raise Pan115CredentialError("115 凭证已失效，请重新登录")

    def _trip_circuit(self) -> int:
        now = utcnow()
        repeated = bool(self.last_risk_at and now - self.last_risk_at <= timedelta(hours=24))
        duration = timedelta(hours=2) if repeated else timedelta(minutes=30)
        self.risk_count = self.risk_count + 1 if repeated else 1
        self.last_risk_at = now
        self.circuit_until = now + duration
        self._persist_state()
        logger.error("115 risk protection opened for drive %s until %s", self.drive_id, self.circuit_until)
        return int(duration.total_seconds())

    async def close(self) -> None:
        self.closed = True
        if self.worker_task:
            self.worker_task.cancel()
            try:
                await self.worker_task
            except asyncio.CancelledError:
                pass
        while not self.queue.empty():
            item = self.queue.get_nowait()
            if not item.future.done():
                item.future.set_exception(RuntimeError("115 coordinator stopped"))
            self.queue.task_done()
        if self._owns_conn:
            self.conn.close()


class Pan115GuardRegistry:
    _coordinators: Dict[str, Pan115RequestCoordinator] = {}

    @classmethod
    def get(cls, drive_id: str, conn: Optional[sqlite3.Connection] = None) -> Pan115RequestCoordinator:
        coordinator = cls._coordinators.get(drive_id)
        if coordinator is None or coordinator.closed:
            coordinator = Pan115RequestCoordinator(drive_id, conn=conn)
            cls._coordinators[drive_id] = coordinator
        return coordinator

    @classmethod
    def statuses(cls) -> List[Dict[str, Any]]:
        return [coordinator.status() for coordinator in cls._coordinators.values()]

    @classmethod
    async def reset(cls, drive_id: str) -> None:
        coordinator = cls._coordinators.pop(drive_id, None)
        conn = coordinator.conn if coordinator else Database.connect()
        owns_conn = bool(coordinator and coordinator._owns_conn)
        if coordinator:
            await coordinator.close()
            if owns_conn:
                conn = Database.connect()
        with conn:
            conn.execute(
                "UPDATE pan115_runtime_state SET credential_valid = NULL, circuit_state = 'closed', "
                "circuit_until = NULL, updated_at = ? WHERE drive_id = ?",
                (utcnow().isoformat(), drive_id),
            )
        if coordinator is None:
            conn.close()

    @classmethod
    async def close_all(cls) -> None:
        coordinators = list(cls._coordinators.values())
        cls._coordinators.clear()
        for coordinator in coordinators:
            await coordinator.close()
