"""耗时采样：进程内的聚合计时器，只回答「时间花在哪里」。

和 `app/log_buffer.py` 一样是纯内存的，没有表也没有迁移，进程重启一律清空。
这是有意的——采样是为了在真机上定位瓶颈，不是要长期留存的业务数据，
落盘反而会给本来就只有一个写者的 SQLite 再加一份无谓的写入。

四个埋点各自回答一个具体问题：

- ``pan115.wait`` / ``pan115.request``：等限速占了多少，真正的 HTTP 往返
  占了多少。两者的比值直接说明「慢」是风控策略决定的还是链路决定的。
- ``job.<kind>``：哪一类作业慢。
- ``pipeline.<state>``：流水线卡在哪个状态。
- ``loop.lag``：事件循环被同步代码阻塞了多久。SQLite 调用没有裹
  executor，一个慢查询会同时卡住 HTTP、worker 和 scheduler；这条是唯一
  能量化那个隐患的指标。
- ``memory``：常驻内存的走势。基线是多少不难估，难的是它涨不涨——
  稳定在某个值说明只是三方库的固定开销，一路往上才是要查的泄漏。

统计量分两套，因为两种问题的观察窗口不一样：分位数取最近若干个样本，看
「现在快不快」；桶计数从进程启动起累计，看「这一小时里卡过几次」。
"""

import asyncio
import logging
import os
import sys
import time
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime
from typing import Any, AsyncIterator, Dict, Iterator, List, Optional, Tuple

logger = logging.getLogger("profiling")

# 分位数只用来看当下的量级，多留样本并不会让判断更准，却要为每个计时器
# 常驻一份内存。256 个足够把 p50/p95 算稳。
_SAMPLE_LIMIT = 256

# 桶的上界（秒）。跨度要同时罩住毫秒级的 loop.lag 和分钟级的作业，
# 所以是对数式的疏密。
_BUCKET_BOUNDS: Tuple[float, ...] = (0.01, 0.05, 0.2, 1.0, 5.0, 30.0)
_BUCKET_LABELS: Tuple[str, ...] = (
    "<10ms", "10-50ms", "50-200ms", "0.2-1s", "1-5s", "5-30s", ">30s",
)


def _percentile(ordered: List[float], fraction: float) -> float:
    if not ordered:
        return 0.0
    index = int(round(fraction * (len(ordered) - 1)))
    return ordered[max(0, min(index, len(ordered) - 1))]


class _Timer:
    __slots__ = ("count", "total", "maximum", "samples", "buckets")

    def __init__(self) -> None:
        self.count = 0
        self.total = 0.0
        self.maximum = 0.0
        self.samples: List[float] = []
        self.buckets = [0] * len(_BUCKET_LABELS)

    def record(self, seconds: float) -> None:
        self.count += 1
        self.total += seconds
        if seconds > self.maximum:
            self.maximum = seconds
        self.samples.append(seconds)
        if len(self.samples) > _SAMPLE_LIMIT:
            # 定长滑窗。deque 更贴切，但这里要按值排序算分位数，
            # 每次快照都得先转成 list，反而是 list 直接切更省。
            del self.samples[:-_SAMPLE_LIMIT]
        for index, bound in enumerate(_BUCKET_BOUNDS):
            if seconds < bound:
                self.buckets[index] += 1
                break
        else:
            self.buckets[-1] += 1

    def snapshot(self) -> Dict[str, Any]:
        ordered = sorted(self.samples)
        return {
            "count": self.count,
            "totalSeconds": round(self.total, 3),
            "avgSeconds": round(self.total / self.count, 4) if self.count else 0.0,
            "p50Seconds": round(_percentile(ordered, 0.50), 4),
            "p95Seconds": round(_percentile(ordered, 0.95), 4),
            "maxSeconds": round(self.maximum, 4),
            "buckets": {
                label: value
                for label, value in zip(_BUCKET_LABELS, self.buckets, strict=False)
                if value
            },
        }


