import asyncio
from contextlib import nullcontext

import pytest

from app.services.agent_playback import AgentPlaybackService
from app.services.agent_playback_runtime import AgentPlaybackSupervisor


async def resolve(*_):
    raise AssertionError("health must not resolve playback")


def test_disabled_listener_never_constructs_a_server(monkeypatch):
    monkeypatch.delenv("AUTOMEDIA_AGENT_PLAYBACK_ENABLED", raising=False)
    monkeypatch.setattr("app.services.agent_playback_runtime.AuxiliaryServer",
                        lambda *_: pytest.fail("disabled listener opened a socket"))

    async def check():
        supervisor = AgentPlaybackSupervisor(resolve, lambda _: True)
        await supervisor.start()
        assert supervisor.status() == {"ready": True, "enabled": False, "lastError": None}
        await supervisor.stop()

    asyncio.run(check())


class FakeServer:
    def __init__(self, config):
        self.config = config
        self.started = False
        self.should_exit = False
        self.capture_signals = nullcontext

    async def serve(self):
        async with self.capture_signals():
            pass


def test_listener_and_agent_dependency_are_both_required(monkeypatch):
    monkeypatch.setenv("AUTOMEDIA_AGENT_PLAYBACK_ENABLED", "true")
    state = {"ready": True}

    async def ready(_):
        return state["ready"]

    class Server(FakeServer):
        async def serve(self):
            with self.capture_signals():
                async with self.config.app.router.lifespan_context(self.config.app):
                    self.started = True
                    while not self.should_exit:
                        await asyncio.sleep(.001)

    monkeypatch.setattr("app.services.agent_playback_runtime.AuxiliaryServer", Server)
    monkeypatch.setattr(AgentPlaybackService, "ready", ready)

    async def check():
        supervisor = AgentPlaybackSupervisor(resolve, lambda _: True)
        await supervisor.start()
        assert supervisor.status()["ready"]
        assert supervisor.server.config.access_log is False
        assert supervisor.server.config.proxy_headers is False
        service = supervisor.service
        state["ready"] = False
        await supervisor._check_agent()
        assert supervisor.status()["listenerReady"] and not supervisor.status()["ready"]
        state["ready"] = True
        await supervisor._check_agent()
        assert supervisor.status()["ready"]
        supervisor.monitor.cancel()
        await asyncio.sleep(0)
        assert not supervisor.status()["ready"]
        await supervisor.stop()
        assert service.client is None
        assert supervisor.task is None

    asyncio.run(check())


def test_bind_failure_cannot_report_ready_or_exit_process(monkeypatch):
    monkeypatch.setenv("AUTOMEDIA_AGENT_PLAYBACK_ENABLED", "true")

    class Server(FakeServer):
        async def serve(self):
            raise SystemExit(1)

    monkeypatch.setattr("app.services.agent_playback_runtime.AuxiliaryServer", Server)

    async def check():
        supervisor = AgentPlaybackSupervisor(resolve, lambda _: True)
        with pytest.raises(RuntimeError, match="启动失败"):
            await supervisor.start()
        assert not supervisor.status()["ready"]
        assert supervisor.status()["lastError"] == "SystemExit"
        assert supervisor.service is None

    asyncio.run(check())
