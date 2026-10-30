"""Stable fingerprints for numbering claims and their derived rules."""

import hashlib
import json
import sqlite3
from collections.abc import Iterable, Mapping
from typing import Any

from app.services.resource_parsing import PARSER_VERSION

ALIAS_POLICY_VERSION = 2


def origin_fingerprint(origin: Mapping[str, Any]) -> str:
    values = [PARSER_VERSION, *[origin.get(key) for key in (
        "title", "work_title", "published_at", "observed_coverage_json", "structured_works_json",
        "structured_season", "structured_episodes_json")]]
    return hashlib.sha256(json.dumps(values, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def evidence_digest(evidence: Iterable[Mapping[str, Any]]) -> str:
    values = sorted((str(row.get("origin_id") or ""), str(row.get("fingerprint") or ""),
                     int(row["season"]), tuple(row["episodes"])) for row in evidence)
    return hashlib.sha256(json.dumps([ALIAS_POLICY_VERSION, values], sort_keys=True).encode()).hexdigest()


def rule_digest(conn: sqlite3.Connection, tmdb_id: int, evidence: Iterable[Mapping[str, Any]]) -> str:
    dates = [tuple(row) for row in conn.execute(
        "SELECT season,episode,air_date FROM tmdb_episode_cache WHERE tmdb_id=? ORDER BY season,episode", (tmdb_id,))]
    return hashlib.sha256(json.dumps([evidence_digest(evidence), dates], sort_keys=True).encode()).hexdigest()