class Timings:
    """按名字聚合的计时器集合。

    没有加锁：所有写入都发生在同一个事件循环线程里，而 ``record`` 本身
    不含 await，不会被其它协程从中间切开。
    """

    def __init__(self, enabled: bool = True) -> None:
        self.enabled = enabled
        self.started_at = datetime.now().astimezone()
        self._timers: Dict[str, _Timer] = {}

    def record(self, name: str, seconds: float) -> None:
        if not self.enabled:
            return
        timer = self._timers.get(name)
        if timer is None:
            timer = self._timers[name] = _Timer()
        timer.record(seconds)

    def reset(self) -> None:
        self._timers.clear()
        self.started_at = datetime.now().astimezone()

    def snapshot(self) -> Dict[str, Any]:
        return {
            "enabled": self.enabled,
            "sinceAt": self.started_at.isoformat(),
            "timers": {
                name: timer.snapshot()
                for name, timer in sorted(
                    self._timers.items(), key=lambda item: -item[1].total
                )
            },
        }

    def counters(self) -> Dict[str, Tuple[int, float]]:
        """各计时器此刻的累计值，给要打增量的调用方存基线用。"""
        return {name: (timer.count, timer.total) for name, timer in self._timers.items()}

    def summary_lines(
        self,
        # 限制在这里是为了别让偶发的计时器把常看的那几个（``loop.lag``、
        # ``job.*``）挤出去，不是为了省字。排查期间一段会带一份 ``.cpu``
        # 影子计时器，项数翻倍，所以留得宽。
        limit: int = 20,
        baseline: Optional[Dict[str, Tuple[int, float]]] = None,
    ) -> List[str]:
        """按本轮耗时排序的可读摘要，进运行日志用。

        ``baseline`` 是上一轮的 :meth:`counters`。次数和累计打的是相对它的
        **增量**——日志说「最近 N 分钟」，这两个数就得真的只算这段时间。

        p50/p95 来自定长滑窗（最近 ``_SAMPLE_LIMIT`` 次），``maximum`` 是进程
        启动至今，两者都收窄不到这一轮。调用方必须在日志里写明这三种口径，
        否则一行里三个窗口混在一起，读的人会当成同一段时间。
        """
        base = baseline or {}
        rows = []
        for name, timer in self._timers.items():
            was_count, was_total = base.get(name, (0, 0.0))
            if timer.count < was_count:
                # 中途 reset 过，基线比现在还大；这一轮当从零算起。
                was_count, was_total = 0, 0.0
            delta_count = timer.count - was_count
            if not delta_count:
                # 这一轮没动过的计时器不占位置，它不属于「最近 N 分钟」。
                continue
            rows.append((name, timer, delta_count, timer.total - was_total))
        rows.sort(key=lambda row: -row[3])
        lines = []
        for name, timer, delta_count, delta_total in rows[:limit]:
            ordered = sorted(timer.samples)
            lines.append(
                f"{name} ×{delta_count} 累计{delta_total:.1f}s "
                f"p50={_percentile(ordered, 0.5) * 1000:.0f}ms "
                f"p95={_percentile(ordered, 0.95) * 1000:.0f}ms "
                f"max={timer.maximum * 1000:.0f}ms"
            )
        return lines


def _enabled_by_default() -> bool:
    # 采样本身的开销是一次 monotonic 加一次字典写，默认开着；
    # 真要排除它的干扰时可以关。
    return os.environ.get("MEDIAAUTO_PROFILING", "true").lower() not in {
        "0", "false", "no", "off",
    }


TIMINGS = Timings(enabled=_enabled_by_default())


@contextmanager
def span(name: str) -> Iterator[None]:
    if not TIMINGS.enabled:
        yield
        return
    started = time.perf_counter()
    try:
        yield
    finally:
        TIMINGS.record(name, time.perf_counter() - started)


@contextmanager
def blocking_span(name: str) -> Iterator[None]:
    """墙上时间之外再记一份 CPU 时间，用来分辨「在等」和「在算」。

    ``loop.lag`` 说得出事件循环被占住了多久，说不出被谁占住；光看墙上时间也
    答不了——同样是 400ms，等网络的那 400ms 对循环毫无影响，闷头算的那 400ms
    把整个进程按住了。两者之差就是分界：CPU 时间贴着墙上时间走的那一段才是
    元凶，差得远的那一段是清白的。

    ``thread_time`` 是整条线程的时钟，这一段让出去的工夫里别的协程烧掉的 CPU
    也会记到它头上。所以它是用来缩小范围的，不是精确到微秒的账本。

    ``with`` 里包一个 ``await`` 是有意的：要量的就是跨越挂起点的那一整段。
    """
    if not TIMINGS.enabled:
        yield
        return
    started = time.perf_counter()
    cpu_started = time.thread_time()
    try:
        yield
    finally:
        TIMINGS.record(name, time.perf_counter() - started)
        TIMINGS.record(f"{name}.cpu", time.thread_time() - cpu_started)


@asynccontextmanager
async def aspan(name: str) -> AsyncIterator[None]:
    if not TIMINGS.enabled:
        yield
        return
    started = time.perf_counter()
    try:
        yield
    finally:
        TIMINGS.record(name, time.perf_counter() - started)


class EventLoopLagProbe:
    """量事件循环的迟滞。

    每 ``interval`` 秒睡一次，实际睡过头的那部分就是循环在这段时间里被
    同步代码占住的时长——``asyncio.sleep`` 到点后必须等当前协程主动让出
    才轮得到它。这是从外部观察阻塞最省事的办法，不用给每处 SQLite 调用
    都套计时器。
    """

    INTERVAL = 0.1
    # 唤醒本身就有几毫秒的调度噪声，低于这个值的迟滞没有诊断价值，
    # 记进去只会把分位数压平。
    FLOOR = 0.005

    def __init__(self, interval: float = INTERVAL) -> None:
        self.interval = interval
        self.task: Optional[asyncio.Task] = None

    async def _run(self) -> None:
        while True:
            started = time.perf_counter()
            await asyncio.sleep(self.interval)
            lag = time.perf_counter() - started - self.interval
            if lag > self.FLOOR:
                TIMINGS.record("loop.lag", lag)

    def start(self) -> None:
        if not TIMINGS.enabled:
            return
        if self.task and not self.task.done():
            return
        self.task = asyncio.create_task(self._run(), name="profiling-loop-lag")

    async def stop(self) -> None:
        task, self.task = self.task, None
        if not task:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


