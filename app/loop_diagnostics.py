"""Bounded, opt-in event-loop sampling without locals, source text or payloads."""

from __future__ import annotations

import asyncio
from collections import Counter
from contextlib import suppress
import math
import os
import sys
import threading
import time


class LoopSampleBusy(ValueError):
    pass


class LoopSampler:
    INTERVAL = .025
    BLOCKED_AFTER = .1

    def __init__(self) -> None:
        self._lock = threading.Lock()

    async def sample(self, seconds: float = 30) -> dict:
        if not math.isfinite(seconds) or not .1 <= seconds <= 60:
            raise ValueError('sample_duration_invalid')
        if not self._lock.acquire(blocking=False):
            raise LoopSampleBusy('loop_sample_already_running')
        started = time.perf_counter()
        deadline = started + seconds
        owner = threading.get_ident()
        last_tick = [started]
        stopped = threading.Event()
        stacks: Counter[tuple[tuple[str, str, int], ...]] = Counter()
        gaps: list[float] = []
        observed = 0

        async def heartbeat() -> None:
            while not stopped.is_set():
                await asyncio.sleep(self.INTERVAL)
                now = time.perf_counter()
                gaps.append(max(0, now-last_tick[0]-self.INTERVAL))
                last_tick[0] = now

        def collect() -> None:
            nonlocal observed
            while not stopped.wait(self.INTERVAL) and time.perf_counter() < deadline:
                if time.perf_counter()-last_tick[0]-self.INTERVAL < self.BLOCKED_AFTER:
                    continue
                frame = sys._current_frames().get(owner)
                try:
                    trace: list[tuple[str, str, int]] = []
                    while frame is not None and len(trace) < 12:
                        # Code names and positions only: never inspect locals,
                        # format source lines or retain live frame references.
                        trace.append((os.path.basename(frame.f_code.co_filename), frame.f_code.co_name, frame.f_lineno))
                        frame = frame.f_back
                    if trace:
                        stacks[tuple(trace)] += 1
                        observed += 1
                finally:
                    del frame

        pulse = asyncio.create_task(heartbeat(), name='loop-sample-heartbeat')
        thread = threading.Thread(target=collect, name='automedia-loop-sampler', daemon=True)
        try:
            thread.start()
            await asyncio.sleep(seconds)
        finally:
            stopped.set()
            pulse.cancel()
            with suppress(asyncio.CancelledError):
                await pulse
            if thread.ident is not None:
                thread.join(timeout=1)
            self._lock.release()
        ordered = sorted(gaps)
        def percentile(value: float) -> float:
            return round(ordered[max(0, math.ceil(len(ordered)*value)-1)], 6) if ordered else 0
        return {
            'durationSeconds': round(time.perf_counter()-started, 3),
            'intervalSeconds': self.INTERVAL, 'sampleCount': len(gaps),
            'p50Seconds': percentile(.5), 'p95Seconds': percentile(.95),
            'p99Seconds': percentile(.99), 'maxSeconds': max(gaps, default=0),
            'blockedStackSamples': observed,
            'stacks': [
                {'count': count, 'frames': [{'file': f, 'function': n, 'line': line} for f, n, line in trace]}
                for trace, count in stacks.most_common(10)
            ],
            'scope': 'all_heartbeat_intervals_in_this_sample',
            'limitation': 'stack sampling requires the Python thread to acquire the GIL',
        }


LOOP_SAMPLER = LoopSampler()
