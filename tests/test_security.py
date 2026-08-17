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
    monkeypatch.delenv("MEDIAVAULT_ADMIN_PASSWORD", raising=False)
    with pytest.raises(RuntimeError):
        SecurityManager().validate_configuration()
    monkeypatch.setenv("MEDIAVAULT_ADMIN_PASSWORD", "too-short")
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
