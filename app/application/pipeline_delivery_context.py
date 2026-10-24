"""Freeze an opt-in task's delivery boundary without a provider client.

Disabling delivery stops new task capture. Existing tasks keep their policy and
must pass the frozen account, mount, paths, naming and key checks on recovery.
No function here creates a signing key or upgrades an existing legacy task.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlsplit

from app.services.filesystem_catalog.binding import verify_binding
from app.services.filesystem_catalog.reader import CatalogReadError, RootReader
from app.services.organizer import identity_title


class DeliveryContextError(ValueError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(value: Any) -> str:
    return hashlib.sha256(_json(value).encode()).hexdigest()


def read_delivery_key(path: Path) -> bytes:
    """Read the existing regular key, without a cache or a creation fallback."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or not 32 <= info.st_size <= 4096:
                raise DeliveryContextError("delivery_key_invalid")
            raw = os.read(fd, 4097)
            current = os.stat(path, follow_symlinks=False)
            if len(raw) != info.st_size or (info.st_dev, info.st_ino, info.st_mtime_ns) != (
                current.st_dev, current.st_ino, current.st_mtime_ns
            ):
                raise DeliveryContextError("delivery_key_changed")
            return raw
        finally:
            os.close(fd)
    except OSError:
        raise DeliveryContextError("delivery_key_unavailable") from None


def prepare_delivery_config(value: Any) -> dict:
    if value is None:
        return {"enabled": False}
    if not isinstance(value, dict) or type(value.get("enabled")) is not bool:
        raise DeliveryContextError("delivery_config_invalid")
    if set(value) - {"enabled", "rootId", "driveId", "scope"}:
        raise DeliveryContextError("delivery_config_invalid")
    if value["enabled"] and (value.get("scope") != "all" or any(
        not isinstance(value.get(key), str) or not value[key].strip() for key in ("rootId", "driveId")
    )):
        raise DeliveryContextError("delivery_scope_required")
    return dict(value)


def _settings(config: Any) -> dict:
    values = {key: getattr(config, key, None) for key in (
        "localMediaRoot", "targetDir", "tempDir", "redirectBaseURL", "organizeDedupeRule", "strReplaceRules",
    )}
    for key in ("targetDir", "tempDir"):
        path = values[key]
        if (
            not isinstance(path, str) or not path.startswith("/") or path.startswith("//") or path == "/"
            or str(PurePosixPath(path)) != path or ".." in PurePosixPath(path).parts
            or "\\" in path or "\x00" in path
        ):
            raise DeliveryContextError("delivery_config_path_invalid")
    local = values["localMediaRoot"]
    if not isinstance(local, str) or not Path(local).is_absolute() or str(Path(local)) != local or ".." in Path(local).parts:
        raise DeliveryContextError("delivery_config_path_invalid")
    try:
        url = urlsplit(values["redirectBaseURL"])
        if (url.scheme not in {"http", "https"} or not url.hostname or url.username or url.password
            or url.query or url.fragment or url.hostname.lower() in {"localhost", "127.0.0.1", "::1", "0.0.0.0"}):
            raise ValueError
    except (TypeError, ValueError, AttributeError):
        raise DeliveryContextError("delivery_redirect_invalid") from None
    return values


@dataclass(frozen=True)
class FrozenDeliveryContext:
    schema: int
    root_id: str
    binding_version: int
    root_binding_sha256: str
    local_root: str
    cloud_root: str
    temp_root: str
    transfer_target_dir: str
    drive_id: str
    credentials_sha256: str
    signing_key_sha256: str
    settings_sha256: str
    redirect_base_url: str
    naming_json: str
    tmdb_id: int
    media_kind: str
    season: int
    episode: int

    def serialize(self) -> str:
        return _json(asdict(self))


def _root(conn: sqlite3.Connection, root_id: str) -> dict:
    row = conn.execute("SELECT * FROM asset_root WHERE id=?", (root_id,)).fetchone()
    if row is None:
        raise DeliveryContextError("delivery_root_missing")
    root = dict(row)
    try:
        with RootReader(Path(root["path"])) as reader:
            verify_binding(reader, root)
    except (CatalogReadError, OSError, ValueError):
        raise DeliveryContextError("delivery_root_binding_invalid") from None
    return root


def _binding(root: dict) -> str:
    # Change sequences and scan freshness legitimately change between stages.
    # All immutable mount identity fields are included, regardless of schema.
    return _digest({key: value for key, value in root.items() if key not in {
        "change_seq", "health", "reason", "published_scan_id", "created_at", "updated_at",
    }})


