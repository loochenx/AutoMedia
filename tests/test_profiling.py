"""耗时采样的行为约束。

采样本身不能改变业务：关掉时一次都不该记，开着时也不该吞掉被计时代码
抛出的异常。剩下的用例盯的是两个容易做错的统计口径——滑窗只影响分位数
不影响累计量，以及迟滞探针的地板值。
"""

import asyncio
import itertools
import time
from typing import Sequence
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient

import app.main as main
import app.profiling as profiling
from app.profiling import (
    TIMINGS,
    EventLoopLagProbe,
    MemoryProbe,
    SummaryReporter,
    Timings,
    _SAMPLE_LIMIT,
    aspan,
    blocking_span,
    memory_probe,
    span,
)


def test_timer_separates_running_totals_from_the_sliding_window():
    """累计量看全程，分位数只看最近一段——两者不能互相污染。"""
    timings = Timings()
    for value in [0.001] * (_SAMPLE_LIMIT + 50):
        timings.record("slow", value)
    timings.record("slow", 9.0)

    timer = timings.snapshot()["timers"]["slow"]
    # count/total/max 从进程启动起累计，不受滑窗影响。
    assert timer["count"] == _SAMPLE_LIMIT + 51
    assert timer["maxSeconds"] == 9.0
    assert timer["totalSeconds"] > 9.0
    # 桶计数同理，两个量级各自落桶；空桶不进快照，省得刷屏。
    assert timer["buckets"]["<10ms"] == _SAMPLE_LIMIT + 50
    assert timer["buckets"]["5-30s"] == 1
    assert ">30s" not in timer["buckets"]
    # 分位数只认最近 _SAMPLE_LIMIT 个样本。
    assert timer["p50Seconds"] == 0.001


def test_snapshot_ranks_by_total_time_so_the_worst_offender_reads_first():
    timings = Timings()
    for _ in range(100):
        timings.record("cheap.but.frequent", 0.001)
    timings.record("rare.but.expensive", 30.0)

    names = list(timings.snapshot()["timers"])
    assert names[0] == "rare.but.expensive"

    lines = timings.summary_lines()
    assert lines[0].startswith("rare.but.expensive ×1")
    assert "cheap.but.frequent ×100" in lines[1]


def test_summary_lines_report_this_round_not_since_boot():
    """日志标题写着「最近 5 分钟」，次数和累计就得真的只算这一轮。"""
    timings = Timings()
    for _ in range(10):
        timings.record("steady", 1.0)
    baseline = timings.counters()

    # 第二轮只来了一次，不能再打成 ×11 / 累计 11s。
    timings.record("steady", 1.0)
    lines = timings.summary_lines(baseline=baseline)
    assert len(lines) == 1
    assert lines[0].startswith("steady ×1 累计1.0s")
    # max 收不进这一轮，仍然是启动至今——所以它必须留在行里，由调用方标口径。
    assert "max=1000ms" in lines[0]

    # 这一轮一次都没动过的计时器不占位置。
    assert timings.summary_lines(baseline=timings.counters()) == []


def test_summary_lines_survive_a_reset_between_rounds():
    """/diagnostics 可以重置计时器，基线会比现在还大——不能打出负数。"""
    timings = Timings()
    for _ in range(5):
        timings.record("steady", 1.0)
    baseline = timings.counters()

    timings.reset()
    timings.record("steady", 2.0)
    lines = timings.summary_lines(baseline=baseline)
    assert lines[0].startswith("steady ×1 累计2.0s")


def test_disabled_sampling_records_nothing_and_still_runs_the_body(monkeypatch):
    monkeypatch.setattr(TIMINGS, "enabled", False)
    ran = []
    with span("ignored"):
        ran.append("sync")
    assert ran == ["sync"]
    assert TIMINGS.snapshot()["timers"].get("ignored") is None


def test_a_failing_span_is_still_timed_and_still_raises(monkeypatch):
    """出错的调用最值得看耗时，不能因为抛异常就不记。"""
    monkeypatch.setattr(TIMINGS, "enabled", True)
    TIMINGS.reset()

    async def scenario():
        try:
            async with aspan("boom"):
                await asyncio.sleep(0)
                raise ValueError("上游拒绝")
        except ValueError as exc:
            return str(exc)
        return None

    assert asyncio.run(scenario()) == "上游拒绝"
    assert TIMINGS.snapshot()["timers"]["boom"]["count"] == 1
    TIMINGS.reset()


