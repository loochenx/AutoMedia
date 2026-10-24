"""Small execution capabilities shared by independent job handlers."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Callable

from app.config import AppConfig
from app.job_center.store import JobStore


@dataclass(frozen=True)
class JobExecution:
    conn: sqlite3.Connection
    jobs: JobStore
    checkpoint: Callable[[str], None]
    public: Callable[[dict], dict]
    config: Callable[[], AppConfig]
