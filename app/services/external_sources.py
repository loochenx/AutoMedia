"""User-configured external sources, incremental collection and per-source retry state."""

import asyncio
import base64
import json
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any
from uuid import uuid4

from app.api_utils import to_camel
from app.config import CredentialStore
from app.contracts.external_sources import ExternalSourceCreate, ExternalSourceTest, ExternalSourceUpdate, RegisteredSourceCredentials
from app.contracts.torrent_manifest import verified_cacheable_torrent
from app.pipeline_store import iso, parse_iso, utcnow
from app.resource_catalog import ResourceCatalog
from app.services.external_feed import (
    ExternalSourceError as ExternalSourceError,
    Feed,
    FeedClient,
    public_address,
)
from app.services.external_enclosure import (
    EnclosureSourceBusy, enclosure_source_allowed, read_enclosure, validate_enclosure_path,
)
from app.services.external_manifests import MAX_AGE, MAX_ALL, MAX_PER_SOURCE
from app.services.resource_labels import source_key
from app.transactions import repository_write

POLL_INTERVAL = timedelta(minutes=30)
_ENCLOSURES_PER_BATCH = 2
_GLOBAL_BATCHES_PER_FIVE_MINUTES = 4
_ENCLOSURE_BATCH_SECONDS = 10


@dataclass(frozen=True)
class _EnclosureProof:
    metainfo: bytes
    fingerprint: str


def _validate_enclosure(source: RegisteredSourceCredentials) -> None:
    if source.enclosurePath and not (validate_enclosure_path(source.enclosurePath)
                                    and enclosure_source_allowed(source.url)):
        raise ExternalSourceError("invalid_enclosure")