class _ScriptedClock:
    """把探针每一次唤醒的迟滞钉死，用来量地板本身。

    探针一次唤醒读两回表：睡前一回，睡醒一回。这里让第二回按脚本往前跳
    ``interval + lag``，于是 ``_run`` 算出来的迟滞就是脚本给的那个数，和
    机器忙不忙无关。
    """

    def __init__(self, interval: float, lags: Sequence[float]) -> None:
        self.interval = interval
        self.lags = itertools.cycle(lags)
        self.now = 1000.0
        self.slept = False

    def perf_counter(self) -> float:
        if not self.slept:
            self.slept = True
            return self.now
        self.slept = False
        self.now += self.interval + next(self.lags)
        return self.now


def test_lag_probe_only_reports_blocking_above_the_noise_floor(monkeypatch):
    """低于地板的迟滞不记，被同步代码占住的循环必须记。

    地板那一半原来是让探针在真实时钟上空转 0.1 秒，再断言一个样本都没
    有。那等于要求 10 次唤醒每一次的超时都不到 5 毫秒——同一台机器上跑
    着前端构建的时候，单次调度抖动就顶得破，测试跟着挂。可 FLOOR 没做错
    什么：5 毫秒对真实诊断是合理的门限，脆的是「绝对零样本」这个量法。

    改成用脚本时钟把迟滞写死，一次 1 毫秒一次 20 毫秒轮着来：记下来的必
    须全是 20 毫秒那些。这条和机器负载无关，还顺带守住了「减掉 interval」
    那步算术——漏掉它的话，1 毫秒那次会被当成 11 毫秒记进去。

    另一半仍然走真实时钟：真拿 time.sleep 把循环占住 80 毫秒，探针必须量
    得出来。这一半和地板差着一个数量级，不怕抖动。
    """

    monkeypatch.setattr(TIMINGS, "enabled", True)
    TIMINGS.reset()
    probe = EventLoopLagProbe(interval=0.001)
    monkeypatch.setattr(
        profiling, "time", _ScriptedClock(probe.interval, [0.001, 0.02]),
    )

    async def scripted():
        probe.start()
        await asyncio.sleep(0.05)
        await probe.stop()

    asyncio.run(scripted())
    noise = TIMINGS.snapshot()["timers"].get("loop.lag")
    assert noise, "每两次唤醒就该有一次 20 毫秒的迟滞被记下"
    # 最大值和均值都压在 20 毫秒上，就说明 1 毫秒那些一次都没进来。
    assert noise["maxSeconds"] == 0.02
    assert noise["avgSeconds"] == 0.02

    monkeypatch.setattr(profiling, "time", time)
    TIMINGS.reset()

    async def blocked():
        probe.start()
        await asyncio.sleep(0)
        # 同步 sleep 就是 SQLite 慢查询对事件循环的效果：谁都插不进来。
        time.sleep(0.08)
        await asyncio.sleep(0.02)
        await probe.stop()

    asyncio.run(blocked())
    lag = TIMINGS.snapshot()["timers"]["loop.lag"]
    assert lag["count"] >= 1
    assert lag["maxSeconds"] >= 0.05
    TIMINGS.reset()


def test_probes_are_inert_while_sampling_is_off(monkeypatch):
    monkeypatch.setattr(TIMINGS, "enabled", False)
    probe = EventLoopLagProbe(interval=0.01)
    reporter = SummaryReporter(interval=0.01)

    async def scenario():
        probe.start()
        reporter.start()
        assert probe.task is None
        assert reporter.task is None
        # 没起来的任务也要能安全地停。
        await probe.stop()
        await reporter.stop()

    asyncio.run(scenario())


def test_summary_reporter_writes_the_ranking_into_the_run_log(monkeypatch):
    monkeypatch.setattr(TIMINGS, "enabled", True)
    TIMINGS.reset()
    TIMINGS.record("pan115.wait.write", 3.0)
    reporter = SummaryReporter(interval=0.01)
    lines = []
    monkeypatch.setattr(
        "app.profiling.logger.info",
        lambda message, *args: lines.append(message % args),
    )

    async def scenario():
        reporter.start()
        await asyncio.sleep(0.05)
        await reporter.stop()

    asyncio.run(scenario())
    assert any("pan115.wait.write ×1" in line for line in lines)
    TIMINGS.reset()