class MemoryProbe:
    """常驻内存的采样。

    不引三方库：Linux 直接读 ``/proc/self/statm``，第二个字段就是 RSS 的
    页数。macOS 上没有这个文件，退回 ``ru_maxrss``——那是高水位，只增不
    减，看趋势会失真，所以快照里会标明数据来源，别拿它判断有没有泄漏。
    容器跑在 Linux 上，真正要看的是前一条路径。
    """

    INTERVAL_SECONDS = 60.0
    # 每分钟一个点，留两小时。再长的窗口对「今晚涨没涨」没有帮助，
    # 而这份序列是要跟着快照一起返回的。
    SERIES_LIMIT = 120

    def __init__(self, interval: float = INTERVAL_SECONDS) -> None:
        self.interval = interval
        self.task: Optional[asyncio.Task] = None
        self.series: List[Tuple[str, float]] = []
        self.peak_mb = 0.0
        self.source = "unavailable"

    def read_rss_mb(self) -> Optional[float]:
        try:
            with open("/proc/self/statm", "rb") as handle:
                pages = int(handle.read().split()[1])
            self.source = "proc"
            return pages * os.sysconf("SC_PAGE_SIZE") / (1024 * 1024)
        except (OSError, ValueError, IndexError):
            pass
        try:
            import resource

            raw = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            self.source = "maxrss"
            # Linux 报 KB，macOS/BSD 报字节。
            divisor = 1024 * 1024 if sys.platform == "darwin" else 1024
            return raw / divisor
        except (ImportError, OSError):
            return None

    def sample(self) -> Optional[float]:
        value = self.read_rss_mb()
        if value is None:
            return None
        self.peak_mb = max(self.peak_mb, value)
        self.series.append((datetime.now().astimezone().isoformat(), round(value, 1)))
        if len(self.series) > self.SERIES_LIMIT:
            del self.series[:-self.SERIES_LIMIT]
        return value

    def snapshot(self) -> Dict[str, Any]:
        if not self.series:
            return {"available": False}
        values = [value for _, value in self.series]
        return {
            "available": True,
            # maxrss 是高水位，只增不减；标出来免得把它当成增长曲线读。
            "source": self.source,
            "trustworthyTrend": self.source == "proc",
            "currentMB": values[-1],
            "minMB": min(values),
            "maxMB": max(values),
            "peakMB": round(self.peak_mb, 1),
            "growthMB": round(values[-1] - values[0], 1),
            "windowMinutes": round(len(values) * self.interval / 60),
            "series": [
                {"at": at, "rssMB": value} for at, value in self.series
            ],
        }

    async def _run(self) -> None:
        self.sample()
        while True:
            await asyncio.sleep(self.interval)
            self.sample()

    def start(self) -> None:
        if not TIMINGS.enabled:
            return
        if self.task and not self.task.done():
            return
        self.task = asyncio.create_task(self._run(), name="profiling-memory")

    async def stop(self) -> None:
        task, self.task = self.task, None
        if not task:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


class SummaryReporter:
    """定期把摘要打到运行日志，免得非要调接口才看得到。"""

    INTERVAL_SECONDS = 300

    def __init__(self, interval: float = INTERVAL_SECONDS) -> None:
        self.interval = interval
        self.task: Optional[asyncio.Task] = None
        # 上一轮的累计值。留着它，这一轮才打得出「最近 N 分钟」的增量。
        self.baseline: Dict[str, Tuple[int, float]] = {}

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(self.interval)
            lines = TIMINGS.summary_lines(baseline=self.baseline)
            self.baseline = TIMINGS.counters()
            memory = memory_probe.snapshot()
            if memory.get("available"):
                trend = (
                    f" 较 {memory['windowMinutes']} 分钟前 {memory['growthMB']:+.1f}MB"
                    if memory["trustworthyTrend"] else ""
                )
                lines.append(f"常驻内存 {memory['currentMB']:.0f}MB（峰值 {memory['peakMB']:.0f}MB）{trend}")
            if not lines:
                continue
            # 三个统计量三种窗口，口径必须写在标签里：只写「最近 N 分钟」，
            # 读的人会把 max 也当成这一轮出现的。
            logger.info(
                "耗时采样 · 最近 %d 分钟（次数与累计为本轮增量，p50/p95 取最近 %d 次采样，"
                "max 为启动至今）: %s",
                int(self.interval / 60),
                _SAMPLE_LIMIT,
                " | ".join(lines),
            )

    def start(self) -> None:
        if not TIMINGS.enabled:
            return
        if self.task and not self.task.done():
            return
        self.task = asyncio.create_task(self._run(), name="profiling-summary")

    async def stop(self) -> None:
        task, self.task = self.task, None
        if not task:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


lag_probe = EventLoopLagProbe()
memory_probe = MemoryProbe()
summary_reporter = SummaryReporter()
