"""Explicit single-request status observation. There is no worker, replay, or transfer action here."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
import sqlite3
import time
from typing import Any, Callable

import httpx

from app.application.transfer_evidence import operation_digest
from app.domain import download_link_hash, is_115_share, resource_url_hash, transfer_type_for_url
from app.file_work import catalog_connection
from app.repositories import write_transaction
from app.services import bounded_transfer_status as remote
from app.services.pan115 import Pan115Client, _parse_provider_timestamp
from app.services.pan115_guard import (
    Pan115CircuitOpenError,
    Pan115CredentialError,
    Pan115TransientError,
    Pan115PermanentError,
)

DAY, ACCOUNT_GAP, REQUEST_GAP, QUEUE_TTL = 86400, 1800, 21600, 30
# Hold only explicit, in-flight requests; never start, schedule or replay a query.
_inflight: set[asyncio.Task] = set()


@dataclass
class Permission:
    active: bool = True
    sent: bool = False


@dataclass(frozen=True)
class Scope:
    key: str
    account: str
    drive: str
    match: remote.Match
    receipt_state: str


class ScopeChanged(ValueError):
    pass


def _scope(conn: sqlite3.Connection, task: str) -> Scope | None:
    r = conn.execute(
        """SELECT t.id,t.drive_id,t.url,t.url_hash,t.target_dir,t.selected_file_ids_json,
        t.transfer_type,t.submitted_at,t.provider_target_cid,b.drive_id AS bound_drive,b.path AS bound_path,
        b.cid AS bound_cid,b.expected_json AS bound_files,e.operation_sha256,e.account_key,
        e.provider_ref,e.target_cid, e.receipt_state, cfg.value AS credential
      FROM pipeline_task p JOIN transfer_job_task l ON l.task_id=p.id AND l.transfer_job_id=p.transfer_job_id
      JOIN transfer_job t ON t.id=l.transfer_job_id AND p.cloud_drive_id=t.drive_id
      JOIN transfer_request_evidence e ON e.transfer_id=t.id AND e.attempt_at=t.submitted_at AND e.drive_id=t.drive_id
          AND e.source_hash=t.url_hash AND e.kind=t.transfer_type AND e.submission='accepted' AND e.reason='response'
      LEFT JOIN transfer_target_binding b ON b.transfer_id=t.id
      JOIN cloud_drive_instance d ON d.id=t.drive_id AND d.kind='pan115'
      JOIN cloud_drive_config cfg ON cfg.drive_id=t.drive_id AND cfg.key='cookie'
      WHERE p.id=?""",
        (task,),
    ).fetchone()
    if not r:
        return None
    key, cid, url = r["account_key"], r["target_cid"], r["url"]
    if (
        not key
        or key != remote.account_key(r["credential"])
        or not cid
        or cid == "0"
        or any(v and v != cid for v in (r["provider_target_cid"], r["bound_cid"]))
        or (r["bound_drive"] and r["bound_drive"] != r["drive_id"])
        or r["operation_sha256"] != operation_digest(dict(r))
        or _parse_provider_timestamp(r["submitted_at"]) is None
        or not url
        or resource_url_hash(url) != r["url_hash"]
        or transfer_type_for_url(url) != r["transfer_type"]
    ):
        return None
    if r["transfer_type"] == "share" and is_115_share(url, allow_code115=True):
        source = Pan115Client._share_credentials(url)[0]
    elif r["transfer_type"] in ("magnet", "ed2k"):
        source = download_link_hash(url) or ""
    else:
        return None
    ref = r["provider_ref"] or ""
    if not remote.REF.fullmatch(source) or not remote.stable_ref(ref, source):
        return None
    # A single provider fact must never be claimed by two original submissions.
    # Treat stable ids as unique per account and endpoint, even across 115 drive aliases.
    # Historical records on this same drive lacking principal evidence are also blockers.
    if conn.execute(
        """SELECT 1 FROM transfer_request_evidence
        WHERE provider_ref=? AND (account_key=? OR drive_id=?)
        AND (kind='share')=(?='share') AND NOT (transfer_id=? AND attempt_at=?) LIMIT 1""",
        (ref, key, r["drive_id"], r["transfer_type"], r["id"], r["submitted_at"]),
    ).fetchone():
        return None
    match = remote.Match(r["transfer_type"], ref, source, cid, r["submitted_at"])
    parts = [
        r["id"],
        r["drive_id"],
        key,
        r["url_hash"],
        cid,
        r["submitted_at"],
        r["operation_sha256"],
        ref,
        r["transfer_type"],
    ]
    digest = hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()
    return Scope(digest, key, r["drive_id"], match, r["receipt_state"])


def _at(value: float) -> str:
    return datetime.fromtimestamp(value, timezone.utc).isoformat()


def _guarded(conn: sqlite3.Connection, s: Scope, now: float) -> bool:
    if os.getenv("AUTOMEDIA_PAUSE_ACQUISITION") == "1":
        return True
    if conn.execute(
        "SELECT 1 FROM transfer_observation WHERE account_key=? AND dispatched=1 AND outcome='checking' LIMIT 1",
        (s.account,),
    ).fetchone():
        # Unknown outcome after a process crash: do not try another alias/account query.
        return True
    if conn.execute(
        "SELECT 1 FROM transfer_observation_hold WHERE account_key=? AND until_time>?",
        (s.account, now),
    ).fetchone():
        return True
    # Read locally only the account component of drives with an existing risk marker.
    for r in conn.execute("""SELECT g.drive_id,g.credential_valid,g.circuit_until,c.value
            FROM pan115_runtime_state g LEFT JOIN cloud_drive_config c ON c.drive_id=g.drive_id AND c.key='cookie'
            WHERE g.credential_valid=0 OR g.circuit_until IS NOT NULL"""):
        deadline = _parse_provider_timestamp(r["circuit_until"])
        if not (r["credential_valid"] == 0 or (deadline and deadline.timestamp() > now)):
            continue
        if r["drive_id"] == s.drive or remote.account_key(r["value"]) == s.account:
            return True
    return False


def _proof(conn: sqlite3.Connection, scope: Scope) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT outcome,finished FROM transfer_observation WHERE scope_key=? AND dispatched=1 AND finished IS NOT NULL AND outcome IN ('processing','completed','failed') ORDER BY started DESC LIMIT 1",
        (scope.key,),
    ).fetchone()


def confirmed_local(conn: sqlite3.Connection, task: str) -> tuple[str, str] | None:
    """Project local observations only while the exact original request is still bound."""
    scope = _scope(conn, task)
    proof = _proof(conn, scope) if scope else None
    return (proof["outcome"], _at(proof["finished"])) if proof else None


def _view(conn: sqlite3.Connection, task: str, now: float, s: Scope | None) -> dict:
    if not s:
        linked = conn.execute(
            "SELECT transfer_job_id FROM pipeline_task WHERE id=?", (task,)
        ).fetchone()
        if not linked:
            raise KeyError(task)
        return dict(
            availability="unbound" if linked[0] else "no_request",
            scopeKey=None,
            latest=None,
            checkedAt=None,
            confirmed=None,
            confirmedAt=None,
        )
    proof = _proof(conn, s)
    row = conn.execute(
        "SELECT * FROM transfer_observation WHERE scope_key=? ORDER BY started DESC LIMIT 1",
        (s.key,),
    ).fetchone()
    last = row["outcome"] if row else None
    if row and last == "checking" and row["started"] + 90 < now:
        last = "unconfirmed"  # a crash is not a reason to retry a spent operation
    state = "available"
    if s.receipt_state in ("completed", "failed") or (
        proof and proof["outcome"] in ("completed", "failed")
    ):
        state = "resolved"
    elif row and last == "checking":
        state = "checking"
    elif _guarded(conn, s, now):
        state = "protected"
    elif row and row["started"] > now - REQUEST_GAP:
        state = "cooldown"
    else:
        n, recent = conn.execute(
            "SELECT COUNT(*),MAX(started) FROM transfer_observation WHERE account_key=? AND started>?",
            (s.account, now - DAY),
        ).fetchone()
        if n >= 2 or (recent is not None and recent > now - ACCOUNT_GAP):
            state = "cooldown"
    return dict(
        availability=state,
        scopeKey=s.key if state == "available" else None,
        confirmed=proof["outcome"] if proof else None,
        confirmedAt=_at(proof["finished"]) if proof else None,
        latest=last,
        checkedAt=_at(row["finished"] or row["started"]) if row else None,
    )


def view(conn: sqlite3.Connection, task: str) -> dict:
    return _view(conn, task, time.time(), _scope(conn, task))


async def check(
    conn: sqlite3.Connection,
    task: str,
    key: str,
    op: str,
    resolve: Callable[[str], tuple[dict, Any]],
) -> dict:
    start = time.time()
    with write_transaction(conn):
        s = _scope(conn, task)
        if not s or s.key != key:
            raise ScopeChanged("原请求无法核对，请刷新本地记录")
        prior = conn.execute(
            "SELECT scope_key,task_id FROM transfer_observation WHERE operation_id=?", (op,)
        ).fetchone()
        if prior and (prior["scope_key"], prior["task_id"]) != (key, task):
            raise ScopeChanged("核对操作与原请求不符")
        v = _view(conn, task, start, s)
        if prior or v["availability"] != "available":
            return v
        conn.execute(
            "INSERT INTO transfer_observation(operation_id,scope_key,task_id,account_key,started,outcome) VALUES(?,?,?,?,?,'checking')",
            (op, key, task, s.account, start),
        )
    # Own the ephemeral connection independently of the request middleware. After
    # a socket has fired, closing the browser must not discard a risk signal.
    path = next(r[2] for r in conn.execute("PRAGMA database_list") if r[1] == "main")
    permission = Permission()
    try:
        _, client = resolve(s.drive)
        if client.instance_id != s.drive or remote.account_key(client.cookie) != s.account:
            raise ScopeChanged()
    except (ScopeChanged, RuntimeError, KeyError):
        with write_transaction(conn):
            conn.execute(
                "UPDATE transfer_observation SET outcome='changed',finished=? WHERE operation_id=?",
                (time.time(), op),
            )
        return view(conn, task)
    work = asyncio.create_task(_complete(path, s, task, op, start, client, permission))
    _inflight.add(work)

    def settled(done: asyncio.Task) -> None:
        _inflight.discard(done)
        if not done.cancelled():
            done.exception()  # also drain if the browser disconnected

    work.add_done_callback(settled)
    try:
        return await asyncio.shield(work)
    finally:
        permission.active = False


async def _complete(
    path: str,
    s: Scope,
    task: str,
    op: str,
    start: float,
    client: Pan115Client,
    permission: Permission,
) -> dict:
    conn = catalog_connection(path)
    try:
        return await _observe_and_record(conn, s, task, op, start, client, permission)
    finally:
        conn.close()


async def _observe_and_record(
    conn: sqlite3.Connection,
    s: Scope,
    task: str,
    op: str,
    start: float,
    client: Pan115Client,
    permission: Permission,
) -> dict:
    outcome = "unconfirmed"
    protected_seconds = 0
    try:

        def fence() -> None:
            now = time.time()
            if (
                not permission.active
                or permission.sent
                or not start <= now < start + QUEUE_TTL
                or _scope(conn, task) != s
                or _guarded(conn, s, now)
            ):
                raise ScopeChanged()
            with write_transaction(conn):
                conn.execute(
                    "UPDATE transfer_observation SET dispatched=1 WHERE operation_id=?", (op,)
                )
            permission.sent = True

        try:
            # If a coordinator backlog outlasts the permit, its queued closure can never send.
            async with asyncio.timeout(QUEUE_TTL + 25):
                outcome = await remote.observe(client, s.match, fence)
        finally:
            permission.active = False
    except ScopeChanged:
        outcome = "changed"
    except (Pan115CircuitOpenError, Pan115CredentialError) as exc:
        outcome = "protected"
        protected_seconds = max(DAY, int(getattr(exc, "retry_after", 0)))
    except Pan115PermanentError as exc:
        if exc.status_code == 403:
            outcome, protected_seconds = "protected", DAY
        else:
            outcome = "unavailable"
    except (
        Pan115TransientError,
        httpx.HTTPError,
        RuntimeError,
        TimeoutError,
    ):
        outcome = "unavailable"
    end = time.time()
    with write_transaction(conn):
        if protected_seconds:
            conn.execute(
                """INSERT INTO transfer_observation_hold VALUES(?,?) ON CONFLICT(account_key)
                DO UPDATE SET until_time=MAX(until_time,excluded.until_time)""",
                (s.account, end + protected_seconds),
            )
        if _scope(conn, task) != s:
            outcome = "changed"
        conn.execute(
            "UPDATE transfer_observation SET outcome=?,finished=? WHERE operation_id=? AND outcome='checking'",
            (outcome, end, op),
        )
        return view(conn, task)
