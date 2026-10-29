"""耗时采样的读取口。

只读一份进程内的聚合，不碰数据库，也不落盘——数据本身的说明在
`app/profiling.py`。这里刻意不做前端页面：它是排查期临时看的东西，
做成页面就得进导航、进文案规范，而结论拿到之后这个口就该撤掉。

想看的时候：

    GET  /api/v1/diagnostics/timings        取当前快照
    POST /api/v1/diagnostics/timings/reset  清零，重新开一个观察窗口

响应里还带一段 ``memory``：常驻内存的走势，用来分辨「就是这么大」和
「在往上爬」。

摘要每 5 分钟也会自己打进「运行日志」，不调接口也能看个大概。
"""

from typing import Any

from fastapi import APIRouter, HTTPException, Query

from app.profiling import TIMINGS, memory_probe
from app.loop_diagnostics import LOOP_SAMPLER, LoopSampleBusy


def create_router(_services: Any) -> APIRouter:
    router = APIRouter(prefix="/api/v1/diagnostics")

    @router.get("/timings")
    async def timings():
        # 不过 to_camel：字段名本来就是驼峰，而计时器名（pan115.wait.read）
        # 和桶名（10-50ms）是数据不是字段，转驼峰只会把它们弄坏。
        return {**TIMINGS.snapshot(), "memory": memory_probe.snapshot()}

    @router.post("/timings/reset")
    async def reset_timings():
        # 内存序列不清：它量的是进程从启动到现在涨没涨，按耗时的观察窗口
        # 截断反而会把趋势看丢。
        TIMINGS.reset()
        return {**TIMINGS.snapshot(), "memory": memory_probe.snapshot()}

    @router.post("/loop-sample")
    async def loop_sample(seconds: float = Query(30, ge=1, le=60)):
        """Explicit, short diagnostic; never captures credentials or variables."""
        try:
            return await LOOP_SAMPLER.sample(seconds)
        except LoopSampleBusy:
            raise HTTPException(409, "已有事件循环采样正在运行") from None

    return router
