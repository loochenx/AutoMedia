"""Preview-bound local deletion; changed or unverified files always survive."""

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any, Callable, Sequence

from app.services.filesystem_catalog.reader import CatalogReadError, FileRead, RootReader
from app.services.local_media import LocalMediaWrites


def orphan_fingerprint(value: FileRead) -> str:
    return json.dumps({"sha256": hashlib.sha256(value.data).hexdigest(),
                       "size": value.size, "mtime_ns": value.mtime_ns,
                       "inode": value.inode, "ctime_ns": value.ctime_ns}, sort_keys=True)


def _durable_orphan_fingerprint(raw: str) -> dict[str, Any]:
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("orphan_changed")
    return {key: item for key, item in value.items() if key != "device"}


def delete_orphans(conn: sqlite3.Connection, config: Any, paths: Sequence[str], *,
                   root_snapshot: dict | None = None, owner_id: str | None = None,
                   cancel_check: Callable[[], bool] | None = None) -> dict:
    from app.db import StrmOrphanRepo

    repo = StrmOrphanRepo(conn)
    root = Path(config.localMediaRoot).absolute()
    snapshots = {row["path"]: row for row in repo.fetch_all()}
    deleted, rejected = [], []
    writes = LocalMediaWrites(conn, config, root=root_snapshot, owner_id=owner_id)
    cancelled = cancel_check or (lambda: False)
    try:
        for raw in dict.fromkeys(paths[:5000]):
            if cancelled():
                raise CatalogReadError("scan_cancelled")
            path = Path(raw)
            row = snapshots.get(str(path))
            if not row or not row["fingerprint_json"] or path.suffix.lower() != ".strm":
                rejected.append(raw)
                continue
            try:
                ref = path.relative_to(root).as_posix()
                with RootReader(root) as reader:
                    current = reader.read(ref, 65536)
                    if _durable_orphan_fingerprint(orphan_fingerprint(current)) != _durable_orphan_fingerprint(row["fingerprint_json"]):
                        raise ValueError("orphan_changed")
                    writes.remove(path, expected=current)
            except (OSError, ValueError):
                rejected.append(raw)
                continue
            deleted.append(str(path))
    finally:
        repo.forget(deleted)
    return {"deleted": len(deleted), "rejected": rejected}
