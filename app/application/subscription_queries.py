"""Read subscription progress on the connection owned by the current caller."""

import sqlite3
from collections.abc import Callable
from typing import Any

from app.application.inventory_reconciliation import subscription_counts
from app.config import AppConfig
from app.repositories import SubscriptionRepo
from app.services.library_inventory import InventoryUnavailable, LibraryInventory


class SubscriptionQueries:
    def __init__(self, conn: sqlite3.Connection, config: Callable[[], AppConfig]):
        self.conn = conn
        self.config = config

    def list(
        self, include_archived: bool = False, *, archived_only: bool = False,
    ) -> list[dict[str, Any]]:
        subscriptions = SubscriptionRepo(self.conn).fetch_all(
            include_archived, archived_only=archived_only,
        )
        if not subscriptions:
            return []
        try:
            library = LibraryInventory(self.conn, self.config).local_reader()
        except InventoryUnavailable:
            library = None
        return subscription_counts(self.conn, library, subscriptions)
