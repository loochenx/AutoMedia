"""Release identity, independent of application startup and private configuration."""

import re

VERSION = "4.0.1"


def version_label(value: object) -> str | None:
    """Only real release numbers are user-facing versions; never infer from hashes."""
    if not isinstance(value, str):
        return None
    if re.fullmatch(r"v?(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", value):
        return "v" + value.removeprefix("v")
    return None


def image_version(metadata: dict) -> str | None:
    labels = metadata.get("Config", {}).get("Labels") or {}
    return version_label(labels.get("org.opencontainers.image.version"))
