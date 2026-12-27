"""Connection reuse scoped to a service lifetime, never to an individual credential."""

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from http.cookiejar import DefaultCookiePolicy
from typing import Any

import anyio
import httpx


class _NoCookies(DefaultCookiePolicy):
    def set_ok(self, cookie: Any, request: Any) -> bool:
        # API callers supply credentials per request. Never inherit a Set-Cookie.
        return False


class ClientSlot:
    """One current route. Retired routes drain their outstanding requests."""

    def __init__(self) -> None:
        self._client: httpx.AsyncClient | None = None
        self._route: object = None
        self._users: dict[httpx.AsyncClient, int] = {}

    @asynccontextmanager
    async def borrow(
        self, route: object, factory: Callable[[], httpx.AsyncClient],
    ) -> AsyncIterator[httpx.AsyncClient]:
        old = None
        if self._client is None or self._route != route:
            client = factory()
            client.cookies.jar.set_policy(_NoCookies())
            old, self._client = self._client, client
            self._route = route
        else:
            client = self._client
        self._users[client] = self._users.get(client, 0) + 1
        try:
            if old is not None and old not in self._users:
                await old.aclose()
            yield client
        finally:
            self._users[client] -= 1
            if not self._users[client]:
                del self._users[client]
                if client is not self._client:
                    with anyio.CancelScope(shield=True):
                        await client.aclose()

    async def close(self) -> None:
        client, self._client = self._client, None
        self._route = None
        if client is not None and client not in self._users:
            await client.aclose()


# ASGI request tasks do not inherit context variables from lifespan. Scope
# these clients to its event loop; standalone scripts still close per call.
_slots: dict[asyncio.AbstractEventLoop, dict[str, ClientSlot]] = {}


@asynccontextmanager
async def service_clients() -> AsyncIterator[None]:
    loop = asyncio.get_running_loop()
    if loop in _slots:
        raise RuntimeError("HTTP clients already started")
    _slots[loop] = {}
    try:
        yield
    finally:
        await asyncio.gather(*(slot.close() for slot in _slots.pop(loop).values()))


@asynccontextmanager
async def service_client(
    name: str, proxy: str | None, factory: Callable[[], httpx.AsyncClient], *, reuse: bool = True,
) -> AsyncIterator[httpx.AsyncClient]:
    slots = _slots.get(asyncio.get_running_loop())
    if slots is None or not reuse:
        async with factory() as client:
            yield client
        return
    if name not in slots:
        slots[name] = ClientSlot()
    async with slots[name].borrow(proxy, factory) as client:
        yield client
