"""Validate the single filesystem inventory against its current mount."""

import sqlite3
from app.services.library_inventory import FilesystemLibrary, inventory_config


def prepare_inventory_policy(conn: sqlite3.Connection | None, policy: dict, local_path: str) -> dict:
    policy = inventory_config(policy)
    if policy.get("rootId"):
        if conn is None:
            raise ValueError("库存连接尚未就绪")
        FilesystemLibrary(conn, policy["rootId"], policy["bindingVersion"], local_path).require_current()
    return policy