def _get(conn: sqlite3.Connection, source_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM external_source WHERE id=?", (source_id,)).fetchone()
    if row is None:
        raise ExternalSourceError("not_found")
    return row


def enabled_sources(conn: sqlite3.Connection, kind: str) -> list[dict[str, Any]]:
    return [dict(row) for row in conn.execute(
        """SELECT id,name,kind,last_checked_at,last_success_at,next_run_at,error_code,
            revision,last_result_count,unsupported_count FROM external_source
            WHERE enabled=1 AND kind=? ORDER BY last_checked_at,id""",
        (kind,),
    )]


def list_sources(conn: sqlite3.Connection, source_id: str | None = None) -> list[dict[str, Any]]:
    rows = conn.execute(
        """SELECT s.id,name,kind,s.enabled,address,token_configured,last_checked_at,
            last_success_at,next_run_at,error_code,last_result_count,unsupported_count,
            s.enclosure_enabled enclosure_enabled,
            (SELECT count(*) FROM external_source_item i WHERE i.source_id=s.id) resource_count
            FROM external_source s WHERE ? IS NULL OR s.id=? ORDER BY s.rowid""",
        (source_id, source_id),
    )
    return [to_camel(dict(row)) for row in rows]


def _credentials(row: sqlite3.Row) -> RegisteredSourceCredentials:
    try:
        value = CredentialStore.get(row["credential_ref"])
        source = RegisteredSourceCredentials.model_validate_json(value or "")
        _validate_enclosure(source)
        if (row["address"] == public_address(source) and row["kind"] == source.kind
                and bool(row["enclosure_enabled"]) == bool(source.enclosurePath)):
            return source
    except (RuntimeError, ValueError):
        pass
    raise ExternalSourceError("credentials_missing")


def save_source(
    conn: sqlite3.Connection,
    payload: ExternalSourceCreate | ExternalSourceUpdate,
    source_id: str | None = None,
) -> dict[str, Any]:
    # Rotate through a fresh key. A failed DB commit must leave the old
    # endpoint and token usable together, never mixed with a different host.
    if conn.in_transaction:
        raise RuntimeError("source_config_requires_idle_connection")
    created = retired = None
    try:
        with repository_write(conn):
            if isinstance(payload, ExternalSourceCreate):
                source_id = str(uuid4())
                source = RegisteredSourceCredentials(kind=payload.kind, url=payload.url, token=payload.token,
                                                     enclosurePath=payload.enclosurePath)
                address = public_address(source)
                _validate_enclosure(source)
                created = "external." + uuid4().hex
                CredentialStore.set(created, source.model_dump_json())
                conn.execute(
                    """INSERT INTO external_source
                    (id,name,kind,enabled,address,credential_ref,token_configured,enclosure_enabled)
                    VALUES(?,?,?,?,?,?,?,?)""",
                    (source_id, payload.name, source.kind, payload.enabled, address, created, bool(source.token), bool(source.enclosurePath)),
                )
            else:
                assert source_id is not None
                row = _get(conn, source_id)
                if payload.token and payload.clearToken:
                    raise ExternalSourceError("invalid_token")
                enclosure_changed = "enclosurePath" in payload.model_fields_set
                if payload.url or payload.token or payload.clearToken or enclosure_changed:
                    # A replaced URL inherits neither credential nor attachment policy.
                    previous = None if payload.url else _credentials(row)
                    url = payload.url or (previous.url if previous else "")
                    token = (payload.token if payload.url or payload.token or payload.clearToken
                             else previous.token if previous else None)
                    path = (payload.enclosurePath if enclosure_changed else
                            previous.enclosurePath if previous else None)
                    source = RegisteredSourceCredentials(kind=row["kind"], url=url, token=token, enclosurePath=path)
                    address = public_address(source)
                    _validate_enclosure(source)
                    created = "external." + uuid4().hex
                    CredentialStore.set(created, source.model_dump_json())
                    retired = row["credential_ref"]
                    conn.execute(
                        """UPDATE external_source SET address=?,credential_ref=?,token_configured=?,enclosure_enabled=?,
                        caps_json=NULL,etag=NULL,last_modified=NULL,last_checked_at=NULL,
                        last_success_at=NULL,error_code=NULL,failures=0,next_run_at=NULL,
                        last_result_count=0,unsupported_count=0 WHERE id=?""",
                        (address, created, bool(source.token), bool(source.enclosurePath), source_id),
                    )
                conn.execute(
                    """UPDATE external_source SET name=coalesce(?,name),enabled=coalesce(?,enabled),
                    etag=NULL,last_modified=NULL,revision=revision+1 WHERE id=?""", (payload.name, payload.enabled, source_id),
                )
                conn.execute("DELETE FROM external_atom_manifest WHERE source_id=?", (source_id,))
            result = list_sources(conn, source_id)[0]
    except BaseException:
        if created:
            CredentialStore.delete(created)
        raise
    if retired:
        CredentialStore.delete(retired)
    return result


def delete_source(conn: sqlite3.Connection, source_id: str) -> None:
    if conn.in_transaction:
        raise RuntimeError("source_config_requires_idle_connection")
    with repository_write(conn):
        row = _get(conn, source_id)
        conn.execute("DELETE FROM external_source_item WHERE source_id=?", (source_id,))
        conn.execute("DELETE FROM external_source WHERE id=?", (source_id,))
    CredentialStore.delete(row["credential_ref"])


async def probe_source(source: ExternalSourceTest, *, proxy: str | None = None) -> None:
    client = FeedClient(source, proxy, None)
    if source.kind == "torznab":
        await client.capabilities()
    else:
        await client.poll()


async def probe_saved(conn: sqlite3.Connection, source_id: str, *, proxy: str | None = None) -> None:
    stored = _credentials(_get(conn, source_id))
    await probe_source(ExternalSourceTest(kind=stored.kind, url=stored.url, token=stored.token), proxy=proxy)


def _check_current(conn: sqlite3.Connection, row: sqlite3.Row) -> None:
    current = _get(conn, row["id"])
    if not current["enabled"]:
        raise ExternalSourceError("disabled")
    if current["revision"] != row["revision"] or current["last_checked_at"] != row["last_checked_at"]:
        raise ExternalSourceError("changed")


def _existing_enclosures(conn: sqlite3.Connection, source_id: str) -> dict[str, str]:
    return {row["link_hash"]: row["checked_at"] for row in conn.execute(
        "SELECT link_hash,checked_at FROM external_atom_manifest WHERE source_id=? AND proof_kind='enclosure'", (source_id,))}


async def _download_enclosures(conn: sqlite3.Connection, row: sqlite3.Row, feed: Feed,
                               checkpoint: Callable[[], None]) -> dict[str, _EnclosureProof]:
    proofs: dict[str, _EnclosureProof] = {}
    if not row["enclosure_enabled"]:
        return proofs
    now = utcnow()
    existing = _existing_enclosures(conn, row["id"])
    candidates = [(key, entry) for key, entry in feed.entries.items()
                  if entry.enclosure and not entry.inline and not iso(now - MAX_AGE) <= existing.get(key, "") <= iso(now)]
    if not candidates:
        return proofs
    # Reserve before networking, and keep the budget across restarts/cancellation.
    checkpoint()
    with repository_write(conn):
        prior = _get(conn, row["id"])["enclosure_checked_at"]
        if prior and prior > iso(now - POLL_INTERVAL):
            return proofs
        total = conn.execute("""SELECT count(*) FROM external_source WHERE enclosure_enabled=1
            AND enclosure_checked_at>?""", (iso(now - timedelta(minutes=5)),)).fetchone()[0]
        if total >= _GLOBAL_BATCHES_PER_FIVE_MINUTES:
            return proofs
        conn.execute("UPDATE external_source SET enclosure_checked_at=? WHERE id=?", (iso(now), row["id"]))
    deadline = time.monotonic() + _ENCLOSURE_BATCH_SECONDS
    for key, entry in candidates[:_ENCLOSURES_PER_BATCH]:
        checkpoint()
        assert entry.enclosure is not None
        try:
            async with asyncio.timeout(max(0.0, deadline - time.monotonic())):
                raw = await read_enclosure(entry.enclosure)
        except (EnclosureSourceBusy, TimeoutError):
            break
        if raw is None:
            # No fallback, retries, or attempts at another item after uncertain/rate-limited reads.
            break
        try:
            info, fingerprint = verified_cacheable_torrent(entry.link.url, base64.b64encode(raw).decode("ascii"))
        except ValueError:
            continue
        proofs[key] = _EnclosureProof(info, fingerprint)
    return proofs


def _ingest(catalog: ResourceCatalog, row: sqlite3.Row, feed: Feed, enclosures: dict[str, _EnclosureProof]) -> int:
    conn = catalog.conn
    count = 0
    cached = 0
    checked = iso()
    if row["kind"] == "rss":
        conn.execute("DELETE FROM external_atom_manifest WHERE source_id=? AND proof_kind='inline'", (row["id"],))
    # RSS 200 is a full snapshot; a Torznab 200 covers only returned results.
    # Neither is allowed to preserve the proof of an item that withdrew its URL.
    for key, at in _existing_enclosures(conn, row["id"]).items():
        entry = feed.entries.get(key)
        if (at < iso(utcnow() - MAX_AGE) or (entry is None and row["kind"] == "rss")
                or (entry is not None and (not entry.enclosure or entry.inline))):
            conn.execute("DELETE FROM external_atom_manifest WHERE source_id=? AND link_hash=?", (row["id"],key))
    for key, entry in feed.entries.items():
        # A feed can republish the same link under a different GUID. Use
        # transfer identity for deduplication and retain each source's evidence.
        previous = conn.execute(
            """SELECT i.source_id,i.content_hash,r.share_url,i.origin_id FROM external_source_item i
            JOIN resource_origin o ON o.id=i.origin_id
            JOIN resource_item r ON r.id=o.resource_id
            WHERE i.link_hash=? ORDER BY (i.source_id=?) DESC LIMIT 1""",
            (key, row["id"]),
        ).fetchone()
        digest = source_key(entry.title, entry.link.access_code, entry.published)
        if (row["kind"] == "rss" and previous and previous["source_id"] == row["id"]
                and previous["content_hash"] == digest):
            origin_id = previous["origin_id"]
        else:
            _, origin_id = catalog.ingest(
                row["kind"], entry.title,
                previous["share_url"] if previous and entry.link.transfer_type == "share" else entry.link.url,
                source_key=source_key(row["id"], key), source_name=row["name"],
                access_code=entry.link.access_code, published_at=entry.published,
                transfer_type=entry.link.transfer_type,
            )
            conn.execute(
                """INSERT INTO external_source_item(source_id,link_hash,origin_id,content_hash)
                VALUES(?,?,?,?) ON CONFLICT(source_id,link_hash) DO UPDATE SET
                origin_id=excluded.origin_id,content_hash=excluded.content_hash""",
                (row["id"], key, origin_id, digest),
            )
            count += 1
        if row["kind"] == "rss" and entry.inline and cached < MAX_PER_SOURCE:
            raw, fingerprint = entry.inline
            conn.execute("""INSERT OR REPLACE INTO external_atom_manifest
                (origin_id,source_id,link_hash,revision,checked_at,fingerprint,metainfo)
                VALUES(?,?,?,?,?,?,?)""", (origin_id,row["id"],key,row["revision"],checked,fingerprint,raw))
            cached += 1
        elif proof := enclosures.get(key):
            conn.execute("""INSERT OR REPLACE INTO external_atom_manifest
                (origin_id,source_id,link_hash,revision,checked_at,fingerprint,metainfo,proof_kind)
                VALUES(?,?,?,?,?,?,?,'enclosure')""",
                (origin_id,row["id"],key,row["revision"],checked,proof.fingerprint,proof.metainfo))
    conn.execute("""DELETE FROM external_atom_manifest WHERE origin_id IN (
        SELECT origin_id FROM external_atom_manifest WHERE source_id=? ORDER BY checked_at DESC,origin_id LIMIT -1 OFFSET ?
    )""", (row["id"], MAX_PER_SOURCE))
    conn.execute("""DELETE FROM external_atom_manifest WHERE origin_id IN (
        SELECT origin_id FROM external_atom_manifest ORDER BY checked_at DESC,origin_id LIMIT -1 OFFSET ?
    )""", (MAX_ALL,))
    return count


def _failure(conn: sqlite3.Connection, row: sqlite3.Row, error: ExternalSourceError) -> None:
    now = utcnow()
    earliest = now + timedelta(minutes=min(360, 5 * 2 ** min(7, row["failures"])))
    retry = max(earliest, parse_iso(error.retry_at) or earliest)
    with repository_write(conn):
        _check_current(conn, row)
        conn.execute(
            """UPDATE external_source SET last_checked_at=?,error_code=?,failures=failures+1,
            next_run_at=?,last_result_count=0,unsupported_count=0,caps_json=NULL WHERE id=?""",
            (iso(now), error.code, iso(retry), row["id"]),
        )
    error.retry_at = iso(retry)


async def fetch_source(
    conn: sqlite3.Connection,
    source_id: str,
    *,
    query: str | None = None,
    season: int | None = None,
    episode: int | None = None,
    proxy: str | None = None,
    checkpoint: Callable[[], None] | None = None,
    catalog: ResourceCatalog | None = None,
) -> int:
    """Fetch one source. The scheduler owns polling cadence and classification."""
    if catalog is not None and catalog.conn is not conn:
        raise ValueError("source_catalog_connection_mismatch")
    row = _get(conn, source_id)
    if not row["enabled"]:
        raise ExternalSourceError("disabled")
    if row["error_code"] and (due := parse_iso(row["next_run_at"])) and due > utcnow():
        raise ExternalSourceError(row["error_code"], row["next_run_at"])
    if row["kind"] == "torznab" and not (query or "").strip():
        raise ValueError("torznab_query_required")

    def check() -> None:
        if checkpoint:
            checkpoint()
        _check_current(conn, row)

    caps_json = row["caps_json"]
    feed: Feed | None
    try:
        client = FeedClient(_credentials(row), proxy, check)
        if row["kind"] == "torznab":
            caps = json.loads(caps_json) if caps_json else await client.capabilities()
            caps_json = json.dumps(caps)
            feed = await client.search(caps, str(query), season, episode)
        else:
            # A feed validator cannot renew a separately downloaded file; ask for
            # the current feed document again when its enclosure budget reopens.
            unfetched = parse_iso(row["enclosure_checked_at"])
            recheck = row["enclosure_enabled"] and bool(unfetched and unfetched <= utcnow() - MAX_AGE)
            feed = await client.poll(None if recheck else row["etag"], None if recheck else row["last_modified"])
        enclosure_proofs = await _download_enclosures(conn, row, feed, check) if feed else {}
    except ExternalSourceError as exc:
        _failure(conn, row, exc)
        raise
    check()
    # The validators must never advance past a failed or interrupted ingest.
    with repository_write(conn):
        _check_current(conn, row)
        count = _ingest(catalog or ResourceCatalog(conn), row, feed, enclosure_proofs) if feed else 0
        now = utcnow()
        if feed is None and row["kind"] == "rss" and (row["etag"] or row["last_modified"]):
            # A conditional 304 validates the same registered feed snapshot only.
            conn.execute("""UPDATE external_atom_manifest SET checked_at=?
                WHERE source_id=? AND revision=? AND proof_kind='inline'""", (iso(now), row["id"], row["revision"]))
        next_run = iso(now + POLL_INTERVAL) if row["kind"] == "rss" else None
        conn.execute(
            """UPDATE external_source SET last_checked_at=?,last_success_at=?,next_run_at=?,
            error_code=NULL,failures=0,caps_json=?,last_result_count=?,unsupported_count=?,
            etag=?,last_modified=? WHERE id=?""",
            (iso(now), iso(now), next_run, caps_json, count, feed.unsupported if feed else 0,
             feed.etag if feed else row["etag"], feed.last_modified if feed else row["last_modified"],
             source_id),
        )
    return count
