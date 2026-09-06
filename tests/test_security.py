import json
import logging
import sys

import pytest
from fastapi import HTTPException

from app.security import LoginRateLimiter, SecurityManager, redact_sensitive


def test_session_round_trip_tamper_and_expiry(monkeypatch):
    manager = SecurityManager()
    manager.validate_configuration()
    token, csrf = manager.create_session()
    session = manager.verify_session(token)
    assert session is not None
    assert session["csrf"] == csrf
    assert manager.verify_session(token + "tampered") is None

    expires_at = session["exp"]
    monkeypatch.setattr("app.security.time.time", lambda: expires_at + 1)
    assert manager.verify_session(token) is None


def test_missing_or_short_admin_password_is_rejected(monkeypatch):
    monkeypatch.delenv("MEDIAAUTO_ADMIN_PASSWORD", raising=False)
    with pytest.raises(RuntimeError):
        SecurityManager().validate_configuration()
    monkeypatch.setenv("MEDIAAUTO_ADMIN_PASSWORD", "too-short")
    with pytest.raises(RuntimeError):
        SecurityManager().validate_configuration()


def test_rate_limiter_blocks_after_five_failures():
    limiter = LoginRateLimiter(limit=5, window_seconds=300)
    for _ in range(5):
        limiter.check("client")
        limiter.record_failure("client")
    with pytest.raises(HTTPException) as exc:
        limiter.check("client")
    assert exc.value.status_code == 429


def test_redacts_common_secret_shapes():
    output = redact_sensitive(
        "Authorization: Bearer abc Cookie: UID=1 token=xyz api_key=qwerty "
        "sign=signed-value access_code=8642 password=2468"
    )
    assert "abc" not in output
    assert "xyz" not in output
    assert "qwerty" not in output
    assert "signed-value" not in output
    assert "8642" not in output
    assert "2468" not in output
    assert "UID=1" not in output


def test_share_codes_hide_even_though_they_sit_in_the_path():
    """分享码写在路径里，不是 ``key=value``，``SENSITIVE_PATTERN`` 看不见它。

    留着 ``/s/`` 这一段，是为了日志里一眼看得出这是个分享链接；码本身不留。
    """
    output = redact_sensitive(
        "转存失败 https://115.com/s/sw9abcde?password=x1y2 "
        "备用 https://anxia.com/s/ne7fghij#frag"
    )
    assert "sw9abcde" not in output
    assert "ne7fghij" not in output
    assert "x1y2" not in output
    assert output.count("/s/***") == 2


def test_transfer_codes_are_redacted_too():
    """115 的收件码和 pickcode 从前不在名单上。"""
    output = redact_sensitive("receive_code=RC4242 pickcode=PC9999 cid=C1")
    assert "RC4242" not in output
    assert "PC9999" not in output
    assert "C1" not in output


def test_a_logged_traceback_reaches_the_file_already_redacted():
    """堆栈现在会落盘，所以它必须先脱敏——``SensitiveDataFilter`` 够不着 exc_info。"""
    from app.main import JsonLogFormatter

    try:
        raise RuntimeError(
            "115 拒绝了 https://115.com/s/swsecret?receive_code=RC1234 api_key=leaked"
        )
    except RuntimeError:
        record = logging.LogRecord(
            "telegram.source", logging.ERROR, __file__, 1,
            "转存失败", (), sys.exc_info(),
        )
    payload = json.loads(JsonLogFormatter().format(record))
    assert "traceback" in payload
    assert "RuntimeError" in payload["traceback"]
    assert "swsecret" not in payload["traceback"]
    assert "RC1234" not in payload["traceback"]
    assert "leaked" not in payload["traceback"]


def test_a_log_without_an_exception_carries_no_traceback_field():
    from app.main import JsonLogFormatter

    record = logging.LogRecord(
        "main", logging.INFO, __file__, 1, "一切正常", (), None,
    )
    assert "traceback" not in json.loads(JsonLogFormatter().format(record))


def test_a_giant_traceback_is_trimmed_from_the_front():
    """留尾不留头：异常本身和最靠近它的那几帧在末尾。"""
    from app.main import JsonLogFormatter

    try:
        raise RuntimeError("边界" + "x" * (JsonLogFormatter.TRACEBACK_LIMIT * 2))
    except RuntimeError:
        record = logging.LogRecord(
            "main", logging.ERROR, __file__, 1, "炸了", (), sys.exc_info(),
        )
    trace = json.loads(JsonLogFormatter().format(record))["traceback"]
    assert trace.startswith("…（前略）")
    assert len(trace) <= JsonLogFormatter.TRACEBACK_LIMIT + len("…（前略）\n")
    assert trace.rstrip().endswith("x")