def capture_delivery_context(
    conn: sqlite3.Connection, config: Any, drives: list[dict], subscription: dict,
    season: int, episode: int, *, signing_key_path: Path,
) -> FrozenDeliveryContext | None:
    policy = prepare_delivery_config(getattr(config, "assetDelivery", None))
    if not policy["enabled"]:
        return None
    settings = _settings(config)
    root = _root(conn, policy["rootId"])
    if root["path"] != settings["localMediaRoot"] or root["health"] != "healthy":
        raise DeliveryContextError("delivery_root_not_ready")
    drive = next((d for d in drives if d["id"] == policy["driveId"] and d["kind"] == "pan115"), None)
    if drive is None:
        raise DeliveryContextError("delivery_drive_missing")
    kind = str(subscription["kind"])
    if type(season) is not int or type(episode) is not int or (
        kind == "movie" and (season, episode) != (0, 0)
    ) or (kind == "tv" and (season < 0 or episode < 1)):
        raise DeliveryContextError("delivery_episode_invalid")
    naming = {key: subscription.get(key) for key in (
        "title", "release_date", "first_air_date", "tmdb_id", "category",
    )}
    identity = identity_title({"title": subscription["title"], "tmdb_id": subscription["tmdb_id"]}, naming)
    return FrozenDeliveryContext(
        schema=1, root_id=root["id"], binding_version=int(root["binding_version"]),
        root_binding_sha256=_binding(root), local_root=root["path"], cloud_root=settings["targetDir"],
        temp_root=settings["tempDir"], transfer_target_dir=f"{settings['tempDir']}/{identity}",
        drive_id=drive["id"], credentials_sha256=_digest(drive.get("configs", {})),
        signing_key_sha256=hashlib.sha256(read_delivery_key(signing_key_path)).hexdigest(),
        settings_sha256=_digest(settings), redirect_base_url=settings["redirectBaseURL"],
        naming_json=_json(naming), tmdb_id=int(subscription["tmdb_id"]), media_kind=kind,
        season=season, episode=episode,
    )


def validate_delivery_context(
    conn: sqlite3.Connection, config: Any, drives: list[dict], task: dict, *, signing_key_path: Path,
) -> FrozenDeliveryContext | None:
    policy = task.get("completion_policy", "legacy_emby")
    if policy in {"legacy_emby", "legacy_dual"}:
        raise DeliveryContextError("delivery_policy_retired")
    if policy != "asset_delivery_v1":
        raise DeliveryContextError("delivery_policy_unknown")
    try:
        value = json.loads(task["delivery_context_json"])
        context = FrozenDeliveryContext(**value)
        if (
            type(context.schema) is not int or context.schema != 1
            or any(type(value[field]) is not int for field in ("binding_version", "tmdb_id", "season", "episode"))
            or context.binding_version < 1 or context.tmdb_id <= 0
            or any(not isinstance(v, str) or not v for k, v in value.items() if k not in {
                "schema", "binding_version", "tmdb_id", "season", "episode",
            })
            or any(re.fullmatch(r"[0-9a-f]{64}", value[field]) is None for field in (
                "root_binding_sha256", "credentials_sha256", "signing_key_sha256", "settings_sha256",
            ))
        ):
            raise ValueError
    except (ValueError, TypeError, KeyError):
        raise DeliveryContextError("delivery_context_invalid") from None
    if (task["tmdb_id"], task["media_kind"], task["season"], task["episode"]) != (
        context.tmdb_id, context.media_kind, context.season, context.episode,
    ) or task.get("frozen_cloud_root") != context.cloud_root:
        raise DeliveryContextError("delivery_task_identity_changed")
    settings = _settings(config)
    if _digest(settings) != context.settings_sha256 or any((
        settings["localMediaRoot"] != context.local_root, settings["targetDir"] != context.cloud_root,
        settings["tempDir"] != context.temp_root, settings["redirectBaseURL"] != context.redirect_base_url,
    )):
        raise DeliveryContextError("delivery_configuration_changed")
    root = _root(conn, context.root_id)
    if _binding(root) != context.root_binding_sha256 or root["binding_version"] != context.binding_version:
        raise DeliveryContextError("delivery_binding_changed")
    drive = next((d for d in drives if d["id"] == context.drive_id and d["kind"] == "pan115"), None)
    if drive is None or _digest(drive.get("configs", {})) != context.credentials_sha256:
        raise DeliveryContextError("delivery_account_changed")
    if hashlib.sha256(read_delivery_key(signing_key_path)).hexdigest() != context.signing_key_sha256:
        raise DeliveryContextError("delivery_key_changed")
    if task.get("cloud_drive_id") not in {None, context.drive_id}:
        raise DeliveryContextError("delivery_task_drive_changed")
    return context
