"""Release identity, independent of application startup and private configuration."""

import json
import os
from pathlib import Path
import re
from datetime import datetime, timezone

VERSION = "4.0.46"


def version_label(value: object) -> str | None:
    """Only real release numbers are user-facing versions; never infer from hashes."""
    if not isinstance(value, str):
        return None
    if re.fullmatch(r"v?(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", value):
        return "v" + value.removeprefix("v")
    return None


def image_version(metadata: dict) -> str | None:
    labels = metadata.get("Config", {}).get("Labels") or {}
    value = labels.get("org.opencontainers.image.version")
    if isinstance(value, str):
        base, marker, revision = value.partition("-beta.")
        if marker and version_label(base) and re.fullmatch(r"[a-f0-9]{12}", revision):
            commit = labels.get("org.opencontainers.image.revision")
            if isinstance(commit, str) and re.fullmatch(r"[a-f0-9]{40}", commit) and commit.startswith(revision):
                return f"{version_label(base)}-beta.{revision}"
    return version_label(value)


PUBLIC_UPDATE_TAGS = frozenset({'latest', 'main', 'master', 'stable', 'edge', 'nightly', 'dev', 'beta', 'alpha', 'rc', 'release'})


def official_image_version(metadata: dict, *, tag: str | None = None) -> str | None:
    """Official rolling images have build dates, not invented release numbers."""
    labels = metadata.get("Config", {}).get("Labels") or {}
    for key in ("org.opencontainers.image.version", "org.label-schema.version", "version"):
        if version := version_label(labels.get(key)):
            return version
    channel = 'Tag ' + tag if tag in PUBLIC_UPDATE_TAGS else None
    for raw in (labels.get("org.opencontainers.image.created"), metadata.get("Created")):
        if not isinstance(raw, str):
            continue
        try:
            date = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            continue
        if date.tzinfo is not None and 2000 <= date.year <= 2100:
            build = date.astimezone(timezone.utc).date().isoformat()
            return channel + ' · 构建 ' + build if channel else '滚动构建 ' + build
    return channel


def active_version() -> str:
    root = os.getenv("AUTOMEDIA_CODE_ROOT")
    if root:
        try:
            value = json.loads((Path(root) / "current/code-release.json").read_bytes())["version"]
            return value.removeprefix("v")
        except FileNotFoundError:
            pass
    return VERSION
