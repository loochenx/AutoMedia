import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest

import app.services.pan115 as pan_module
from app.services.pan115 import (
    CloudFile,
    CloudProviderUnsupportedError,
    Pan115DirectoryResponseError,
    OpenListClient,
    Pan115AccessCodeError,
    Pan115Client,
    Pan115ShareInvalidError,
    Pan115ShareUncertainError,
    classify_share_failure,
    make_drive_client,
)
from app.services.pan115_qr import Pan115QRLogin


def reply(payload, status=200, headers=None):
    return httpx.Response(
        status,
        json=payload,
        headers=headers,
        request=httpx.Request("GET", "http://test.invalid"),
    )


def test_share_failure_classifier_and_file_model():
    assert classify_share_failure({"code": "expired"}) == "share_expired"
    assert classify_share_failure({"data": {"expired": True}}) == "share_expired"
    assert classify_share_failure({"cancelled": True}) == "share_cancelled"
    assert classify_share_failure({"message": "分享已取消"}) == "share_cancelled"
    assert classify_share_failure({"message": "访问码错误"}) == "access_code_invalid"
    assert classify_share_failure({"message": "参数异常"}) == "share_unavailable_uncertain"
    assert CloudFile("1", "a", "/a", 2, False).to_dict()["isDirectory"] is False


def test_share_receive_uses_compatible_payload_and_treats_duplicate_as_success(monkeypatch):
    client = Pan115Client("drive-share-payload", "115", {"cookie": "UID=test"})
    captured = {}

    async def request(method, url, **kwargs):
        captured.update({"method": method, "url": url, **kwargs})
        return reply({"state": True})

    monkeypatch.setattr(client, "_request", request)
    asyncio.run(client.share_receive("share-code", "1234", "target-cid"))
    assert captured["method"] == "POST"
    assert captured["url"] == "https://webapi.115.com/share/receive"
    assert captured["data"] == {
        "share_code": "share-code",
        "receive_code": "1234",
        "cid": "target-cid",
        "is_check": "0",
    }

    async def duplicate_request(*_args, **_kwargs):
        return reply({"state": False, "errno": 4100024})

    monkeypatch.setattr(client, "_request", duplicate_request)
    asyncio.run(client.share_receive("share-code", "1234", "target-cid"))


def test_pan115_read_write_and_share_surface(monkeypatch):
    client = Pan115Client("drive", "115", {"cookie": "UID=test"})

    async def request(method, url, **kwargs):
        if url.endswith("/files/getid"):
            return reply({"state": True, "id": "cid"})
        if url == "https://webapi.115.com/files":
            return reply({
                "state": True,
                "data": [
                    {"fid": "f1", "n": "video.mkv", "s": "12", "file_type": "1", "pc": "pc1"},
                    {"cid": "d1", "n": "目录", "file_type": "0", "pid": "0"},
                ],
                "path": [{"cid": "0", "name": "根目录"}],
            })
        if url.endswith("/files/search"):
            return reply({"state": True, "data": [{
                "fid": "f2", "fn": "search.mkv", "fs": "20",
                "path": "/search.mkv", "fc": "1", "pc": "pc2",
            }]})
        if url.endswith("/download_url_with_pc"):
            return reply({"state": True, "data": {"url": "https://download.invalid/file"}})
        if url.endswith("/files/get_dir"):
            return reply({"state": True, "data": {"files": [{
                "file_id": "f3", "file_name": "tree.mkv", "file_size": "30",
                "is_dir": False, "pick_code": "pc3",
            }]}})
        if url.endswith("/files/add"):
            return reply({"state": True, "cid": "new-cid"})
        if url.endswith("/share/snap"):
            return reply({"state": True})
        if url.endswith("/share/receive"):
            return reply({"state": True})
        if "add_task_url" in url:
            return reply({"state": True})
        if url.endswith("/share/send"):
            return reply({"state": True, "data": {"share_url": "https://115.com/s/new"}})
        if url.endswith("/files/index_info"):
            return reply({"state": True})
        return reply({"state": True})

    monkeypatch.setattr(client, "_request", request)
    listed = asyncio.run(client.list("/Media"))
    assert [(item.name, item.is_directory) for item in listed] == [
        ("video.mkv", False), ("目录", True)
    ]
    folders = asyncio.run(client.folders())
    assert folders["folders"][0]["cid"] == "d1"
    assert asyncio.run(client.search("video"))[0].pickcode == "pc2"
    assert asyncio.run(client.direct_link("pc", "/x")) == "https://download.invalid/file"
    assert asyncio.run(client.export_tree("/Media"))[0].name == "tree.mkv"
    assert asyncio.run(client.get_dir_id("/Media")) == "cid"
    assert asyncio.run(client.mkdir("0", "Media")) == "new-cid"
    assert asyncio.run(client.ensure_dir_id("/Media")) == "cid"
    asyncio.run(client.rename_file("f1", "renamed.mkv"))
    asyncio.run(client.move_file_id("f1", "cid"))
    asyncio.run(client.share_receive("share", "1234", "cid"))
    assert asyncio.run(client.validate_share("https://115.com/s/share?password=1234"))["state"] == "ok"
    shared = asyncio.run(client.offload("https://115.com/s/share?password=1234", "/tmp"))
    assert shared["type"] == "share"
    assert asyncio.run(client.offload("magnet:?xt=test", "/tmp")) is None
    asyncio.run(client.move("/a", "/b"))
    asyncio.run(client.copy("/a", "/b"))
    asyncio.run(client.delete("/a"))
    asyncio.run(client.recycle("/a"))
    assert asyncio.run(client.share("/a")) == "https://115.com/s/new"
    assert asyncio.run(client.ping()) is True
    assert client._apply_cookie({})["Cookie"] == "UID=test"
    assert Pan115Client._share_credentials("code115://abc?pwd=4321") == ("abc", "4321")


