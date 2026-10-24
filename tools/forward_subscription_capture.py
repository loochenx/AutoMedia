#!/usr/bin/env python3
"""Isolated MoviePilot protocol recorder; never connects to production services.

CLI runs keep private mock state beside the redacted JSONL so a maintenance
restart can preserve test subscriptions and their synthetic session. Direct
build_server calls can remain ephemeral by omitting state_file.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import tempfile
import threading
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit


SENSITIVE_NAMES = frozenset({
    "authorization", "apikey", "api_key", "token", "access_token", "password",
    "secret", "cookie", "set-cookie", "username", "session",
})
SEMANTIC_VALUES = {
    "type": {"电影", "电视剧", "movie", "tv"},
    "media_source": {"themoviedb", "douban", "bangumi", "anilist"},
}
SUPPORTED_ROUTES = frozenset({
    ("POST", "/api/v1/login/access-token"), ("GET", "/api/v1/system/ping"),
    ("GET", "/api/v1/user/current"), ("GET", "/api/v1/subscribe/"),
    ("GET", "/api/v1/subscribe/user/{username}"), ("POST", "/api/v1/subscribe/"),
    ("PUT", "/api/v1/subscribe/"), ("DELETE", "/api/v1/subscribe/{id}"),
    ("GET", "/api/v1/subscribe/{id}"),
    ("GET", "/api/v1/subscribe/media/{media_id}"),
    ("DELETE", "/api/v1/subscribe/media/{media_id}"),
})
ITEM_FIELDS = frozenset({"id", "media_source", "media_id", "name", "year", "type", "season"})


def _is_sensitive(name: str) -> bool:
    return name.casefold() in SENSITIVE_NAMES or "password" in name.casefold() or "token" in name.casefold()


def _shape(value: Any, key: str | None = None) -> Any:
    if key and _is_sensitive(key):
        return "<redacted>"
    if isinstance(value, dict):
        return {str(name): _shape(item, str(name)) for name, item in value.items()}
    if isinstance(value, list):
        return [_shape(item) for item in value]
    if key and key.casefold() in {"id", "tmdb_id", "tmdbid", "media_id", "season", "season_number"}:
        return value
    if key in SEMANTIC_VALUES and isinstance(value, str) and value in SEMANTIC_VALUES[key]:
        return value
    if key == "success" and isinstance(value, bool):
        return value
    return None if value is None else f"<{type(value).__name__}>"


def _identity(path: str, query: dict[str, list[str]], body: Any) -> dict[str, Any]:
    values = body if isinstance(body, dict) else {}
    media_id = values.get("tmdb_id", values.get("tmdbid", values.get("media_id")))
    if media_id is None:
        media_id = query.get("tmdb_id", query.get("tmdbid", query.get("media_id", [None])))[0]
    if media_id is None and path.startswith("/api/v1/subscribe/media/"):
        media_id = path.rsplit("/", 1)[-1]
    season = values.get("season", values.get("season_number"))
    if season is None:
        season = query.get("season", query.get("season_number", [None]))[0]
    result: dict[str, Any] = {}
    if media_id is not None:
        result["media_id"] = media_id
        if values.get("media_source") == "themoviedb" or query.get("media_source") == ["themoviedb"]:
            result["tmdb_id"] = media_id
        elif isinstance(media_id, str) and re.fullmatch(r"tmdb:[1-9][0-9]*", media_id):
            result["tmdb_id"] = int(media_id.removeprefix("tmdb:"))
    if season is not None:
        result["season"] = season
    return result


def _number(value: Any, *, zero: bool = False) -> int:
    if isinstance(value, bool) or not re.fullmatch(r"0|[1-9][0-9]*", str(value)):
        raise ValueError("invalid numeric identity")
    result = int(value)
    if result == 0 and not zero:
        raise ValueError("invalid numeric identity")
    return result


def _item(body: dict, identifier: int) -> dict:
    source, media_id = body.get("media_source"), body.get("media_id")
    if not isinstance(source, str) or source not in SEMANTIC_VALUES["media_source"] or not isinstance(media_id, (str, int)) or isinstance(media_id, bool) or media_id == "":
        raise ValueError("media_source and media_id are required")
    item = {"id": identifier, "media_source": source, "media_id": str(media_id)}
    if source == "themoviedb":
        item["media_id"] = str(_number(media_id))
    for key in ["name", "year", "type"]:
        if body.get(key) is not None:
            if not isinstance(body[key], str):
                raise ValueError("invalid subscription metadata")
            if key == "type" and body[key] not in SEMANTIC_VALUES["type"]:
                raise ValueError("unsupported media type")
            item[key] = body[key]
    if body.get("season") is not None:
        item["season"] = _number(body["season"], zero=True)
    return item


def _subscription(item: dict | None) -> dict:
    """Small MP response: numeric IDs and explicit nullable metadata/defaults."""
    result = {key: None for key in ["id", "name", "year", "type", "media_source", "media_id", "tmdbid", "season", "poster", "state"]}
    result.update({"vote": 0.0, "total_episode": 0, "start_episode": 0, "lack_episode": 0})
    if item:
        result.update(item)
        result["state"] = "N"
        if item["media_source"] == "themoviedb":
            result["tmdbid"] = int(item["media_id"])
    return result


def _success(identifier: int | None = None) -> dict:
    return {"success": True, "message": None, "data": {"id": identifier} if identifier is not None else {}}


@dataclass
class CaptureState:
    record_file: Path
    username: str
    password: str
    session: str = field(default_factory=lambda: f"mock-{secrets.token_urlsafe(18)}")
    subscriptions: dict[int, dict[str, Any]] = field(default_factory=dict)
    next_subscription: int = 1
    state_file: Path | None = None
    lock: Any = field(default_factory=threading.RLock, repr=False)

    def __post_init__(self) -> None:
        if self.state_file is None:
            return
        if self.state_file.is_symlink():
            raise ValueError("capture_state_invalid")
        if self.state_file.exists():
            saved = json.loads(self.state_file.read_text())
            try:
                assert saved["version"] == 1 and saved["account_sha256"] == hashlib.sha256(self.username.encode()).hexdigest()
                assert re.fullmatch(r"mock-[A-Za-z0-9_-]{20,}", saved["session"])
                items = {_number(key): _item(row, _number(key)) for key, row in saved["subscriptions"].items()}
                assert all(set(row) <= ITEM_FIELDS and row["id"] == int(key) for key, row in saved["subscriptions"].items())
                next_id = _number(saved["next_subscription"])
                assert next_id > max(items, default=0)
            except (AssertionError, KeyError, TypeError, ValueError):
                raise ValueError("capture_state_invalid") from None
            self.session, self.subscriptions, self.next_subscription = saved["session"], items, next_id
        else:
            self.apply(self.subscriptions, self.next_subscription)

    def apply(self, items: dict[int, dict], next_id: int) -> None:
        if self.state_file is not None:
            payload = {"version": 1, "account_sha256": hashlib.sha256(self.username.encode()).hexdigest(),
                       "session": self.session, "subscriptions": items, "next_subscription": next_id}
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            temporary: Path | None = None
            try:
                with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.state_file.parent, delete=False) as stream:
                    temporary = Path(stream.name)
                    # Some NAS ACLs override creation modes; set the open file
                    # explicitly before writing even the synthetic session.
                    os.fchmod(stream.fileno(), 0o600)
                    json.dump(payload, stream, ensure_ascii=False)
                    stream.flush()
                    os.fsync(stream.fileno())
                temporary.replace(self.state_file)
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
        self.subscriptions, self.next_subscription = items, next_id

    def record(self, observation: dict[str, Any]) -> None:
        with self.lock:
            self.record_file.parent.mkdir(parents=True, exist_ok=True)
            with self.record_file.open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(observation, ensure_ascii=False, sort_keys=True) + "\n")


class CaptureHandler(BaseHTTPRequestHandler):
    server: "CaptureServer"

    def log_message(self, _format: str, *_args: object) -> None:
        return

    def _body(self) -> Any:
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length else b""
        if not raw:
            return None
        content_type = self.headers.get("Content-Type", "")
        if "application/json" in content_type:
            try:
                return json.loads(raw)
            except json.JSONDecodeError:
                return {"_invalid_json": True}
        if "application/x-www-form-urlencoded" in content_type:
            return {key: values[0] if len(values) == 1 else values for key, values in parse_qs(raw.decode("utf-8", "replace")).items()}
        return {"_opaque_body": True, "content_type": content_type.split(";", 1)[0]}

    def _respond(self, observation: dict, status: HTTPStatus, payload: Any) -> None:
        observation.update({"http_status": int(status), "response": _shape(payload)})
        self.server.state.record(observation)
        encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)
        self.close_connection = True

    def _matches(self, media_key: str, query: dict[str, list[str]]) -> list[dict]:
        prefixed = re.fullmatch(r"tmdb:([1-9][0-9]*)", media_key)
        source = "themoviedb" if prefixed else query.get("media_source", [None])[0]
        if source not in SEMANTIC_VALUES["media_source"]:
            raise ValueError("explicit media source required")
        media_id = prefixed[1] if prefixed else media_key
        season = None
        if "season" in query:
            if len(query["season"]) != 1:
                raise ValueError("one season required")
            season = _number(query["season"][0], zero=True)
        return [item for item in self.server.state.subscriptions.values()
                if item["media_source"] == source and item["media_id"] == media_id
                and (season is None or item.get("season") == season)]

    def _route(self, method: str, path: str, query: dict, body: Any, observation: dict) -> tuple[HTTPStatus, Any]:
        state = self.server.state
        if path == "/api/v1/system/ping":
            observation["outcome"] = "mock_connection_check"
            return HTTPStatus.OK, {"message": "mock MoviePilot reachable"}
        if path == "/api/v1/user/current":
            observation["outcome"] = "mock_current_user"
            return HTTPStatus.OK, {"name": state.username, "is_superuser": False}
        if method == "GET" and (path == "/api/v1/subscribe/" or path.startswith("/api/v1/subscribe/user/")):
            user_list = path != "/api/v1/subscribe/"
            observation["outcome"] = "mock_user_subscription_list" if user_list else "mock_subscription_list"
            visible = not user_list or path.rsplit("/", 1)[-1] == state.username
            return HTTPStatus.OK, [_subscription(item) for item in state.subscriptions.values()] if visible else []
        if path.startswith("/api/v1/subscribe/media/"):
            matches = self._matches(path.rsplit("/", 1)[-1], query)
            if method == "GET":
                observation["outcome"] = "mock_subscription_media_lookup"
                return HTTPStatus.OK, _subscription(matches[0] if matches else None)
            if "season" not in query and any(item.get("season") is not None for item in matches):
                raise ValueError("explicit season required for TV removal")
            identifiers = {item["id"] for item in matches}
            state.apply({key: item for key, item in state.subscriptions.items() if key not in identifiers}, state.next_subscription)
            observation["outcome"] = "mock_subscription_media_delete"
            return HTTPStatus.OK, _success()
        if method in {"GET", "DELETE"}:
            identifier = _number(path.rsplit("/", 1)[-1])
            if method == "GET":
                observation["outcome"] = "mock_subscription_detail"
                return HTTPStatus.OK, _subscription(state.subscriptions.get(identifier))
            state.apply({key: item for key, item in state.subscriptions.items() if key != identifier}, state.next_subscription)
            observation["outcome"] = "mock_subscription_delete"
            return HTTPStatus.OK, _success()
        if method == "POST":
            if not isinstance(body, dict):
                raise ValueError("subscription object required")
            item = _item(body, state.next_subscription)
            duplicates = [row for row in state.subscriptions.values() if
                          (row["media_source"], row["media_id"], row.get("type"), row.get("season")) ==
                          (item["media_source"], item["media_id"], item.get("type"), item.get("season"))]
            if duplicates:
                identifier = duplicates[0]["id"]
            else:
                identifier = item["id"]
                state.apply({**state.subscriptions, identifier: item}, identifier + 1)
            observation["outcome"] = "mock_subscription_create"
            return HTTPStatus.OK, _success(identifier)
        if not isinstance(body, dict):
            raise ValueError("subscription object required")
        identifier = _number(body.get("id"))
        if identifier not in state.subscriptions:
            observation["outcome"] = "rejected_missing_subscription"
            return HTTPStatus.NOT_FOUND, {"success": False, "message": "mock subscription not found"}
        item = _item({**state.subscriptions[identifier], **body}, identifier)
        state.apply({**state.subscriptions, identifier: item}, state.next_subscription)
        observation["outcome"] = "mock_subscription_update"
        return HTTPStatus.OK, _success(identifier)

    def _handle(self) -> None:
        method, split = self.command.upper(), urlsplit(self.path)
        path, query, body = unquote(split.path), parse_qs(split.query, keep_blank_values=True), self._body()
        user_list = method == "GET" and bool(re.fullmatch(r"/api/v1/subscribe/user/[^/]+", path))
        media_route = method in {"GET", "DELETE"} and bool(re.fullmatch(r"/api/v1/subscribe/media/[^/]+", path))
        numeric_route = method in {"GET", "DELETE"} and bool(re.fullmatch(r"/api/v1/subscribe/[1-9][0-9]*", path))
        known = (method, path) in SUPPORTED_ROUTES or user_list or media_route or numeric_route
        observation = {"method": method, "path": "/api/v1/subscribe/user/{username}" if user_list else path,
                       "query": {key: ["<redacted>" if _is_sensitive(key) else value for value in values] for key, values in query.items()},
                       "headers": sorted(self.headers.keys()), "body": _shape(body), "identity": _identity(path, query, body),
                       "known_route": known, "origin": "maintenance_probe" if self.headers.get("X-MediaAuto-Capture-Migration") == "1" else "client"}
        if not known:
            observation["outcome"] = "rejected_unknown_route"
            self._respond(observation, HTTPStatus.NOT_FOUND, {"message": "unknown route; recorded and rejected"})
            return
        if path == "/api/v1/login/access-token":
            valid = isinstance(body, dict) and body.get("username") == self.server.state.username and body.get("password") == self.server.state.password
            observation["outcome"] = "mock_login" if valid else "rejected_login"
            payload = {"access_token": self.server.state.session, "token_type": "bearer"} if valid else {"message": "invalid mock credentials"}
            self._respond(observation, HTTPStatus.OK if valid else HTTPStatus.UNAUTHORIZED, payload)
            return
        if self.headers.get("Authorization") != f"Bearer {self.server.state.session}":
            observation["outcome"] = "rejected_unauthenticated"
            self._respond(observation, HTTPStatus.UNAUTHORIZED, {"message": "mock bearer token required"})
            return
        with self.server.state.lock:
            try:
                status, payload = self._route(method, path, query, body, observation)
            except ValueError as exc:
                observation["outcome"] = "rejected_invalid_subscription"
                status, payload = HTTPStatus.UNPROCESSABLE_ENTITY, {"success": False, "message": str(exc)}
            except OSError:
                observation["outcome"] = "rejected_checkpoint_unavailable"
                status, payload = HTTPStatus.SERVICE_UNAVAILABLE, {"success": False, "message": "mock checkpoint unavailable"}
            self._respond(observation, status, payload)

    do_GET = _handle
    do_POST = _handle
    do_PUT = _handle
    do_DELETE = _handle


class CaptureServer(ThreadingHTTPServer):
    def __init__(self, address: tuple[str, int], state: CaptureState):
        super().__init__(address, CaptureHandler)
        self.state = state


def build_server(host: str, port: int, *, record_file: Path, username: str, password: str, state_file: Path | None = None) -> CaptureServer:
    return CaptureServer((host, port), CaptureState(record_file=record_file, username=username, password=password, state_file=state_file))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8716)
    parser.add_argument("--record-file", type=Path, default=Path("forward-subscription-capture.jsonl"))
    parser.add_argument("--state-file", type=Path, help="private mock checkpoint; defaults to the record file with .state.json suffix")
    parser.add_argument("--username", default="forward-capture")
    parser.add_argument("--password", default="forward-capture-password")
    parser.add_argument("--allow-lan", action="store_true", help="required for a non-loopback bind")
    args = parser.parse_args()
    if args.host not in {"127.0.0.1", "::1", "localhost"} and not args.allow_lan:
        parser.error("non-loopback binding requires --allow-lan")
    server = build_server(args.host, args.port, record_file=args.record_file, username=args.username, password=args.password,
                          state_file=args.state_file or args.record_file.with_suffix(".state.json"))
    print(f"MP contract capture mock listening on http://{args.host}:{server.server_port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