def test_summary_reporter_labels_the_three_windows_and_carries_a_baseline(monkeypatch):
    """一行里三个统计量三种窗口，标题不写清楚就会被当成同一段时间。"""
    monkeypatch.setattr(TIMINGS, "enabled", True)
    TIMINGS.reset()
    TIMINGS.record("pan115.wait.write", 3.0)
    reporter = SummaryReporter(interval=0.01)
    lines = []
    monkeypatch.setattr(
        "app.profiling.logger.info",
        lambda message, *args: lines.append(message % args),
    )

    async def scenario():
        reporter.start()
        await asyncio.sleep(0.05)
        # 第二轮之前再来一次，看它打的是增量还是累计。
        TIMINGS.record("pan115.wait.write", 1.0)
        await asyncio.sleep(0.05)
        await reporter.stop()

    asyncio.run(scenario())
    assert lines, "至少要打出一轮"
    assert all("本轮增量" in line and "启动至今" in line for line in lines)
    # 累计 4s 的计时器，第二轮只该报这一轮新增的那 1 秒。
    assert any("pan115.wait.write ×1 累计1.0s" in line for line in lines)
    assert not any("累计4.0s" in line for line in lines)
    TIMINGS.reset()


def test_timings_api_is_authenticated_and_resettable(monkeypatch):
    monkeypatch.setattr(TIMINGS, "enabled", True)
    monkeypatch.setattr(main.services, "bootstrap", AsyncMock())

    async def no_redirect_server():
        return None

    monkeypatch.setattr(main, "run_redirect_server", no_redirect_server)
    with TestClient(main.app) as client:
        assert client.get("/api/v1/diagnostics/timings").status_code == 401

        login = client.post(
            "/api/v1/auth/login", json={"username": "automedia", "password": "correct-horse-battery-staple"}
        )
        assert login.status_code == 200
        csrf = login.json()["csrfToken"]

        TIMINGS.reset()
        TIMINGS.record("pipeline.pending_transfer", 2.5)
        body = client.get("/api/v1/diagnostics/timings").json()
        assert body["enabled"] is True
        # 计时器名带点号，不能被 to_camel 之类的字段名转换动过。
        assert body["timers"]["pipeline.pending_transfer"]["count"] == 1

        cleared = client.post(
            "/api/v1/diagnostics/timings/reset", headers={"X-CSRF-Token": csrf}
        )
        assert cleared.status_code == 200
        assert cleared.json()["timers"] == {}
        assert cleared.json()["sinceAt"] > body["sinceAt"]
    TIMINGS.reset()


def test_memory_probe_reports_a_trend_not_just_a_number(monkeypatch):
    """基线是多少不难估，会不会涨才是要查的——序列和增量都得在。"""
    monkeypatch.setattr(TIMINGS, "enabled", True)
    probe = MemoryProbe(interval=60.0)
    readings = iter([100.0, 104.0, 111.0])
    monkeypatch.setattr(probe, "read_rss_mb", lambda: next(readings))
    probe.source = "proc"

    assert probe.snapshot() == {"available": False}
    for _ in range(3):
        probe.sample()

    snapshot = probe.snapshot()
    assert snapshot["currentMB"] == 111.0
    assert snapshot["minMB"] == 100.0
    assert snapshot["peakMB"] == 111.0
    assert snapshot["growthMB"] == 11.0
    assert snapshot["trustworthyTrend"] is True
    assert len(snapshot["series"]) == 3


def test_memory_series_is_bounded_and_keeps_the_newest(monkeypatch):
    probe = MemoryProbe(interval=1.0)
    counter = iter(range(MemoryProbe.SERIES_LIMIT + 20))
    monkeypatch.setattr(probe, "read_rss_mb", lambda: float(next(counter)))
    probe.source = "proc"
    for _ in range(MemoryProbe.SERIES_LIMIT + 20):
        probe.sample()

    snapshot = probe.snapshot()
    assert len(snapshot["series"]) == MemoryProbe.SERIES_LIMIT
    assert snapshot["currentMB"] == float(MemoryProbe.SERIES_LIMIT + 19)
    # 峰值跨越滑窗，不能因为样本被挤掉就忘了。
    assert snapshot["peakMB"] == float(MemoryProbe.SERIES_LIMIT + 19)