def test_pan115_failure_paths_and_directory_creation(monkeypatch):
    client = Pan115Client("drive-fail", "115", {})
    monkeypatch.setattr(client.guard, "invalidate_cache", lambda *_args: None)
    responses = iter([
        reply({"state": False, "message": "不存在"}),
        reply({"state": False, "message": "不存在"}),
        reply({"state": True, "cid": "a"}),
        reply({"state": False, "message": "不存在"}),
        reply({"state": True, "cid": "b"}),
    ])
    monkeypatch.setattr(client, "_request", AsyncMock(side_effect=lambda *_a, **_k: next(responses)))
    assert asyncio.run(client.ensure_dir_id("/a/b")) == "b"

    async def invalid_request(_method, url, **_kwargs):
        if url.endswith("/share/receive") or url.endswith("/share/snap"):
            return reply({"state": False, "message": invalid_request.message})
        if url.endswith("/download_url_with_pc"):
            return reply({"state": False, "message": "failed"})
        if url.endswith("/files/index_info"):
            raise RuntimeError("offline")
        return reply({"state": False, "message": "failed"})

    monkeypatch.setattr(client, "_request", invalid_request)
    for message, exc in [
        ("访问码错误", Pan115AccessCodeError),
        ("分享已过期", Pan115ShareInvalidError),
        ("参数异常", Pan115ShareUncertainError),
    ]:
        invalid_request.message = message
        with pytest.raises(exc):
            asyncio.run(client.share_receive("share", "", "0"))
        with pytest.raises(exc):
            asyncio.run(client.validate_share("https://115.com/s/share"))
    invalid_request.message = "未知拒绝"
    async def coded_unknown_request(*_args, **_kwargs):
        return reply({"state": False, "errno": 500123})
    monkeypatch.setattr(client, "_request", coded_unknown_request)
    with pytest.raises(Pan115ShareUncertainError, match="500123"):
        asyncio.run(client.share_receive("share", "", "0"))
    with pytest.raises(Exception):
        asyncio.run(client.direct_link("pc", "/x"))
    assert asyncio.run(client.ping()) is False


@pytest.mark.parametrize("payload, expected", [
    ({"state": True, "id": "top-id"}, "top-id"),
    ({"state": True, "cid": "top-cid"}, "top-cid"),
    ({"state": True, "file_id": "top-file-id"}, "top-file-id"),
    ({"state": True, "data": {"cid": "nested-cid"}}, "nested-cid"),
])
def test_directory_id_accepts_115_response_shapes(monkeypatch, payload, expected):
    client = Pan115Client(f"drive-directory-{expected}", "115", {})
    monkeypatch.setattr(client, "_request", AsyncMock(return_value=reply(payload)))
    assert asyncio.run(client.get_dir_id("/Media/剧集")) == expected


def test_directory_format_error_never_creates_a_path(monkeypatch):
    client = Pan115Client("drive-directory-format", "115", {})
    request = AsyncMock(return_value=reply({"state": True, "data": {}}))
    monkeypatch.setattr(client, "_request", request)
    with pytest.raises(Pan115DirectoryResponseError) as caught:
        asyncio.run(client.ensure_dir_id("/Media/剧集"))
    assert caught.value.code == "directory_response_invalid"
    assert str(caught.value) == "115 目录响应格式异常"
    assert request.await_count == 1


