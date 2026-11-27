"""Small immutable context carried by scoped local post-processing jobs."""

from copy import deepcopy
from pathlib import Path
from typing import Any

from app.services.filesystem_catalog.binding import verify_binding
from app.services.filesystem_catalog.reader import RootReader

_BINDING_FIELDS = ('id', 'path', 'binding_version', 'marker_sha256', 'inode')
_CONFIG_FIELDS = ('localMediaRoot', 'targetDir', 'redirectBaseURL')


def _normalize_root(value: Any) -> Any:
    if not isinstance(value, dict):
        return value
    return {key: item for key, item in value.items() if key != 'device'}


def freeze_inventory_context(config: Any, root: dict | None, *, drive_id: str | None = None) -> dict:
    return {
        'root': {key: root[key] for key in _BINDING_FIELDS} if root else None,
        'config': {key: str(getattr(config, key, '') or '') for key in _CONFIG_FIELDS},
        'driveId': drive_id,
    }


def validate_inventory_context(expected: dict | None, config: Any, root: dict | None,
                               *, drive_id: str | None = None) -> None:
    if expected is None:
        return
    actual = freeze_inventory_context(config, root, drive_id=drive_id)
    if _normalize_root(expected.get('root')) != actual['root'] or expected.get('config') != actual['config']:
        raise ValueError('followup_inventory_context_changed')
    if drive_id is not None and expected.get('driveId') != drive_id:
        raise ValueError('followup_drive_context_changed')
    if root:
        with RootReader(Path(root['path'])) as reader:
            verify_binding(reader, root)


def frozen_metadata(metadata: dict, inventory_context: dict | None) -> dict:
    return {**metadata, **({'inventoryContext': deepcopy(inventory_context)} if inventory_context is not None else {})}