def test_high_water_readings_are_flagged_as_an_untrustworthy_trend(monkeypatch):
    """ru_maxrss 只增不减，拿它当增长曲线读会误判成泄漏。"""
    probe = MemoryProbe()
    monkeypatch.setattr(probe, "read_rss_mb", lambda: 90.0)
    probe.source = "maxrss"
    probe.sample()
    assert probe.snapshot()["trustworthyTrend"] is False


def test_memory_probe_survives_a_platform_without_any_reading(monkeypatch):
    probe = MemoryProbe()
    monkeypatch.setattr(probe, "read_rss_mb", lambda: None)
    assert probe.sample() is None
    assert probe.snapshot() == {"available": False}


def test_timings_api_carries_the_memory_trend(monkeypatch):
    monkeypatch.setattr(TIMINGS, "enabled", True)
    monkeypatch.setattr(main.services, "bootstrap", AsyncMock())

    async def no_redirect_server():
        return None

    monkeypatch.setattr(main, "run_redirect_server", no_redirect_server)
    with TestClient(main.app) as client:
        client.post(
            "/api/v1/auth/login", json={"username": "automedia", "password": "correct-horse-battery-staple"}
        )
        body = client.get("/api/v1/diagnostics/timings").json()
        # lifespan 起了探针，第一个点在启动时就采了。
        assert body["memory"]["available"] is True
        assert body["memory"]["currentMB"] > 0
    memory_probe.series.clear()
    TIMINGS.reset()


def test_waiting_and_computing_are_told_apart_by_cpu_time(monkeypatch):
    """墙上时间一样长的两段，一段在等、一段在算，得能分开。

    ``loop.lag`` 报得出事件循环被占住了多久，报不出被谁占住。真去查的时候
    候选段的墙上时间都是几百毫秒，可等网络的几百毫秒对循环毫无影响，闷头
    算的几百毫秒才是把整个进程按住的那个。CPU 时间是唯一分得开的尺子。
    """
    monkeypatch.setattr(TIMINGS, "enabled", True)
    TIMINGS.reset()

    async def scenario():
        with blocking_span("waited"):
            await asyncio.sleep(0.05)
        with blocking_span("computed"):
            # 按 CPU 时钟烧够 50ms，而不是按墙上时间转 50ms。xdist 把每个核都占满时，
            # 这个进程转一圈墙上时间里可能有一半在排队，CPU 时间不到墙上的一半——
            # 那是调度器的事，不是这把尺子分不开，旧写法因此在并行下偶发红过。
            deadline = time.thread_time() + 0.05
            total = 0
            while time.thread_time() < deadline:
                total += 1
            return total

    assert asyncio.run(scenario()) > 0
    elapsed = {name: total for name, (_count, total) in TIMINGS.counters().items()}
    assert elapsed["waited"] >= 0.04
    assert elapsed["computed"] >= 0.04
    # 分界在这里：等的那段几乎不烧 CPU，算的那段实打实烧掉了几十毫秒。
    # 两条都只跟 CPU 时间比，机器再忙，排队只会拉长墙上时间，动不了这两个数。
    assert elapsed["waited.cpu"] < elapsed["waited"] / 2
    assert elapsed["computed.cpu"] >= 0.04
    assert elapsed["computed.cpu"] > elapsed["waited.cpu"] * 4
    TIMINGS.reset()


def test_disabled_sampling_skips_the_cpu_shadow_too(monkeypatch):
    """关掉采样时影子计时器也不能冒出来，否则「关掉」就不算数。"""
    monkeypatch.setattr(TIMINGS, "enabled", False)
    ran = []
    with blocking_span("quiet"):
        ran.append("sync")
    assert ran == ["sync"]
    timers = TIMINGS.snapshot()["timers"]
    assert timers.get("quiet") is None
    assert timers.get("quiet.cpu") is None