def test_directory_already_exists_is_re_read_before_continuing(monkeypatch):
    client = Pan115Client("drive-directory-exists", "115", {})
    monkeypatch.setattr(client.guard, "invalidate_cache", lambda *_args: None)
    responses = iter([
        reply({"state": False, "message": "不存在"}),
        reply({"state": False, "message": "不存在"}),
        reply({"state": False, "message": "目录已存在"}),
        reply({"state": True, "data": {"file_id": "existing-cid"}}),
    ])
    request = AsyncMock(side_effect=lambda *_args, **_kwargs: next(responses))
    monkeypatch.setattr(client, "_request", request)
    assert asyncio.run(client.ensure_dir_id("/Media")) == "existing-cid"
    assert request.await_count == 4


class FakeOpenListHTTP:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def get(self, url, **kwargs):
        if url.endswith("/fs/list"):
            path = kwargs["params"]["path"]
            content = (
                [{"id": "folder", "name": "folder", "size": 0, "is_dir": True}]
                if path == "/mapped"
                else [{"id": "file", "name": "file.mkv", "size": 10, "is_dir": False}]
            )
            return reply({"data": {"content": content}})
        if url.endswith("/fs/search"):
            return reply({"data": [{
                "path": "/file.mkv", "name": "file.mkv", "size": 10, "is_dir": False
            }]})
        if url.endswith("/fs/get"):
            return reply({"data": {"raw": {"url": "https://raw.invalid"}}})
        raise AssertionError(url)


def test_openlist_surface_and_factory(monkeypatch):
    monkeypatch.setattr(pan_module, "get_httpx_client", lambda _proxy=None: FakeOpenListHTTP())
    client = OpenListClient(
        "open", "OpenList",
        {"baseURL": "http://open.invalid/", "token": "token", "pathMap": {"/Media": "/mapped"}},
    )
    assert client._mapped("/Media/a") == "/mapped/a"
    assert asyncio.run(client.list("/Media"))[0].is_directory
    assert asyncio.run(client.search("file"))[0].name == "file.mkv"
    assert asyncio.run(client.direct_link("", "/file.mkv")) == "https://raw.invalid"
    assert len(asyncio.run(client.export_tree("/Media"))) == 2
    assert asyncio.run(client.ping()) is True
    for operation, args in [
        (client.move, ("/a", "/b")),
        (client.copy, ("/a", "/b")),
        (client.delete, ("/a",)),
        (client.recycle, ("/a",)),
        (client.share, ("/a",)),
        (client.offload, ("magnet:x", "/a")),
    ]:
        with pytest.raises(CloudProviderUnsupportedError):
            asyncio.run(operation(*args))
    assert isinstance(make_drive_client({"id": "1", "name": "x", "kind": "pan115"}, {}), Pan115Client)
    assert isinstance(make_drive_client({"id": "2", "name": "x", "kind": "openlist"}, {}), OpenListClient)
    with pytest.raises(ValueError):
        make_drive_client({"id": "3", "name": "x", "kind": "bad"}, {})


def test_qr_status_token_and_cookie_exchange(monkeypatch):
    assert Pan115QRLogin._extract_scan_status({"state": True, "code": 0, "data": {"status": 1}}) == 1
    assert Pan115QRLogin._extract_scan_status({"state": True, "code": 0, "data": "2"}) == 2
    assert Pan115QRLogin._extract_scan_status({"data": "bad"}) == 0
    assert Pan115QRLogin._extract_scan_status([]) == 0

    async def qr_request(method, url, _proxy=None, **_kwargs):
        if url.endswith("/token/"):
            return reply({"state": True, "data": {"uid": "u", "time": 1, "sign": "s"}})
        if "/status/" in url:
            return reply({"state": True, "code": 0, "data": {"status": qr_request.status}})
        if "/login/qrcode/" in url:
            return reply(
                {"state": True, "data": {"cookie": {"UID": "uid", "CID": "cid"}}},
                headers={"set-cookie": "SEID=seid; Path=/"},
            )
        raise AssertionError((method, url))

    monkeypatch.setattr(Pan115QRLogin, "_request", qr_request)
    token = asyncio.run(Pan115QRLogin.get_token())
    assert token["uid"] == "u" and "qrcode" in token["qrcodeUrl"]
    qr_request.status = 1
    assert asyncio.run(Pan115QRLogin.poll_status_only("u", 1, "s"))["status"] == "scanned"
    qr_request.status = 2
    assert asyncio.run(Pan115QRLogin.poll_status_only("u", 1, "s"))["status"] == "confirmed"
    exchanged = asyncio.run(Pan115QRLogin.exchange_cookie("u", 1, "s"))
    assert "UID=uid" in exchanged["cookie"] and "SEID=seid" in exchanged["cookie"]
