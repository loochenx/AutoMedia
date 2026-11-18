"""The temporary probe identifies blocking code and releases its resources."""

import asyncio
import json
import threading
import time

import pytest

from app.loop_diagnostics import LoopSampler, LoopSampleBusy


def test_loop_sample_sees_blocking_frame_without_collecting_local_secrets():
    async def run():
        sampler = LoopSampler()
        async def block_with_private_data():
            private_password = 'never-export-this-credential-5927'
            await asyncio.sleep(.08)
            time.sleep(.22)
            assert private_password
        blocker = asyncio.create_task(block_with_private_data())
        result = await sampler.sample(.45)
        await blocker
        return result
    result = asyncio.run(run())
    assert result['sampleCount'] > 0 and result['maxSeconds'] > .15
    assert result['blockedStackSamples'] > 0
    assert any(frame['function'] == 'block_with_private_data' for trace in result['stacks'] for frame in trace['frames'])
    assert 'never-export-this-credential' not in json.dumps(result)
    assert not any(t.name == 'automedia-loop-sampler' for t in threading.enumerate())


def test_cancellation_closes_sampler_and_allows_next_capture():
    async def run():
        sampler = LoopSampler()
        task = asyncio.create_task(sampler.sample(30))
        await asyncio.sleep(.05)
        with pytest.raises(LoopSampleBusy):
            await sampler.sample(.1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return await sampler.sample(.1)
    assert asyncio.run(run())['sampleCount'] > 0
    assert not any(t.name == 'automedia-loop-sampler' for t in threading.enumerate())


@pytest.mark.parametrize('seconds', [0, -.1, float('inf'), float('nan'), 61])
def test_invalid_duration_cannot_start_a_thread(seconds):
    with pytest.raises(ValueError):
        asyncio.run(LoopSampler().sample(seconds))
