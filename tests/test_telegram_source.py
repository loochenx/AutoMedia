from types import SimpleNamespace

import pytest

from app.services.telegram_source import TelegramSourceService


def test_channel_input_normalization_supports_common_formats():
    cases = {
        "@example_channel": ("username", "example_channel"),
        "https://t.me/example_channel/123": ("username", "example_channel"),
        "t.me/s/example_channel/123": ("username", "example_channel"),
        "tg://resolve?domain=example_channel": ("username", "example_channel"),
        "https://t.me/c/123456/88": ("id", 123456),
        "-100123456": ("id", 123456),
        "https://t.me/+privateInviteHash": ("invite", "privateInviteHash"),
    }
    for raw, expected in cases.items():
        parsed = TelegramSourceService._channel_ref(raw)
        assert (parsed["kind"], parsed["value"]) == expected


def test_only_115_links_are_extracted_and_deduplicated():
    message = SimpleNamespace(entities=[], buttons=[])
    text = (
        "资源 https://115.com/s/abc123 提取码: A1B2 "
        "重复 https://115.com/s/abc123 其他 https://example.com/file"
    )
    assert TelegramSourceService._extract_urls(message, text) == [
        "https://115.com/s/abc123"
    ]
    assert TelegramSourceService._extract_access_code(text) == "A1B2"


def test_button_and_entity_links_are_supported():
    message = SimpleNamespace(
        entities=[SimpleNamespace(url="https://115.com/s/entity")],
        buttons=[[SimpleNamespace(url="https://115.com/s/button")]],
    )
    assert TelegramSourceService._extract_urls(message, "") == [
        "https://115.com/s/entity", "https://115.com/s/button"
    ]


def test_telegram_proxy_parses_shared_http_proxy():
    proxy = TelegramSourceService._proxy_from_url(
        "http://user%40name:secret%21@192.168.0.12:6152"
    )
    assert proxy == {
        "proxy_type": "http",
        "addr": "192.168.0.12",
        "port": 6152,
        "rdns": False,
        "username": "user@name",
        "password": "secret!",
    }


def test_telegram_proxy_supports_socks_and_rejects_invalid_urls():
    assert TelegramSourceService._proxy_from_url(None) is None
    assert TelegramSourceService._proxy_from_url(
        "socks5h://127.0.0.1:1080"
    ) == {
        "proxy_type": "socks5",
        "addr": "127.0.0.1",
        "port": 1080,
        "rdns": True,
    }
    with pytest.raises(ValueError):
        TelegramSourceService._proxy_from_url("ftp://127.0.0.1:21")
