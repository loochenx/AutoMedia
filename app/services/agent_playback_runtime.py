"""Lifecycle supervision for the optional, separate Agent playback listener."""

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager, suppress
import logging

import uvicorn

from app.config import env_setting
from app.services.agent_playback import AgentPlaybackConfig, AgentPlaybackService, Limiter, Resolver


logger = logging.getLogger("agent_playback")


class AuxiliaryServer(uvicorn.Server):
    @contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield

    def install_signal_handlers(self) -> None:
        pass


class AgentPlaybackSupervisor:
    def __init__(self, resolver: Resolver, limiter: Limiter) -> None:
        self.resolver = resolver
        self.limiter = limiter
        self.enabled = False
        self.service: AgentPlaybackService | None = None
        self.server: uvicorn.Server | None = None
        self.task: asyncio.Task | None = None
        self.monitor: asyncio.Task | None = None
        self.agent_ready = False
        self.last_error: str | None = None

    async def start(self) -> None:
        self.last_error = None
        self.enabled = env_setting("AGENT_PLAYBACK_ENABLED").lower() in {"1", "true", "yes"}
        if not self.enabled:
            return
        origins = tuple(value.strip() for value in env_setting(
            "AGENT_MANAGED_REDIRECT_ORIGINS",
            "http://172.17.0.1:11580,http://192.168.0.4:11580",
        ).split(",") if value.strip())
        config = AgentPlaybackConfig(
            env_setting("AGENT_UPSTREAM_URL", "http://172.17.0.1:18097"),
            env_setting("AGENT_PUBLIC_HOST", "playback.example.invalid"),
            env_setting("AGENT_LAN_AUTHORITY", "192.168.0.4:8097"),
            origins,
        )
        self.service = AgentPlaybackService(config, resolver=self.resolver, limiter=self.limiter)
        self.server = AuxiliaryServer(uvicorn.Config(
            self.service.app, host="0.0.0.0", port=8098, log_level="warning",
            log_config=None, access_log=False, proxy_headers=False,
            timeout_graceful_shutdown=5,
        ))
        # The management listener owns process signals. Auxiliary listeners
        # must not intercept Docker's SIGTERM or log signed /f request paths.
        self.task = asyncio.create_task(self._serve(), name="agent-playback-listener")
        for _ in range(100):
            if self.task.done():
                await self.stop()
                raise RuntimeError("8098 Agent 播放服务启动失败")
            if self.server.started:
                await self._check_agent()
                self.monitor = asyncio.create_task(self._monitor(), name="agent-playback-health")
                return
            await asyncio.sleep(0.05)
        await self.stop()
        raise RuntimeError("8098 Agent 播放服务启动确认超时")

    async def _serve(self) -> None:
        try:
            assert self.server is not None
            await self.server.serve()
        except asyncio.CancelledError:
            raise
        except BaseException as exc:
            # Exception text may contain a signed URL. Only a safe type leaves
            # this boundary; operational state identifies the failed listener.
            self.last_error = type(exc).__name__
            logger.error("Agent playback listener stopped: %s", self.last_error)
        finally:
            self.agent_ready = False

    async def _check_agent(self) -> None:
        try:
            self.agent_ready = bool(self.service and await asyncio.wait_for(self.service.ready(), 3))
        except (TimeoutError, OSError):
            self.agent_ready = False

    async def _monitor(self) -> None:
        while True:
            await asyncio.sleep(10)
            await self._check_agent()

    async def stop(self) -> None:
        self.agent_ready = False
        if self.monitor:
            self.monitor.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await self.monitor
            self.monitor = None
        if self.server:
            self.server.should_exit = True
        if self.task and not self.task.done():
            try:
                await asyncio.wait_for(self.task, 7)
            except TimeoutError:
                self.task.cancel()
                with suppress(asyncio.CancelledError):
                    await self.task
        if self.service:
            await self.service.close()
        self.task = None
        self.server = None
        self.service = None

    def status(self) -> dict:
        if not self.enabled:
            return {"ready": True, "enabled": False, "lastError": None}
        listener_ready = bool(self.server and self.server.started and self.task and not self.task.done())
        monitor_ready = bool(self.monitor and not self.monitor.done())
        return {"ready": listener_ready and monitor_ready and self.agent_ready,
                "enabled": True, "listenerReady": listener_ready, "monitorReady": monitor_ready,
                "agentReady": self.agent_ready, "lastError": self.last_error}
