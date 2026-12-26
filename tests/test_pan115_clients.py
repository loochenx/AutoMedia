import asyncio
import base64
from unittest.mock import AsyncMock

import httpx
import pytest

import app.services.pan115 as pan_module
from app.services.pan115 import (
    Pan115DirectLinkError,
    Pan115FileGoneError,
    Pan115OfflineRejectedError,
    CloudFile,
    Pan115DirectoryResponseError,
    Pan115DirectoryError,
    Pan115AccessCodeError,
    Pan115Client,
    Pan115ShareNotReceivableError,
    Pan115ShareReceiveRejectedError,
    Pan115ShareInvalidError,
    Pan115ShareUncertainError,
    OfflineTaskOutput,
    classify_share_failure,
    parse_offline_response,
    parse_share_receive_response,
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
    # 115 用 4100012 说「请输入访问码」。缺码和错码是同一件事：这条链接现在用
    # 不了，得先把码补对——别再当成含糊拒绝，让人去查一个不存在的分享故障。
    assert classify_share_failure(
        {"errno": 4100012, "error": "请输入访问码"},
    ) == "access_code_invalid"
    assert classify_share_failure({"message": "参数异常"}) == "share_unavailable_uncertain"


def test_offline_response_parser_keeps_task_identity_and_state():
    result = parse_offline_response(
        {"state": True, "data": {"task_id": "task-1", "status": 12, "progress": 18}},
        "ed2k", "cid-1",
    )
    assert result["accepted"] is True
    assert result["state"] == "pending"
    assert result["providerReceiveId"] == "task-1"
    assert result["providerProgress"] == 18


def test_offline_task_status_reads_running_and_completed_shapes(monkeypatch):
    client = Pan115Client("drive", "115", {"cookie": "UID=test"})
    responses = iter([
        reply({"state": True, "tasks": [{"task_id": "task-1", "status": 12, "percent": 40}]}),
        reply({"state": True, "tasks": [{"task_id": "task-1", "status": 11}]}),
    ])

    async def request(*_args, **_kwargs):
        return next(responses)

    monkeypatch.setattr(client, "_request", request)
    running = asyncio.run(client.offline_task_status("task-1"))
    completed = asyncio.run(client.offline_task_status("task-1"))
    assert running["state"] == "pending"
    assert running["providerProgress"] == 40
    assert completed["state"] == "completed"
    assert CloudFile("1", "a", "/a", 2, False).to_dict()["isDirectory"] is False


@pytest.mark.parametrize("second_status, duplicate", [(2, False), (12, False), (2, True)])
def test_offline_task_output_uses_paginated_original_receipt(monkeypatch, second_status, duplicate):
    client = Pan115Client("offline-original-output", "115", {})
    original = {"info_hash": "receipt", "wp_path_id": "40", "add_time": 1760000000,
                "status": second_status, "file_id": "430", "size": 123}
    previous = original if duplicate else {**original, "add_time": 1750000000}
    requests = []
    async def request(method, _url, **kwargs):
        page = int(kwargs["params"]["page"])
        requests.append(page)
        assert method == "GET" and kwargs["bypass_cache"]
        return reply({"state": True, "page": page, "page_count": 2, "tasks": [
            previous if page == 1 else original,
        ]})
    monkeypatch.setattr(client, "_request", request)
    if second_status == 2 and not duplicate:
        assert asyncio.run(client.offline_task_output("receipt", "40", "1760000000")) == OfflineTaskOutput("430", 123)
    else:
        with pytest.raises(ValueError, match="未确认完成|唯一"):
            asyncio.run(client.offline_task_output("receipt", "40", "1760000000"))
    assert requests == [1, 2]


@pytest.mark.parametrize("change", [None, "repeat", "total", "directory"])
def test_scoped_listing_requires_consistent_pages(monkeypatch, change):
    client = Pan115Client("scoped-file-pages", "115", {})
    lookup = AsyncMock(return_value="40")
    monkeypatch.setattr(client, "_get_dir_id", lookup)
    offsets = []
    async def request(method, _url, **kwargs):
        offset = int(kwargs["params"]["offset"])
        offsets.append(offset)
        assert method == "GET" and kwargs["bypass_cache"] and kwargs["params"]["cid"] == "40"
        file_id = offset + 1 if change != "repeat" else 1
        return reply({"state": True, "count": 3 if change == "total" and offset else 2,
                      "cid": "88" if change == "directory" and offset else "40", "offset": offset,
                      "data": [{"fid": str(file_id), "cid": "40", "n": f"{file_id}.mkv", "s": 1, "pc": "file"}]})
    monkeypatch.setattr(client, "_request", request)
    if change:
        with pytest.raises(Pan115DirectoryError):
            asyncio.run(client.list_bound_directory("/original", "40", max_items=100))
    else:
        files = asyncio.run(client.list_bound_directory("/original", "40", max_items=100))
        assert [item.id for item in files] == ["1", "2"]
    assert offsets == [0, 1]
    lookup.assert_awaited_once_with("/original", fresh=True)


def test_share_receive_uses_compatible_payload_and_marks_duplicate_for_reconciliation(monkeypatch):
    client = Pan115Client("drive-share-payload", "115", {"cookie": "UID=test"})
    captured = {}

    async def request(method, url, **kwargs):
        captured.update({"method": method, "url": url, **kwargs})
        return reply({"state": True})

    monkeypatch.setattr(client, "_request", request)
    accepted = asyncio.run(client.share_receive("share-code", "1234", "target-cid"))
    assert accepted["state"] == "pending"
    assert captured["method"] == "POST"
    assert captured["url"] == "https://webapi.115.com/share/receive"
    assert captured["data"] == {
        "share_code": "share-code",
        "receive_code": "1234",
        "cid": "target-cid",
    }

    async def duplicate_request(*_args, **_kwargs):
        return reply({"state": False, "errno": 4100024})

    monkeypatch.setattr(client, "_request", duplicate_request)
    duplicate = asyncio.run(client.share_receive("share-code", "1234", "target-cid"))
    assert duplicate["duplicate"] is True
    assert duplicate["accepted"] is False


def test_share_receive_reports_115_own_words_alongside_the_error_code(monkeypatch):
    client = Pan115Client("drive-share-detail", "115", {"cookie": "UID=test"})

    # 4100012 是 115 说「请输入访问码」的方式。转存链路要能听懂这句话，否则
    # 一条只是少了访问码的链接会被当成含糊拒绝，重试多少次都是同一个结果。
    async def missing_code(*_args, **_kwargs):
        return reply({"state": False, "errno": 4100012, "error": "请输入访问码"})

    monkeypatch.setattr(client, "_request", missing_code)
    with pytest.raises(Pan115AccessCodeError):
        asyncio.run(client.share_receive("share-code", "", "target-cid"))

    # 陌生错误码单独摆出来，人得翻文档、比对代码才知道是什么；115 的返回里本来
    # 就带着一句中文说明，把它接在错误码后面，一眼就能定位。
    async def unknown_refusal(*_args, **_kwargs):
        return reply({"state": False, "errno": 4100099, "error": "转存文件数超出上限"})

    monkeypatch.setattr(client, "_request", unknown_refusal)
    with pytest.raises(Pan115ShareUncertainError) as raised:
        asyncio.run(client.share_receive("share-code", "1234", "target-cid"))
    assert "错误码 4100099" in str(raised.value)
    assert "转存文件数超出上限" in str(raised.value)


def test_share_receive_response_is_classified_without_treating_duplicate_as_success():
    duplicate = parse_share_receive_response({"state": False, "errno": 4100024})
    assert duplicate["state"] == "duplicate"
    assert duplicate["duplicate"] is True
    assert duplicate["accepted"] is False

    completed = parse_share_receive_response({
        "state": True,
        "data": {
            "status": "completed",
            "receive_id": "receive-1",
            "files": [{"fid": "file-1", "path": "/incoming/video.mkv", "fs": 12}],
        },
    })
    assert completed["state"] == "completed"
    assert completed["providerReceiveId"] == "receive-1"
    assert completed["providerFileRefs"][0]["id"] == "file-1"

    direct_file = parse_share_receive_response({
        "state": True,
        "status": "completed",
        "file_id": "file-top",
        "path": "/incoming/top.mkv",
    })
    assert direct_file["state"] == "completed"
    assert direct_file["providerFileRefs"][0]["id"] == "file-top"

    # A generic "already exists" message is not enough to claim that this
    # share was already received; it may describe a target-directory conflict.
    ambiguous = parse_share_receive_response({
        "state": False, "message": "目标文件已存在",
    })
    assert ambiguous["state"] == "unknown"
    assert ambiguous["duplicate"] is False
    nested_rejection = parse_share_receive_response(
        {"state": False, "data": {"errno": 4200045}}
    )
    assert nested_rejection["providerCode"] == "4200045"


def test_offload_maps_4100024_to_already_received_without_claiming_success(monkeypatch):
    client = Pan115Client("drive-duplicate", "115", {"cookie": "UID=test"})
    monkeypatch.setattr(client, "ensure_dir_id", AsyncMock(return_value="target-cid"))
    monkeypatch.setattr(client, "_share_file_ids", AsyncMock(return_value=["file-1"]))
    monkeypatch.setattr(
        client, "share_receive",
        AsyncMock(return_value={
            "accepted": False, "duplicate": True, "state": "duplicate",
            "providerCode": "4100024", "providerReceiveId": None,
        }),
    )
    result = asyncio.run(client.offload("https://115cdn.com/s/share?password=8888", "/incoming"))
    assert result["provider_state"] == "already_received"
    assert result["duplicate"] is True
    assert result["provider_receive_id"] is None


def test_share_receive_uses_snapshot_file_ids_for_real_transfer(monkeypatch):
    client = Pan115Client("drive-share-file-ids", "115", {"cookie": "UID=test"})
    captured = {}

    async def request(method, url, **kwargs):
        captured.update({"method": method, "url": url, **kwargs})
        if url.endswith("/share/snap"):
            return reply({"state": True, "data": [{"fid": "f1"}, {"file_id": "f2"}]})
        return reply({"state": True})

    monkeypatch.setattr(client, "_request", request)
    ids = asyncio.run(client._share_file_ids("share", "1234"))
    assert ids == ["f1", "f2"]
    result = asyncio.run(client.share_receive("share", "1234", "target", file_ids=ids))
    assert result["state"] == "pending"
    assert captured["data"]["file_id"] == "f1,f2"


def test_receive_rejection_with_remote_facts_is_uncertain(monkeypatch):
    client = Pan115Client("drive-reject-facts", "115", {"cookie": "UID=test"})

    async def request(*_args, **_kwargs):
        return reply({
            "state": False,
            "errno": 4200045,
            "data": {"receive_id": "remote-a"},
        })

    monkeypatch.setattr(client, "_request", request)
    with pytest.raises(Pan115ShareUncertainError, match="已有任务或文件证据"):
        asyncio.run(client.share_receive("share", "1234", "target"))


def test_duplicate_then_rejected_fallback_is_uncertain(monkeypatch):
    client = Pan115Client("drive-duplicate-reject", "115", {"cookie": "UID=test"})
    replies = iter([
        {"state": False, "errno": 4100024},
        {"state": False, "errno": 4200045},
    ])

    async def request(*_args, **_kwargs):
        return reply(next(replies))

    monkeypatch.setattr(client, "_request", request)
    with pytest.raises(Pan115ShareUncertainError, match="已有任务或文件证据"):
        asyncio.run(
            client.share_receive(
                "share", "1234", "target", file_ids=["file-a"],
            )
        )


def test_cdn_share_uses_cdn_api_and_reject_code_is_not_share_invalid(monkeypatch):
    client = Pan115Client("drive-cdn-share", "115", {"cookie": "UID=test"})
    calls = []

    async def request(method, url, **kwargs):
        calls.append((method, url, kwargs.get("data")))
        if url.endswith("/files/getid"):
            return reply({"state": True, "id": "incoming"})
        if url.endswith("/share/snap"):
            return reply({"state": True, "data": [{"p": 0, "cid": "folder"}]})
        return reply({"state": False, "errno": 4200045})

    monkeypatch.setattr(client, "_request", request)
    with pytest.raises(Pan115ShareReceiveRejectedError):
        asyncio.run(client.offload(
            "https://115cdn.com/s/share?password=1234", "/incoming"
        ))
    assert calls[1][1] == "https://115cdn.com/webapi/share/snap"
    assert calls[2][1] == "https://115cdn.com/webapi/share/receive"
    assert calls[2][2]["file_id"] == "folder"
    assert "is_check" not in calls[2][2]


def test_share_snapshot_paginates_multi_file_share(monkeypatch):
    client = Pan115Client("drive-share-paginated", "115", {"cookie": "UID=test"})
    calls = []

    async def request(_method, _url, **kwargs):
        offset = int(kwargs["params"]["offset"])
        calls.append(offset)
        rows = [{"fid": f"f{index}"} for index in range(offset, offset + 100)]
        return reply({
            "state": True,
            "count": 150,
            "data": rows if offset == 0 else rows[:50],
        })

    monkeypatch.setattr(client, "_request", request)
    ids = asyncio.run(client._share_file_ids("share", "1234"))
    assert len(ids) == 150
    assert calls == [0, 100]


def test_share_receive_status_matches_history_without_exposing_payload(monkeypatch):
    client = Pan115Client("drive-share-history", "115", {"cookie": "UID=test"})

    async def request(_method, url, **_kwargs):
        assert url.endswith("/history/receive_list")
        return reply({
            "state": True,
            "data": [{
                "share_code": "share-code",
                "cid": "target-cid",
                "status": "processing",
                "create_time": "1760000000",
                "receive_code": "secret",
            }],
        })

    monkeypatch.setattr(client, "_request", request)
    status = asyncio.run(client.share_receive_status("share-code", "target-cid"))
    assert status["found"] is True
    assert status["state"] == "pending"
    assert "receive_code" not in status


def test_share_receive_status_handles_nested_history(monkeypatch):
    client = Pan115Client("drive-share-history-nested", "115", {})

    async def request(_method, _url, **_kwargs):
        return reply({
            "state": True,
            "data": {"list": [{"shareCode": "share-code", "state": "success"}]},
        })

    monkeypatch.setattr(client, "_request", request)
    status = asyncio.run(client.share_receive_status("share-code", "cid"))
    assert status == {"found": True, "state": "completed", "recordAt": None}


def test_delete_recycles_by_file_id_on_the_endpoint_115_actually_serves():
    """删除必须打 115 真正提供的接口，而且只能删进回收站。

    旧实现按路径 POST 到 ``proapi.115.com/files/delete``——115 根本不提供这个
    地址，整理去重每次都撞 404 然后无限重试。115 只按文件 id 寻址，``rb/delete``
    正是网页端用的那个，删掉的东西还躺在回收站里，去重的判断因此是可撤销的。
    """

    client = Pan115Client("drive", "115", {"cookie": "UID=test"})
    calls = []

    async def request(method, url, **kwargs):
        calls.append((method, url, kwargs.get("data")))
        return reply({"state": True})

    client._request = request
    asyncio.run(client.delete_file_id("f1", "cid"))

    method, url, data = calls[0]
    assert (method, url) == ("POST", "https://webapi.115.com/rb/delete")
    assert data == {"fid[0]": "f1", "ignore_warn": "1", "pid": "cid"}

    # 父目录未知时照样能删，只是少一个 pid。
    calls.clear()
    asyncio.run(client.delete_file_id("f2"))
    assert calls[0][2] == {"fid[0]": "f2", "ignore_warn": "1"}


def test_pan115_read_write_and_share_surface(monkeypatch):
    client = Pan115Client("drive", "115", {"cookie": "UID=test"})

    async def request(method, url, **kwargs):
        if url.endswith("/files/getid"):
            return reply({"state": True, "id": "cid"})
        if url == "https://webapi.115.com/files":
            return reply({
                "state": True,
                "data": [
                    # 文件行也带 cid，那是它所在目录的 id——目录选择器一旦拿它当
                    # 目录 id，点进去就回到父目录，原地打转。
                    {"fid": "f1", "cid": "0", "n": "video.mkv", "s": "12",
                     "file_type": "1", "pc": "pc1"},
                    {"cid": "d1", "n": "目录", "file_type": "0", "pid": "0"},
                ],
                "path": [{"cid": "0", "name": "根目录"}],
            })
        if url.endswith("/files/search"):
            return reply({"state": True, "data": [{
                "fid": "f2", "fn": "search.mkv", "fs": "20",
                "path": "/search.mkv", "fc": "1", "pc": "pc2",
            }]})
        if url.endswith("/app/chrome/downurl"):
            return reply({"state": True, "data": "encoded-response"})
        if url.endswith("/files/add"):
            return reply({"state": True, "cid": "new-cid"})
        if url.endswith("/share/snap"):
            return reply({"state": True, "data": [{"fid": "shared-file"}]})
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
    monkeypatch.setattr(
        pan_module.pan115_cipher, "decode",
        lambda _payload, _key: b'{"9":{"url":{"url":"https://download.invalid/file"}}}',
    )
    listed = asyncio.run(client.list("/Media"))
    assert [(item.name, item.is_directory) for item in listed] == [
        ("video.mkv", False), ("目录", True)
    ]
    folders = asyncio.run(client.folders())
    assert [(item["name"], item["cid"]) for item in folders["folders"]] == [("目录", "d1")]
    assert asyncio.run(client.search("video"))[0].pickcode == "pc2"
    assert asyncio.run(client.direct_link("pc", "/x")) == "https://download.invalid/file"
    assert asyncio.run(client.get_dir_id("/Media")) == "cid"
    assert asyncio.run(client.mkdir("0", "Media")) == "new-cid"
    assert asyncio.run(client.ensure_dir_id("/Media")) == "cid"
    asyncio.run(client.rename_file("f1", "renamed.mkv"))
    asyncio.run(client.move_file_id("f1", "cid"))
    asyncio.run(client.share_receive("share", "1234", "cid"))
    assert asyncio.run(client.validate_share("https://115.com/s/share?password=1234"))["state"] == "ok"
    shared = asyncio.run(client.offload("https://115.com/s/share?password=1234", "/tmp"))
    assert shared["type"] == "share"
    offline = asyncio.run(client.offload("magnet:?xt=test", "/tmp"))
    assert offline["type"] == "offline"
    assert offline["provider_state"] == "pending"
    assert asyncio.run(client.share("/a")) == "https://115.com/s/new"
    assert asyncio.run(client.ping()) is True
    assert client._apply_cookie({})["Cookie"] == "UID=test"
    assert Pan115Client._share_credentials("code115://abc?pwd=4321") == ("abc", "4321")


# 用于「明文不外泄」断言的 pickcode：32 位十六进制串。短字面量（如 "pc"）会以
# 不可忽略的概率随机出现在 base64 密文里，那样断言测的是随机数而不是代码。
DIRECT_LINK_PICKCODE = "3f9c1ab74e0d42688b5ce7a01d6f83b2"
OTHER_PICKCODE = "c05e8d1749ba43f2a6187e3d92b40c6f"


def flatten_request_values(value):
    """展开一次请求的所有叶子值，供「明文不得出现在请求任意位置」的断言使用。"""
    if isinstance(value, dict):
        for key, item in value.items():
            yield str(key)
            yield from flatten_request_values(item)
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            yield from flatten_request_values(item)
    else:
        yield str(value)


def test_pan115_direct_link_binds_the_player_user_agent(monkeypatch):
    pan_module._direct_links.clear()
    client = Pan115Client("drive-direct", "115", {"cookie": "UID=test"})
    calls = []

    async def request(method, url, **kwargs):
        calls.append((method, url, kwargs))
        return reply({"state": True, "data": "encoded-response"})

    monkeypatch.setattr(client, "_request", request)
    monkeypatch.setattr(
        pan_module.pan115_cipher, "decode",
        lambda _payload, _key: b'{"312":{"file_name":"x.mkv","url":{"url":"https://cdn.invalid/x.mkv"}}}',
    )

    assert asyncio.run(client.direct_link(
        DIRECT_LINK_PICKCODE, "/x", "Lavf/60.16.100"
    )) == "https://cdn.invalid/x.mkv"
    method, url, kwargs = calls[0]
    assert (method, url) == ("POST", "https://proapi.115.com/app/chrome/downurl")
    # 明文参数会被 115 回「参数错误」，pickcode 只能藏在编码后的 data 里。
    assert set(kwargs["data"]) == {"data"}
    blob = base64.b64decode(kwargs["data"]["data"])
    assert len(blob) % 128 == 0 and blob
    # pickcode 不得以明文出现在请求的任何位置：URL、查询参数、请求头、请求体。
    assert DIRECT_LINK_PICKCODE not in url
    leaked = [
        item for item in flatten_request_values(kwargs) if DIRECT_LINK_PICKCODE in item
    ]
    assert not leaked, f"pickcode 以明文出现在请求里: {leaked}"
    assert kwargs["params"]["t"] > 0
    # 直链绑定在请求时的 User-Agent 上，换一个 UA 取流会 403。
    assert kwargs["headers"]["User-Agent"] == "Lavf/60.16.100"
    assert kwargs["headers"]["Cookie"] == "UID=test"

    assert asyncio.run(client.direct_link(
        DIRECT_LINK_PICKCODE, "/x", "Lavf/60.16.100"
    )) == "https://cdn.invalid/x.mkv"
    assert len(calls) == 1, "同一播放器的重复请求走缓存"
    asyncio.run(client.direct_link(DIRECT_LINK_PICKCODE, "/x", "Emby/4.8"))
    assert calls[-1][2]["headers"]["User-Agent"] == "Emby/4.8"
    assert len(calls) == 2, "换播放器必须重新解析，不能复用别人的直链"

    pan_module._direct_links.clear()
    monkeypatch.setattr(pan_module.pan115_cipher, "decode", lambda _payload, _key: b'{"312":{}}')
    with pytest.raises(Pan115DirectLinkError, match="没有直链地址"):
        asyncio.run(client.direct_link(DIRECT_LINK_PICKCODE, "/x", "Lavf/60.16.100"))
    monkeypatch.setattr(pan_module.pan115_cipher, "decode", lambda _payload, _key: b"not json")
    with pytest.raises(Pan115DirectLinkError, match="无法解密"):
        asyncio.run(client.direct_link(OTHER_PICKCODE, "/x", "Lavf/60.16.100"))


def test_pan115_capability_probe_is_read_only_and_separates_endpoint_states(monkeypatch):
    client = Pan115Client("drive-capability-probe", "115", {"cookie": "UID=test", "loginApp": "web"})
    calls = []

    async def request(method, url, **kwargs):
        calls.append((method, url))
        if url.endswith("/files/index_info"):
            return reply({"state": True})
        if url.endswith("/history/receive_list"):
            return reply({"state": True, "data": []})
        return reply({"state": True, "data": []})

    monkeypatch.setattr(client, "_request", request)
    result = asyncio.run(client.probe_capabilities())
    assert result["credentialValid"] is True
    assert result["capabilities"]["account"] == "ok"
    assert result["capabilities"]["shareReceive"] == "unknown"
    assert all(method == "GET" for method, _ in calls)
    assert not any("share/receive" in url for _, url in calls)


def test_pan115_capability_probe_does_not_mark_cookie_invalid_for_history_only(monkeypatch):
    client = Pan115Client("drive-capability-history", "115", {"cookie": "UID=test"})

    async def request(_method, url, **_kwargs):
        if url.endswith("/history/receive_list"):
            return reply({"state": False, "errno": 405})
        return reply({"state": True, "data": []})

    monkeypatch.setattr(client, "_request", request)
    result = asyncio.run(client.probe_capabilities())
    assert result["credentialValid"] is True
    assert result["capabilities"]["receiveHistory"] == "unknown"


def test_pan115_capability_probe_marks_account_false_as_invalid(monkeypatch):
    client = Pan115Client("drive-capability-invalid", "115", {"cookie": "UID=test"})

    async def request(_method, url, **_kwargs):
        if url.endswith("/files/index_info"):
            return reply({"state": False})
        return reply({"state": True, "data": []})

    monkeypatch.setattr(client, "_request", request)
    result = asyncio.run(client.probe_capabilities())
    assert result["credentialValid"] is False
    assert result["capabilities"]["account"] == "invalid"


def test_pan115_qr_login_app_allowlist_defaults_to_web():
    assert Pan115QRLogin.normalize_app(None) == "web"
    assert Pan115QRLogin.normalize_app("macOS") == "mac"
    with pytest.raises(ValueError):
        Pan115QRLogin.normalize_app("arbitrary-client")


def test_pan115_search_accepts_variant_file_fields(monkeypatch):
    client = Pan115Client("drive-search-variant", "115", {"cookie": "UID=test"})
    captured = {}

    async def request(_method, url, **kwargs):
        assert url.endswith("/files/search")
        captured.update(kwargs)
        return reply({
            "state": True,
            "data": [{
                "file_id": "f-variant", "name": "将夜 S01E01.mkv",
                "path": "/incoming/将夜 S01E01.mkv", "size": "42",
                "file_type": "1", "pick_code": "pc-variant",
            }],
        })

    monkeypatch.setattr(client, "_request", request)
    files = asyncio.run(client.search("将夜"))
    assert files[0].id == "f-variant"
    assert files[0].name == "将夜 S01E01.mkv"
    assert files[0].size == 42
    assert files[0].pickcode == "pc-variant"
    assert captured["params"] == {
        "aid": "1", "cid": "0", "offset": "0", "limit": "100",
        "show_dir": "1", "type": "99", "search_value": "将夜",
    }


def test_scoped_search_only_infers_a_path_for_direct_children(monkeypatch):
    client = Pan115Client("scoped", "115", {})
    monkeypatch.setattr(client, "get_dir_id", AsyncMock(return_value="42"))
    fetch = AsyncMock(return_value=reply({"state": True, "data": [
        {"fid": "inside", "cid": "42", "n": "movie.mkv"},
        {"fid": "unknown", "n": "movie.mkv"},
        {"fid": "nested", "cid": "123", "n": "movie.mkv", "path": "/incoming/pack/movie.mkv"},
    ]}))
    monkeypatch.setattr(client, "_request", fetch)
    files = asyncio.run(client.search("movie", path="/incoming"))
    assert fetch.await_args.kwargs["params"]["cid"] == "42"
    assert [(item.id, item.path) for item in files] == [
        ("inside", "/incoming/movie.mkv"), ("nested", "/incoming/pack/movie.mkv"),
    ]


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
        with pytest.raises(exc) as submitted:
            asyncio.run(client.share_receive("share", "", "0"))
        with pytest.raises(exc) as inspected:
            asyncio.run(client.validate_share("https://115.com/s/share"))
        if exc in (Pan115AccessCodeError, Pan115ShareInvalidError):
            assert submitted.value.receive_rejected and not inspected.value.receive_rejected
    invalid_request.message = "未知拒绝"
    async def coded_unknown_request(*_args, **_kwargs):
        return reply({"state": False, "errno": 500123})
    monkeypatch.setattr(client, "_request", coded_unknown_request)
    with pytest.raises(Pan115ShareUncertainError, match="500123"):
        asyncio.run(client.share_receive("share", "", "0"))
    with pytest.raises(Pan115DirectLinkError, match="500123"):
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


def test_make_drive_client_factory():
    # OpenList 支持已下线，pan115 是唯一受支持的云盘类型；未知 kind 必须
    # 明确抛出 ValueError，交由路由层转成 4xx，而不是悄悄造出一个客户端。
    assert isinstance(make_drive_client({"id": "1", "name": "x", "kind": "pan115"}, {}), Pan115Client)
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


def test_qr_exchange_uses_qrcode_api_namespace_and_client_mapping(monkeypatch):
    captured = {}

    async def qr_request(method, url, _proxy=None, **kwargs):
        captured.update({"method": method, "url": url, **kwargs})
        if "/login/qrcode/" in url:
            return reply({"state": True, "data": {"cookie": {"UID": "uid"}}})
        return reply({"state": True, "code": 0, "data": {"status": 2}})

    monkeypatch.setattr(Pan115QRLogin, "_request", qr_request)
    result = asyncio.run(Pan115QRLogin.exchange_cookie("u", 1, "s", app="windows"))
    assert result["cookie"] == "UID=uid"
    assert "/app/1.0/os_windows/1.0/login/qrcode/" in captured["url"]
    assert captured["data"] == {"account": "u"}


def test_qr_cookie_exchange_requires_confirmed_status(monkeypatch):
    async def qr_request(_method, _url, _proxy=None, **_kwargs):
        return reply({"state": True, "code": 0, "data": {"status": 1}})

    monkeypatch.setattr(Pan115QRLogin, "_request", qr_request)
    with pytest.raises(Pan115QRLogin.ResponseError, match="尚未确认"):
        asyncio.run(Pan115QRLogin.exchange_cookie("u", 1, "s"))


def test_qr_token_rejects_missing_ticket_fields(monkeypatch):
    async def qr_request(*_args, **_kwargs):
        return reply({"state": True, "data": {"uid": "u"}})

    monkeypatch.setattr(Pan115QRLogin, "_request", qr_request)
    with pytest.raises(Pan115QRLogin.ResponseError, match="参数不完整"):
        asyncio.run(Pan115QRLogin.get_token())


def test_qr_image_falls_back_for_mobile_namespace(monkeypatch):
    calls = []
    request = httpx.Request("GET", "https://qrcodeapi.115.com/qrcode")

    async def qr_request(_method, url, _proxy=None, **_kwargs):
        calls.append(url)
        if "/api/1.0/android/" in url:
            raise httpx.HTTPStatusError(
                "redirect", request=request,
                response=httpx.Response(302, request=request),
            )
        return httpx.Response(200, content=b"png", headers={"content-type": "image/png"}, request=request)

    monkeypatch.setattr(Pan115QRLogin, "_request", qr_request)
    response = asyncio.run(Pan115QRLogin.get_qr_image("uid", app="android"))
    assert response.content == b"png"
    assert calls == [
        "https://qrcodeapi.115.com/api/1.0/android/1.0/qrcode/",
        "https://qrcodeapi.115.com/api/1.0/web/1.0/qrcode/",
    ]


def test_qr_status_uses_shared_endpoint_for_mobile_login_apps(monkeypatch):
    captured = {}

    async def qr_request(method, url, _proxy=None, **_kwargs):
        captured.update({"method": method, "url": url})
        return reply({"state": False, "code": 90038, "message": "请扫描二维码"})

    monkeypatch.setattr(Pan115QRLogin, "_request", qr_request)
    status = asyncio.run(Pan115QRLogin.poll_status_only("mobile", 1, "sign", app="android"))
    assert status["status"] == "waiting"
    assert captured["method"] == "GET"
    assert "/api/1.0/web/1.0/status/" in captured["url"]


def test_qr_status_falls_back_to_canonical_endpoint(monkeypatch):
    calls = []

    async def qr_request(method, url, _proxy=None, **kwargs):
        calls.append(url)
        if "/api/1.0/web/1.0/status/" in url:
            raise httpx.ReadTimeout("edge timeout")
        return reply({"state": False, "code": 90038, "message": "请扫描二维码"})

    monkeypatch.setattr(Pan115QRLogin, "_request", qr_request)
    status = asyncio.run(Pan115QRLogin.poll_status_only("mobile", 1, "sign", app="web"))
    assert status["status"] == "waiting"
    assert calls[-1] == "https://qrcodeapi.115.com/get/status/"


def test_qr_status_recognizes_canonical_expired_code(monkeypatch):
    async def qr_request(_method, _url, _proxy=None, **_kwargs):
        return reply({"state": False, "code": 40199002, "message": "key invalid"})

    monkeypatch.setattr(Pan115QRLogin, "_request", qr_request)
    status = asyncio.run(Pan115QRLogin.poll_status_only("mobile", 1, "sign"))
    assert status["status"] == "expired"


def test_qr_non_json_or_redirect_response_is_safe_error():
    request = httpx.Request("GET", "https://qrcodeapi.115.com/status")
    redirect = httpx.Response(302, headers={"location": "https://www.115.com/"}, request=request)
    with pytest.raises(Pan115QRLogin.ResponseError, match="返回重定向"):
        Pan115QRLogin._json_payload(redirect, "扫码状态")
    empty = httpx.Response(200, content=b"", request=request)
    with pytest.raises(Pan115QRLogin.ResponseError, match="返回格式异常"):
        Pan115QRLogin._json_payload(empty, "二维码")


def test_a_missing_directory_is_not_mistaken_for_the_drive_root(monkeypatch):
    """115 answers a missing directory with ``state: true`` and ``id: 0``.

    Reading that as "found, and it is the root" made ensure_dir_id skip every
    mkdir and hand back cid 0, so the organizer moved each file it had just
    renamed straight into the drive root while recording the folder it meant
    to use.  The library then looked correct everywhere except on 115.
    """
    client = Pan115Client("drive", "115", {"cookie": "UID=test"})
    existing = {"/媒体"}
    created: list = []

    async def request(method, url, **kwargs):
        if url.endswith("/files/getid"):
            path = kwargs["params"]["path"]
            if path in existing:
                return reply({"state": True, "error": "", "errno": 0, "id": f"cid{len(path)}"})
            # The real not-found answer: success, no error text, integer zero.
            return reply({"state": True, "error": "", "errno": 0, "id": 0})
        if url.endswith("/files/add"):
            parent, name = kwargs["data"]["pid"], kwargs["data"]["cname"]
            created.append((parent, name))
            existing.add(f"/媒体/{name}" if parent != "0" else f"/{name}")
            return reply({"state": True, "cid": f"new-{name}"})
        return reply({"state": True})

    monkeypatch.setattr(client, "_request", request)

    with pytest.raises(FileNotFoundError):
        asyncio.run(client.get_dir_id("/媒体/剧集"))

    assert asyncio.run(client.ensure_dir_id("/媒体/剧集")) == "new-剧集"
    assert created == [("cid3", "剧集")]


def test_a_missing_directory_answer_is_never_cached(monkeypatch):
    """Caching the id-0 answer would hide a folder created moments later."""
    payload = {"state": True, "error": "", "errno": 0, "id": 0}
    assert Pan115Client._cacheable_directory_response(reply(payload)) is False
    payload["id"] = "3477474351563933283"
    assert Pan115Client._cacheable_directory_response(reply(payload)) is True


def test_pan115_list_follows_pagination(monkeypatch):
    """A directory past the 1000-row page cap must come back whole."""
    client = Pan115Client("drive-paged", "115", {"cookie": "UID=test"})
    monkeypatch.setattr(Pan115Client, "LIST_PAGE_SIZE", 2)
    seen: list[str] = []

    async def request(_method, url, **kwargs):
        if url.endswith("/files/getid"):
            return reply({"state": True, "id": "cid"})
        offset = int(kwargs["params"]["offset"])
        seen.append(kwargs["cache_key"])
        rows = [
            {"fid": f"f{index}", "n": f"ep{index}.mkv", "s": "10",
             "file_type": "1", "pc": f"pc{index}"}
            for index in range(offset, min(offset + 2, 5))
        ]
        return reply({"state": True, "count": 5, "data": rows})

    monkeypatch.setattr(client, "_request", request)
    listed = asyncio.run(client.list("/Media"))
    assert [item.name for item in listed] == [f"ep{index}.mkv" for index in range(5)]
    # Each page needs its own cache key, or page two is served page one.
    assert seen == ["list:cid:0", "list:cid:2", "list:cid:4"]


def test_pan115_fresh_list_bypasses_cache_for_path_and_every_page(monkeypatch):
    client = Pan115Client("drive-fresh-list", "115", {"cookie": "UID=test"})
    monkeypatch.setattr(Pan115Client, "LIST_PAGE_SIZE", 2)
    requests = []

    async def request(_method, url, **kwargs):
        requests.append((url, kwargs.get("cache_key"), kwargs.get("bypass_cache")))
        if url.endswith("/files/getid"):
            return reply({"state": True, "id": "cid"})
        offset = int(kwargs["params"]["offset"])
        rows = [
            {
                "fid": f"f{index}",
                "n": f"ep{index}.mkv",
                "s": "10",
                "file_type": "1",
                "pc": f"pc{index}",
            }
            for index in range(offset, min(offset + 2, 5))
        ]
        return reply({"state": True, "count": 5, "data": rows})

    monkeypatch.setattr(client, "_request", request)
    listed = asyncio.run(client.list("/Media", strict=True, fresh=True))

    assert [item.id for item in listed] == ["f0", "f1", "f2", "f3", "f4"]
    assert requests == [
        ("https://webapi.115.com/files/getid", "dir-id:/Media", True),
        ("https://webapi.115.com/files", "list:cid:0", True),
        ("https://webapi.115.com/files", "list:cid:2", True),
        ("https://webapi.115.com/files", "list:cid:4", True),
    ]


def test_pan115_default_list_keeps_cache_sharing_enabled(monkeypatch):
    client = Pan115Client("drive-default-list", "115", {"cookie": "UID=test"})
    requests = []

    async def request(_method, url, **kwargs):
        requests.append((url, kwargs.get("bypass_cache")))
        if url.endswith("/files/getid"):
            return reply({"state": True, "id": "cid"})
        return reply({"state": True, "count": 0, "data": []})

    monkeypatch.setattr(client, "_request", request)
    assert asyncio.run(client.list("/Media")) == []
    assert requests == [
        ("https://webapi.115.com/files/getid", False),
        ("https://webapi.115.com/files", False),
    ]


def test_pan115_strict_list_accepts_known_file_field_aliases(monkeypatch):
    client = Pan115Client("drive-list-aliases", "115", {"cookie": "UID=test"})

    async def request(_method, url, **_kwargs):
        if url.endswith("/files/getid"):
            return reply({"state": True, "id": "cid"})
        return reply({
            "state": True,
            "count": 1,
            "data": [{
                "file_id": "file-1",
                "name": "episode.mkv",
                "size": "42",
                "file_type": "1",
                "pick_code": "pc-1",
            }],
        })

    monkeypatch.setattr(client, "_request", request)
    listed = asyncio.run(client.list("/Media", strict=True))

    assert len(listed) == 1
    assert listed[0].id == "file-1"
    assert listed[0].name == "episode.mkv"
    assert listed[0].path == "/Media/episode.mkv"
    assert listed[0].size == 42
    assert listed[0].pickcode == "pc-1"
    assert listed[0].is_directory is False


@pytest.mark.parametrize(
    "row",
    [
        {"n": "missing-id.mkv", "s": "1", "file_type": "1", "pc": "pc"},
        {"fid": True, "n": "bool-id.mkv", "s": "1", "file_type": "1", "pc": "pc"},
        {"fid": "f", "n": "missing-pc.mkv", "s": "1", "file_type": "1"},
        {"fid": "f", "n": "bad-size.mkv", "s": "bad", "file_type": "1", "pc": "pc"},
        {"fid": "f", "n": "bool-size.mkv", "s": True, "file_type": "1", "pc": "pc"},
        {"fid": "f", "n": "bad/name.mkv", "s": "1", "file_type": "1", "pc": "pc"},
        {
            "fid": "f-1",
            "file_id": "f-2",
            "n": "conflicting-id.mkv",
            "s": "1",
            "file_type": "1",
            "pc": "pc",
        },
    ],
)
def test_pan115_strict_list_rejects_invalid_rows(monkeypatch, row):
    client = Pan115Client("drive-invalid-row", "115", {"cookie": "UID=test"})

    async def request(_method, url, **_kwargs):
        if url.endswith("/files/getid"):
            return reply({"state": True, "id": "cid"})
        return reply({"state": True, "count": 1, "data": [row]})

    monkeypatch.setattr(client, "_request", request)
    with pytest.raises(Pan115DirectoryResponseError):
        asyncio.run(client.list("/Media", strict=True))


def test_a_listing_drops_the_file_this_client_just_recycled(monkeypatch):
    """115 回收得慢：``rb/delete`` 返回之后，目录列表还会带着那一行一小会儿。

    删完立刻回读的调用方——整理去重就是——会因此以为文件还在。谁刚被本客户端
    删掉是记得住的，记得住，那一行就不会被当成还占着位置的活文件。
    """
    client = Pan115Client("drive-recycled", "115", {"cookie": "UID=test"})

    async def request(_method, url, **kwargs):
        if url.endswith("/files/getid"):
            return reply({"state": True, "id": "cid"})
        if url == "https://webapi.115.com/rb/delete":
            return reply({"state": True})
        return reply({"state": True, "count": 2, "data": [
            {"fid": "keep", "n": "留下.mkv", "s": "10", "file_type": "1", "pc": "pc1"},
            {"fid": "gone", "n": "删掉.mkv", "s": "10", "file_type": "1", "pc": "pc2"},
        ]})

    monkeypatch.setattr(client, "_request", request)
    assert [item.name for item in asyncio.run(client.list("/Media"))] == ["留下.mkv", "删掉.mkv"]

    asyncio.run(client.delete_file_id("gone", "cid"))
    assert [item.name for item in asyncio.run(client.list("/Media"))] == ["留下.mkv"]

    # 这份记忆是有期限的：115 那边最终会一致，本地不该永久藏起一个文件。
    monkeypatch.setattr(Pan115Client, "RECYCLED_MEMORY_SECONDS", -1)
    assert [item.name for item in asyncio.run(client.list("/Media"))] == ["留下.mkv", "删掉.mkv"]


def test_pan115_list_refuses_to_truncate_on_a_failed_page(monkeypatch):
    """Half a listing must raise: callers would read it as "these files are gone"."""
    client = Pan115Client("drive-paged-fail", "115", {"cookie": "UID=test"})
    monkeypatch.setattr(Pan115Client, "LIST_PAGE_SIZE", 2)

    async def request(_method, url, **kwargs):
        if url.endswith("/files/getid"):
            return reply({"state": True, "id": "cid"})
        if int(kwargs["params"]["offset"]):
            return reply({"state": False, "message": "busy"})
        return reply({"state": True, "count": 5, "data": [
            {"fid": "f0", "n": "ep0.mkv", "s": "10", "file_type": "1", "pc": "pc0"},
            {"fid": "f1", "n": "ep1.mkv", "s": "10", "file_type": "1", "pc": "pc1"},
        ]})

    monkeypatch.setattr(client, "_request", request)
    with pytest.raises(Pan115DirectoryResponseError):
        asyncio.run(client.list("/Media"))


def test_pan115_list_strict_rejects_an_empty_failed_listing(monkeypatch):
    client = Pan115Client("drive-strict", "115", {"cookie": "UID=test"})

    async def request(_method, url, **_kwargs):
        if url.endswith("/files/getid"):
            return reply({"state": True, "id": "cid"})
        return reply({"state": False, "message": "busy"})

    monkeypatch.setattr(client, "_request", request)
    assert asyncio.run(client.list("/Media")) == []
    with pytest.raises(Pan115DirectoryResponseError):
        asyncio.run(client.list("/Media", strict=True))


ED2K_LINK = (
    "ed2k://|file|凡人修仙传.S01E185.mp4|2002086228"
    "|F2D57546AC43E03869C813A0A96B28B8|/"
)


def _offload(client, payload, url=ED2K_LINK):
    async def request(method, endpoint, **kwargs):
        if endpoint.endswith("/files/getid"):
            return reply({"state": True, "id": "cid"})
        return reply(payload)

    client._request = request
    return asyncio.run(client.offload(url, "/MediaTemp"))


def test_a_link_115_already_holds_is_adopted_instead_of_reported_as_failed():
    """「任务已存在」说的是任务在，不是提交失败。

    115 按 info hash 认离线任务，所以同一个文件换个文件名重新提交，115 仍然答
    10008。旧实现把它当提交失败，于是这一集永远走不出失败态：每次重试都提交同
    一个链接，115 每次都给同一个答案。现在改成认领那个已经存在的任务——它自己
    会报进度、文件或失败。
    """

    client = Pan115Client("drive", "115", {"cookie": "UID=test"})
    result = _offload(client, {
        "state": False, "errno": 10008,
        "error_msg": "任务已存在，请勿输入重复的链接地址",
    })

    assert result["accepted"] is True
    assert result["provider_state"] == "already_received"
    # ed2k 的第五段就是 115 的任务 id，小写。
    assert result["provider_receive_id"] == "f2d57546ac43e03869c813a0a96b28b8"


def test_an_offline_task_115_actually_rejected_still_fails():
    """只有「已存在」才是可认领的；其他拒绝仍旧是拒绝。"""

    client = Pan115Client("drive", "115", {"cookie": "UID=test"})
    with pytest.raises(Pan115ShareUncertainError) as excinfo:
        _offload(client, {
            "state": False, "errno": 911, "error_msg": "账号异常，请验证后重试",
        })
    assert "911" in str(excinfo.value)


def test_a_duplicate_without_a_hash_is_adopted_without_an_id():
    """普通 http 离线链接没有 hash，认领时就没有 id，靠目录比对收尾。"""

    client = Pan115Client("drive", "115", {"cookie": "UID=test"})
    result = _offload(
        client,
        {"state": False, "errno": 10008, "error_msg": "任务已存在"},
        url="https://mirror.invalid/凡人修仙传.S01E185.mp4",
    )

    assert result["accepted"] is True
    assert result["provider_state"] == "already_received"
    assert result["provider_receive_id"] is None


def test_browsable_share_that_refuses_receive_gets_its_own_error(monkeypatch):
    """115 keeps serving the tree for a share it will not let anyone receive.

    ``share/snap`` answers, ``share/receive`` comes back 4100018 for every call
    shape.  Neither PanSou nor a read-only 115 check can see that, so the
    receive attempt is the only place the truth is available and it has to be
    recorded as something more specific than "we could not tell".
    """

    client = Pan115Client("drive-not-receivable", "115", {"cookie": "UID=test"})

    async def request(method, url, **kwargs):
        if url.endswith("/files/getid"):
            return reply({"state": True, "id": "incoming"})
        if url.endswith("/share/snap"):
            return reply({"state": True, "data": [{"p": 0, "fid": "file-1"}]})
        return reply({"state": False, "errno": 4100018, "error": "链接已过期"})

    monkeypatch.setattr(client, "_request", request)
    with pytest.raises(Pan115ShareNotReceivableError) as caught:
        asyncio.run(client.offload(
            "https://115cdn.com/s/share?password=1234", "/incoming"
        ))
    assert caught.value.provider_code == "4100018"
    assert caught.value.code == "share_not_receivable"
    # 115 这句「链接已过期」和它同一刻还在列目录的行为对不上。照原样接在错误码
    # 后面，读的人只会当成我们的判断，于是拿着一个还能浏览的分享去找哪里过期了。
    assert "115 自称「链接已过期」" in str(caught.value)
    assert "链接并没有失效" in str(caught.value)
    # It stays recoverable: 115 never said the share was gone, so the generic
    # handler must still catch it and nothing may retire the resource.
    assert isinstance(caught.value, Pan115ShareUncertainError)
    assert not isinstance(caught.value, Pan115ShareInvalidError)


def test_validate_share_cannot_certify_a_share_it_only_browsed(monkeypatch):
    """A snap-only check passes the very share that 4100018 refuses."""

    client = Pan115Client("drive-validate-browse", "115", {"cookie": "UID=test"})

    async def request(*_args, **_kwargs):
        return reply({"state": True, "data": [{"fid": "file-1"}]})

    monkeypatch.setattr(client, "_request", request)
    assert asyncio.run(
        client.validate_share("https://115cdn.com/s/share?password=1234")
    )["state"] == "ok"


def test_a_whole_batch_of_files_moves_in_one_request(monkeypatch):
    """115 的 ``files/move`` 收的是 ``fid[0]``、``fid[1]``…… 的下标形式。

    单文件时本来就是这么发的（外加一个逗号连接的 ``files_id``），所以铺开下标
    是把现有的写法用满，不是换一套协议。写请求之间要隔 3 秒，一个 157 集的
    整季包逐个搬就是 8 分钟纯等待。
    """

    sent = {}

    async def request(method, url, **kwargs):
        sent.update({"method": method, "url": url, **kwargs})
        return httpx.Response(
            200, request=httpx.Request(method, url), json={"state": True},
        )

    client = Pan115Client("drive-batch-move", "115", {"cookie": "UID=test"})
    monkeypatch.setattr(client, "_request", request)
    client.guard.cache["list:target-cid:0"] = (float("inf"), ["搬之前的清单"])

    asyncio.run(client.move_file_ids(["f1", "f2", "f3"], "target-cid"))

    assert sent["url"].endswith("/files/move")
    assert sent["kind"] == "write"
    assert sent["data"] == {
        "pid": "target-cid", "files_id": "f1,f2,f3",
        "fid[0]": "f1", "fid[1]": "f2", "fid[2]": "f3",
    }
    # 搬完目标目录的清单就过期了，下一个读它的人不能拿到搬之前那份。
    assert "list:target-cid:0" not in client.guard.cache


def test_moving_nothing_sends_nothing(monkeypatch):
    """空批次别去占那 3 秒的写窗口。"""

    async def request(*_args, **_kwargs):
        raise AssertionError("不该发请求")

    client = Pan115Client("drive-empty-move", "115", {"cookie": "UID=test"})
    monkeypatch.setattr(client, "_request", request)
    asyncio.run(client.move_file_ids([], "target-cid"))


def test_direct_link_separates_a_deleted_file_from_a_bad_round_trip(monkeypatch):
    """「文件没了」和「这一趟没取到链接」不是一回事。

    前者是终局：同一个 pickcode 再问一百次也是同一个答案，播放器该收到 404
    然后停下来。后者值得过一会儿再点一次。改动之前两者都是裸 ``Exception``，
    播放侧一律回 502，于是播放器把一个已经删掉的文件当成临时故障反复重撞。
    """
    pan_module._direct_links.clear()
    client = Pan115Client("drive-gone", "115", {"cookie": "UID=test"})

    async def gone(*_args, **_kwargs):
        return reply({"state": False, "error": "文件不存在或已删除。"})

    monkeypatch.setattr(client, "_request", gone)
    with pytest.raises(Pan115FileGoneError) as caught:
        asyncio.run(client.direct_link(DIRECT_LINK_PICKCODE, "/x", "Lavf/60.16.100"))
    assert caught.value.code == "file_gone"
    assert caught.value.status_code == 404
    assert DIRECT_LINK_PICKCODE not in str(caught.value)


def test_offline_submission_names_the_codes_that_never_change_their_answer(monkeypatch):
    """10004 是「这条链接本身不行」，写成「可重新提交」等于让用户白试一轮。"""
    client = Pan115Client("drive-offline-reject", "115", {"cookie": "UID=test"})

    async def cid(*_args, **_kwargs):
        return "cid"

    async def rejected(*_args, **_kwargs):
        return reply({"state": False, "errno": 10004, "error_msg": "错误的链接"})

    monkeypatch.setattr(client, "ensure_dir_id", cid)
    monkeypatch.setattr(client, "_request", rejected)
    with pytest.raises(Pan115OfflineRejectedError) as caught:
        asyncio.run(client.offload("magnet:?xt=urn:btih:bad", "/tmp"))
    assert caught.value.provider_code == "10004"
    assert caught.value.code == "offline_link_rejected"
    assert "换一个来源" in str(caught.value)


@pytest.mark.parametrize(("method", "args"), [
    ("rename_file", ("f1", "name.mkv")),
    ("move_file_ids", (["f1"], "target")),
    ("delete_file_id", ("f1", "source")),
])
def test_rejected_file_write_preserves_recycle_and_directory_state(monkeypatch, method, args):
    client = Pan115Client("rejected-write", "115", {"cookie": "UID=test"})
    monkeypatch.setattr(client, "_request", AsyncMock(return_value=reply({"state": False})))
    monkeypatch.setattr(client, "invalidate_directory_cache",
                        lambda *_: pytest.fail("rejected mutation invalidated the directory"))
    with pytest.raises(RuntimeError, match="115 未确认"):
        asyncio.run(getattr(client, method)(*args))
    assert "f1" not in client._recycled


def test_original_receive_requires_one_exact_history_record(monkeypatch):
    client = Pan115Client("cutover-history", "115", {})
    original = {"share_code":"original","cid":"target","create_time":"1760000000","id":"one","status":"processing"}
    rows = [{**original,"share_code":"original-copy"}, {**original,"cid":"other"}]
    async def history(method, path, **kwargs):
        assert method=="GET" and kwargs["kind"]=="read"
        return reply({"state":True,"data":rows})
    monkeypatch.setattr(client,"_request",history)
    def read(receipt=None):
        return asyncio.run(client.share_receive_status("original","target",submitted_at="2025-10-09T08:53:20+00:00",
                                                      provider_receive_id=receipt, exact_request=True))
    assert read()["state"]=="not_found"
    rows.append(original)
    assert read()["providerReceiveId"]=="one"
    rows.append({**original,"id":"two"})
    assert read()["reason"]=="original_request_ambiguous"
    assert read("two")["providerReceiveId"]=="two"


def test_original_offline_receive_uses_hash_time_and_destination(monkeypatch):
    client = Pan115Client("cutover-offline-history", "115", {})
    original={"info_hash":"abc","wp_path_id":"4455","create_time":"1760000000","status":11}
    rows=[{**original,"wp_path_id":"8899"},{**original,"create_time":"1750000000"}]
    async def history(method, path, **kwargs):
        assert method=="GET" and kwargs["params"]["ac"]=="task_lists"
        return reply({"state":True,"tasks":rows})
    monkeypatch.setattr(client,"_request",history)
    def read():
        return asyncio.run(client.offline_task_status("abc",original_target="4455",submitted_at="2025-10-09T08:53:20+00:00"))
    assert read()["state"]=="not_found"
    rows.append(original)
    assert (read()["state"],read()["providerTargetCid"])==("completed","4455")
    rows.append(dict(original))
    assert read()["reason"]=="original_request_ambiguous"


@pytest.mark.parametrize("body", [b"<html>blocked</html>", b"", b"[]", b"null"])
def test_bad_115_responses_are_typed_and_writes_are_not_replayed(monkeypatch, body):
    client = Pan115Client("bad-provider-body", "115", {})
    request = AsyncMock(return_value=httpx.Response(200, content=body))
    monkeypatch.setattr(client, "_request", request)

    async def scenario():
        for operation, args, error in (
            (client.search, ("show",), Pan115DirectoryResponseError),
            (client.direct_link, ("pick", "/file"), Pan115DirectLinkError),
            (client.mkdir, ("0", "new"), Pan115DirectoryResponseError),
            (client.rename_file, ("17", "new"), Pan115DirectoryResponseError),
            (client.share, ("/dir",), Pan115ShareUncertainError),
        ):
            request.reset_mock()
            with pytest.raises(error):
                await operation(*args)
            request.assert_awaited_once()

    asyncio.run(scenario())
