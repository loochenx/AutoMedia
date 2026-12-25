import io
import json
import logging
import sys

import pytest
from fastapi import HTTPException

from app.security import LoginRateLimiter, SecurityManager, redact_sensitive


@pytest.fixture(autouse=True)
def console_db(tmp_path, monkeypatch):
    from app.config import AppPaths
    from app.db import Database
    monkeypatch.setattr(AppPaths, "DB", tmp_path / "security.sqlite")
    Database.initialize()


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


def test_changing_password_revokes_admin_cookie(monkeypatch):
    manager = SecurityManager()
    old, _ = manager.create_session()
    monkeypatch.setenv("AUTOMEDIA_ADMIN_PASSWORD", "replacement-password")
    assert manager.verify_session(old) is None
    fresh, csrf = manager.create_session()
    assert SecurityManager().verify_session(fresh)["csrf"] == csrf


def test_missing_or_short_admin_password_is_rejected(monkeypatch):
    monkeypatch.delenv("AUTOMEDIA_ADMIN_PASSWORD", raising=False)
    with pytest.raises(RuntimeError):
        SecurityManager().validate_configuration()
    monkeypatch.setenv("AUTOMEDIA_ADMIN_PASSWORD", "too-short")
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


@pytest.mark.parametrize("message", [
    '{"Authorization": "Bearer test-sensitive"}', "sig=test-sensitive", "api_hash=test-sensitive",
    "automedia_session=test-sensitive", "http://proxy:test-sensitive@host:8080",
])
def test_credentials_are_redacted_in_serialized_messages(message):
    assert "test-sensitive" not in redact_sensitive(message)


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


def test_a_traceback_is_redacted_before_it_reaches_stdout():
    """``docker logs`` 那一份也得脱敏——json-file 驱动把 stdout 一样写进磁盘。

    落盘的 ``automedia.jsonl`` 早就脱敏了，但那是 ``JsonLogFormatter`` 自己做的。
    普通 ``Formatter``（root 上 basicConfig 装的那个 StreamHandler 就是）把回溯
    单独格式化后拼在消息末尾，从前一个字都不换。
    """
    from app.main import SensitiveDataFilter

    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(message)s"))
    handler.addFilter(SensitiveDataFilter())
    logger = logging.getLogger("redaction-through-a-plain-formatter")
    logger.handlers = [handler]
    logger.propagate = False

    try:
        raise RuntimeError(
            "115 拒绝了 https://115.com/s/swsecret?receive_code=RC1234 "
            "https://api.themoviedb.org/3/tv/1?api_key=leakedkey"
        )
    except RuntimeError:
        logger.error("转存失败", exc_info=True)

    output = stream.getvalue()
    assert "RuntimeError" in output
    assert "swsecret" not in output
    assert "RC1234" not in output
    assert "leakedkey" not in output


def test_the_same_record_survives_a_second_handler():
    """两个 handler 各跑一次 filter，第二次不该把已经打过的码再当明文处理。"""
    from app.main import SensitiveDataFilter

    filt = SensitiveDataFilter()
    try:
        raise RuntimeError("api_key=leakedkey")
    except RuntimeError:
        record = logging.LogRecord(
            "main", logging.ERROR, __file__, 1, "炸了", (), sys.exc_info(),
        )
    filt.filter(record)
    once = record.exc_text
    filt.filter(record)
    assert record.exc_text == once
    assert "leakedkey" not in (once or "")


def test_a_stack_dump_is_redacted_too():
    from app.main import SensitiveDataFilter

    record = logging.LogRecord("main", logging.ERROR, __file__, 1, "看栈", (), None)
    record.stack_info = 'File "x.py", line 1\n    fetch("...?api_key=leakedkey")'
    SensitiveDataFilter().filter(record)
    assert "leakedkey" not in record.stack_info


def test_non_ascii_session_and_csrf_values_are_refused_not_raised():
    """乱写的 Cookie / CSRF 头该是 401/403；compare_digest 对非 ASCII 的 str 会抛 TypeError。"""
    from types import SimpleNamespace

    manager = SecurityManager()
    token, csrf = manager.create_session()
    assert manager.verify_session("会话.签名") is None
    assert manager.verify_session(token.rsplit(".", 1)[0] + ".签名") is None
    request = SimpleNamespace(headers={"X-CSRF-Token": "令牌é"})
    assert SecurityManager.check_csrf(request, {"csrf": csrf}) is False
    assert SecurityManager.check_csrf(SimpleNamespace(headers={"X-CSRF-Token": csrf}), {"csrf": csrf})
