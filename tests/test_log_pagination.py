from datetime import datetime
import logging
from typing import cast

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import log_buffer
from app.routes import management
from app.security import SecurityManager


class FixedClock:
    moment = "2026-12-19T12:00:00+00:00"

    @classmethod
    def now(cls):
        return datetime.fromisoformat(cls.moment)


def log_api(monkeypatch, capacity):
    buffer = log_buffer.LogBufferHandler(maxlen=capacity)
    monkeypatch.setattr(log_buffer, "datetime", FixedClock)
    monkeypatch.setattr(management, "log_buffer_handler", buffer)
    app = FastAPI()
    app.include_router(management.create_router(cast(SecurityManager, None), lambda: {}))
    return TestClient(app), buffer


def emit(buffer, message="same log", category="fixture.same"):
    entry = logging.LogRecord(category, logging.ERROR, "fixture.py", 1, message, (), None)
    buffer.handle(entry)


def test_log_cursor_retains_every_equal_timestamp_and_identical_message(monkeypatch):
    client, buffer = log_api(monkeypatch, 600)
    for _ in range(407):
        emit(buffer)
    emit(buffer, category="elsewhere")

    scope = {"category": "fixture", "limit": 200, "level": "ERROR",
             "since": "2026-12-19T11:59:00+00:00", "until": "2026-12-19T12:01:00+00:00"}
    first = client.get("/api/v1/logs", params=scope).json()
    emit(buffer)  # New identical log between pages must not move the old boundary.
    second = client.get("/api/v1/logs", params={**scope, "cursor": first["nextCursor"]}).json()
    last = client.get("/api/v1/logs", params={**scope, "cursor": second["nextCursor"]}).json()

    assert [len(p["items"]) for p in (first, second, last)] == [200, 200, 7]
    assert last["nextCursor"] is None
    rows = [row for page in (first, second, last) for row in page["items"]]
    identities = [row["eventId"] for row in rows]
    assert len(set(identities)) == 407
    assert [int(value.rsplit("_", 1)[-1]) for value in identities] == list(range(407, 0, -1))
    assert all(row["message"] == "same log" and row["category"] == "fixture.same" for row in rows)
    assert len({row["timestamp"] for row in rows}) == 1
    assert "_sequence" not in rows[0]


def test_legacy_timestamp_cursor_and_stale_or_malformed_opaque_cursor(monkeypatch):
    client, buffer = log_api(monkeypatch, 4)

    monkeypatch.setattr(FixedClock, "moment", "2026-12-19T11:00:00+00:00")
    emit(buffer, "older")
    monkeypatch.setattr(FixedClock, "moment", "2026-12-19T12:00:00+00:00")
    emit(buffer, "boundary")
    emit(buffer, "newest")
    response = client.get("/api/v1/logs", params={"cursor": "2026-12-19T20:00:00+08:00"})
    assert [row["message"] for row in response.json()["items"]] == ["older"]

    initial = client.get("/api/v1/logs", params={"limit": 1}).json()
    another_process = "00" * 16
    for invalid in ("not a cursor", "lg1_bad_1", "x" * 65):
        assert client.get("/api/v1/logs", params={"cursor": invalid}).status_code == 400
    assert client.get("/api/v1/logs", params={"cursor": f"lg1_{another_process}_1"}).status_code == 409

    for _ in range(5):
        emit(buffer)
    assert client.get("/api/v1/logs", params={"cursor": initial["nextCursor"]}).status_code == 409
    assert client.get("/api/v1/logs", params={"cursor": f"lg1_{buffer.generation}_999"}).status_code == 409
    assert client.get("/api/v1/logs", params={"limit": 4}).status_code == 200


def test_log_bounds_are_unfiltered_same_snapshot_and_empty_is_unknown(monkeypatch):
    client, buffer = log_api(monkeypatch, 4)
    empty = client.get("/api/v1/logs").json()
    assert empty["oldestEventAt"] is None and empty["newestEventAt"] is None
    emit(buffer)
    old = client.get("/api/v1/logs", params={"until":"2025-01-01T00:00:00Z", "category":"absent"}).json()
    assert old["items"] == []
    assert datetime.fromisoformat(old["oldestEventAt"]) == datetime.fromisoformat(old["newestEventAt"])
    assert datetime.fromisoformat(old["oldestEventAt"]) == datetime.fromisoformat(FixedClock.moment)
