"""Offline registration, receipt and revocation boundaries; no archive, peer or provider I/O."""
import asyncio
import base64
from datetime import UTC, datetime, timedelta
from hashlib import sha1, sha256
import json
import os
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.services import registered_torrent as service

INFO = b"d6:lengthi100e4:name17:Show.S01E01.x.avi12:piece lengthi16384e6:pieces20:" + b"p" * 20 + b"e"
RAW = b"d4:info" + INFO + b"e"
HASH = sha1(INFO, usedforsecurity=False).hexdigest()
MAGNET = "magnet:?xt=urn:btih:" + HASH
ENCODED = base64.b64encode(RAW).decode()


@pytest.fixture
def setup_grant(tmp_path, monkeypatch):
    sub = str(uuid4())
    path = tmp_path / "torrent-archive-grant.json"
    values = dict(subscriptionId=sub, infoHash=HASH, fileSha256=sha256(RAW).hexdigest(),
                  url="https://archive.example.com/media/item.torrent",
                  expiresAt=(datetime.now(UTC) + timedelta(minutes=10)).isoformat())
    def save(**updates):
        path.write_text(json.dumps(values | updates))
        path.chmod(0o600)
    save()
    fetch = AsyncMock(return_value=RAW)
    monkeypatch.setattr(service, "read_enclosure", fetch)
    monkeypatch.setattr(service.AppPaths, "ROOT", tmp_path)
    monkeypatch.setattr(service, "_attempts", {})
    return sub, path, save, fetch


def test_success_and_singleflight(setup_grant):
    sub, _, _, fetch = setup_grant
    async def run():
        entered, release = asyncio.Event(), asyncio.Event()
        async def read(url):
            assert str(url) == "https://archive.example.com/media/item.torrent"
            entered.set()
            await release.wait()
            return RAW
        fetch.side_effect = read
        assert service.registered_torrent_cached(sub, MAGNET) is None
        first = asyncio.create_task(service.lookup_registered_torrent(sub, MAGNET))
        await entered.wait()
        assert service.registered_torrent_cached(sub, MAGNET) is None
        waiter = asyncio.create_task(service.lookup_registered_torrent(sub, MAGNET))
        await asyncio.sleep(0)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        second = asyncio.create_task(service.lookup_registered_torrent(sub, MAGNET))
        release.set()
        expected = {"torrentMetadata": ENCODED, "sourceHost": "archive.example.com"}
        assert await first == await second == expected
        assert service.registered_torrent_cached(sub, MAGNET) == ENCODED
        assert service.registered_torrent_cached(sub, MAGNET + "&xl=99") is None
        assert await service.lookup_registered_torrent(sub, MAGNET) == expected
        assert service.registered_torrent_is_current(sub, MAGNET, ENCODED)
        assert not service.registered_torrent_is_current(sub, MAGNET, ENCODED[:-2])
        assert not service.registered_torrent_is_current(sub, MAGNET + "&xl=99", ENCODED)
        with pytest.raises(ValueError, match="未能核验"):
            await service.lookup_registered_torrent(sub, MAGNET + "&xl=99")
        fetch.assert_awaited_once()
    asyncio.run(run())


@pytest.mark.parametrize("updates", [
    {"subscriptionId": "another"}, {"infoHash": "0" * 40}, {"fileSha256": "not-a-hash"},
    {"extra": "no"}, {"expiresAt": "2000-01-01T00:00:00Z"}, {"expiresAt": "2099-01-01T00:00:00Z"},
    {"url": "https://archive.example.com/media/item.torrent?q=1"},
    {"url": "https://user@archive.example.com/media/item.torrent"},
    {"url": "https://archive.example.com/media/item.torrent#section"},
    {"url": "https://archive.example.com/media/"}, {"url": "https://127.0.0.1/media/file.torrent"},
    {"url": "https://test.local/media/file.torrent"},
])
def test_grant_must_be_exact(setup_grant, updates):
    sub, _, save, fetch = setup_grant
    save(**updates)
    assert asyncio.run(service.lookup_registered_torrent(sub, MAGNET)) is None
    assert not service.registered_torrent_is_current(sub, MAGNET, ENCODED)
    fetch.assert_not_awaited()


