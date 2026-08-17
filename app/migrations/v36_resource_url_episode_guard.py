"""Exclude episode-looking fragments inside provider URLs during reparsing."""

import sqlite3

from app.migrations.v35_resource_episode_markers import reparse


VERSION = "v36_resource_url_episode_guard"


def apply(conn: sqlite3.Connection) -> None:
    reparse(conn, VERSION)