@pytest.mark.parametrize("case", ["missing", "symlink", "hardlink", "fifo", "oversize", "duplicate", "mode"])
def test_bad_files_fail_closed(setup_grant, case):
    sub, path, _, fetch = setup_grant
    other = path.with_name("other")
    if case == "missing":
        path.unlink()
    elif case == "symlink":
        path.rename(other)
        path.symlink_to(other)
    elif case == "hardlink":
        os.link(path, other)
    elif case == "fifo":
        path.unlink()
        os.mkfifo(path)
    elif case == "oversize":
        path.write_bytes(b" " * 4097)
    elif case == "duplicate":
        path.write_text(path.read_text().replace("{", '{"subscriptionId": "wrong", ', 1))
    else:
        path.chmod(0o644)
    assert asyncio.run(service.lookup_registered_torrent(sub, MAGNET)) is None
    fetch.assert_not_awaited()


@pytest.mark.parametrize("case", ["wrong-sha", "wrong-btih", "absent", "busy"])
def test_failed_request_never_retried(setup_grant, case):
    sub, _, save, fetch = setup_grant
    if case == "wrong-sha":
        save(fileSha256="0" * 64)
    elif case == "wrong-btih":
        raw = RAW.replace(b"Show", b"Film")
        save(fileSha256=sha256(raw).hexdigest())
        fetch.return_value = raw
    elif case == "absent":
        fetch.return_value = None
    else:
        fetch.side_effect = service.EnclosureSourceBusy()
    for _ in range(2):
        with pytest.raises(ValueError, match="未能核验"):
            asyncio.run(service.lookup_registered_torrent(sub, MAGNET))
    fetch.assert_awaited_once()


def test_revoke_during_fetch_and_before_confirmation(setup_grant):
    sub, path, save, fetch = setup_grant
    async def revoke(_url):
        path.unlink()
        return RAW
    fetch.side_effect = revoke
    assert asyncio.run(service.lookup_registered_torrent(sub, MAGNET)) is None
    assert not service.registered_torrent_is_current(sub, MAGNET, ENCODED)
    assert service.registered_torrent_cached(sub, MAGNET) is None
    save()
    assert service.registered_torrent_is_current(sub, MAGNET, ENCODED)
    save(fileSha256="0" * 64)
    assert not service.registered_torrent_is_current(sub, MAGNET, ENCODED)
    assert not service.registered_torrent_is_current(str(uuid4()), MAGNET, ENCODED)
    fetch.assert_awaited_once()


def test_scope_and_magnet_and_stale_grant(setup_grant):
    sub, path, _, fetch = setup_grant
    for key, url in [(str(uuid4()), MAGNET), (sub, "not a magnet"), (sub, MAGNET[:-4] + "0000")]:
        assert asyncio.run(service.lookup_registered_torrent(key, url)) is None
    os.utime(path, (10_000, 10_000))
    assert asyncio.run(service.lookup_registered_torrent(sub, MAGNET)) is None
    fetch.assert_not_awaited()


def test_cancel_first_attempt_never_restarts_network(setup_grant):
    sub, _, _, fetch = setup_grant
    async def scenario():
        started = asyncio.Event()
        async def read(_url):
            started.set()
            await asyncio.Event().wait()
        fetch.side_effect = read
        first = asyncio.create_task(service.lookup_registered_torrent(sub, MAGNET))
        await started.wait()
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        with pytest.raises(ValueError, match="未能核验"):
            await service.lookup_registered_torrent(sub, MAGNET)
        assert service.registered_torrent_cached(sub, MAGNET) is None
    asyncio.run(scenario())
    fetch.assert_awaited_once()
