"""Opt-in Agent upload relay. No scan, scheduler, provider call or media write."""

import argparse
import asyncio
from contextlib import AbstractContextManager, asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import gzip
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import time
from typing import Any, Callable
from urllib.parse import parse_qs, urlsplit
import zlib

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
import httpx

from app.contracts.strm import verify_redirect_signature
from app.services.filesystem_catalog.reader import CatalogReadError, RootReader, load_signing_key
from app.services.strm_video_sizes import parse_video_pointer
from app.services.video_size_publication import (
    SizeGeneration,
    SizePublicationError,
    entry_validity,
    load_size_publication,
    publication_read_lock,
)


MAX_WIRE = 8 * 1024 * 1024
MAX_JSON = 32 * 1024 * 1024
MAX_EVIDENCE_AGE = 30 * 86400
MAX_ENTRIES = 100_000
DEFAULT_SNAPSHOT_LEASE_SECONDS = 5 * 60
UPLOADS = {"/agent/v1/changes": "upserts", "/agent/v1/snapshot/batch": "items"}
SNAPSHOT = {"/agent/v1/snapshot/begin", "/agent/v1/snapshot/commit"}
HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
       "te", "trailer", "transfer-encoding", "upgrade", "host", "content-length"}


class SizeRelayError(ValueError):
    """Only stable codes, never request bodies or credentials."""


def sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def pairs(values):
    result = {}
    for key, value in values:
        if key in result:
            raise SizeRelayError("duplicate_json_key")
        result[key] = value
    return result


def decode(raw: bytes) -> Any:
    try:
        return json.loads(raw, object_pairs_hook=pairs,
                          parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
    except (ValueError, UnicodeError, RecursionError):
        raise SizeRelayError("invalid_json") from None


def read_private(path: Path, limit: int = 1024 * 1024) -> bytes:
    with RootReader(path.absolute().parent) as reader:
        return reader.read(path.name, limit).data


def integer(value: Any, minimum: int = 1) -> bool:
    return type(value) is int and minimum <= value <= (1 << 63) - 1


def valid_ref(ref: Any) -> bool:
    return (isinstance(ref, str) and bool(ref) and "\\" not in ref
            and not any(ord(c) < 32 or ord(c) == 127 for c in ref)
            and all(part not in {"", ".", ".."} for part in ref.split("/")))


def body_json(raw: bytes, encoding: str = "") -> Any:
    if len(raw) > MAX_WIRE:
        raise SizeRelayError("request_too_large")
    encoding = encoding.strip().lower()
    if encoding not in {"", "gzip"}:
        raise SizeRelayError("unsupported_encoding")
    if encoding == "gzip":
        try:
            decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
            raw = decoder.decompress(raw, MAX_JSON + 1)
            if len(raw) > MAX_JSON or not decoder.eof or decoder.unused_data or decoder.unconsumed_tail:
                raise ValueError
        except (ValueError, zlib.error):
            raise SizeRelayError("invalid_or_oversized_gzip") from None
    return decode(raw)


@dataclass(frozen=True)
class SizeEvidence:
    ref: str
    strm_sha256: str
    cloud_identity_digest: str
    strm_size_bytes: int
    video_size_bytes: int
    mtime: int


class SizePolicy:
    def __init__(self, manifest: dict, root: Path, identity_file: Path, key_file: Path,
                 *, clock: Callable[[], float] = time.time,
                 require_entry_times: bool = False,
                 managed_drive_ids: frozenset[str] = frozenset()):
        try:
            assert manifest["schema"] == 1 and manifest["enabled"] is True
            self.agent_id = manifest["agent_id"]
            self.drive_account_id = manifest["drive_account_id"]
            self.token_sha256 = manifest["agent_token_sha256"]
            observed = datetime.fromisoformat(manifest["observed_at"])
            expires = datetime.fromisoformat(manifest["expires_at"])
            assert observed.tzinfo is not None and expires.tzinfo is not None
            self.observed_at = observed.astimezone(timezone.utc).timestamp()
            self.expires_at = expires.astimezone(timezone.utc).timestamp()
            assert 0 < self.expires_at - self.observed_at <= MAX_EVIDENCE_AGE
            assert isinstance(self.token_sha256, str) and len(bytes.fromhex(self.token_sha256)) == 32
            assert all(isinstance(s, str) and s for s in (self.agent_id, self.drive_account_id))
            entries = manifest["entries"]
            assert isinstance(entries, list) and 1 <= len(entries) <= MAX_ENTRIES
            self.entries = {e["ref"]: SizeEvidence(**e) for e in entries}
            assert len(self.entries) == len(entries)
            self.validity = entry_validity(manifest, required=require_entry_times)
            assert set(self.validity) == set(self.entries)
            for ref, e in self.entries.items():
                assert valid_ref(ref) and "/" in ref and ref.endswith(".strm")
                assert len(bytes.fromhex(e.strm_sha256)) == len(bytes.fromhex(e.cloud_identity_digest)) == 32
                assert integer(e.strm_size_bytes) and e.strm_size_bytes <= 65536
                assert integer(e.video_size_bytes) and e.video_size_bytes > e.strm_size_bytes
                assert integer(e.mtime, 0)
        except (AssertionError, ValueError, TypeError, KeyError, AttributeError):
            raise SizeRelayError("invalid_manifest") from None
        self.root, self.identity_file, self.key_file = root, identity_file, key_file
        if (not isinstance(managed_drive_ids, frozenset)
            or any(not isinstance(drive_id, str) or not drive_id for drive_id in managed_drive_ids)):
            raise SizeRelayError("invalid_manifest")
        self.managed_drive_ids = managed_drive_ids
        self.clock = clock

    def identity(self, authorization: str | None = None) -> None:
        current = decode(read_private(self.identity_file, 65536))
        if (not isinstance(current, dict) or current.get("agentId") != self.agent_id
            or str(current.get("driveAccountId")) != self.drive_account_id
            or not isinstance(current.get("token"), str)
            or not hmac.compare_digest(sha(current["token"].encode()), self.token_sha256)):
            raise SizeRelayError("agent_binding_changed")
        if authorization is not None:
            expected = "Bearer " + current["token"]
            if not hmac.compare_digest(authorization.encode(), expected.encode()):
                raise SizeRelayError("authorization_mismatch")

    def validate_files(self, refs: set[str] | None = None) -> None:
        now = self.clock()
        key = load_signing_key(self.key_file)
        with RootReader(self.root) as reader:
            for e in self.entries.values():
                if refs is not None and e.ref not in refs:
                    continue
                observed, expires = self.validity[e.ref]
                if not observed - 300 <= now < expires:
                    raise SizeRelayError("size_evidence_expired")
                data = reader.read(e.ref, 65536)
                if (data.size != e.strm_size_bytes or sha(data.data) != e.strm_sha256
                    or data.mtime_ns // 1_000_000_000 != e.mtime):
                    raise SizeRelayError("strm_evidence_changed")
                try:
                    value = data.data.decode("utf-8-sig").strip()
                    parts = urlsplit(value)
                    q = parse_qs(parts.query)
                    assert len(value.splitlines()) == 1 and parts.scheme in {"http", "https"}
                    assert parts.hostname and not parts.username and not parts.password and not parts.fragment
                    assert parts.path == "/redirect"
                    assert all(len(q.get(k, [])) == 1 for k in ("path", "pickcode", "driveId", "sig"))
                    path, pc, drive, sig = (q[k][0] for k in ("path", "pickcode", "driveId", "sig"))
                    assert path.startswith("/") and drive and pc
                    assert not self.managed_drive_ids or drive in self.managed_drive_ids
                    assert verify_redirect_signature(path, pc, drive, sig, key)
                    assert sha((drive + "\x00" + pc).encode()) == e.cloud_identity_digest
                except (ValueError, UnicodeError, AssertionError):
                    raise SizeRelayError("strm_binding_changed") from None
            if not reader.unchanged():
                raise SizeRelayError("media_root_changed")

    def _reject_unknown_managed(self, refs: set[str] | None = None) -> None:
        """Reject signed files owned by this evidence account but absent from it."""
        if not self.managed_drive_ids:
            return
        requested_candidates: set[str] = set()
        if refs is not None:
            requested_candidates = {
                ref for ref in refs
                if valid_ref(ref) and ref.lower().endswith(".strm") and ref not in self.entries
            }
            # Ordinary changes and deletes must not become dependent on the
            # media mount or signing key merely because lifecycle mode is on.
            if not requested_candidates:
                return
        key = load_signing_key(self.key_file)
        with RootReader(self.root, max_entries=MAX_ENTRIES) as reader:
            if refs is None:
                issues: list[dict[str, str]] = []
                candidates = {
                    ref for ref in reader.files(issues)
                    if ref.lower().endswith(".strm") and ref not in self.entries
                }
                if issues:
                    raise SizeRelayError("managed_scope_unavailable")
            else:
                candidates = requested_candidates
            for ref in candidates:
                try:
                    data = reader.read(ref, 65_536)
                except CatalogReadError:
                    raise SizeRelayError("managed_scope_unavailable") from None
                try:
                    parse_video_pointer(data.data, key, self.managed_drive_ids)
                except CatalogReadError:
                    # Only a valid signature for a frozen account establishes
                    # ownership. Names and extensions alone never do.
                    continue
                raise SizeRelayError("size_evidence_pending")
            if not reader.unchanged() or (refs is None and not reader.directories_unchanged()):
                raise SizeRelayError("media_root_changed")

    def validate_complete_files(self) -> None:
        self.validate_files()
        self._reject_unknown_managed()

    def rewrite(self, path: str, raw: bytes, encoding: str = "") -> tuple[bytes, int]:
        if len(raw) > MAX_WIRE:
            raise SizeRelayError("request_too_large")
        if path not in UPLOADS and path not in SNAPSHOT:
            return raw, 0
        if path in SNAPSHOT:
            self.validate_complete_files()
            return raw, 0
        value = body_json(raw, encoding)
        field = UPLOADS[path]
        if not isinstance(value, dict) or not isinstance(value.get(field, []), list) or len(value.get(field, [])) > 5000:
            raise SizeRelayError("invalid_node_batch")
        if path == "/agent/v1/snapshot/batch" and field not in value:
            raise SizeRelayError("invalid_node_batch")
        if path == "/agent/v1/changes":
            deletes = value.get("deletes", [])
            if (not isinstance(deletes, list) or len(deletes) > 5000
                or any(not valid_ref(d) for d in deletes)
                or len(set(deletes)) != len(deletes)):
                raise SizeRelayError("invalid_deletes")
            if any(ref == d or ref.startswith(d + "/") for d in deletes for ref in self.entries):
                raise SizeRelayError("protected_delete_requires_retirement")
        nodes = value.get(field, [])
        unknown_refs: set[str] = set()
        for node in nodes:
            if isinstance(node, dict) and node.get("isDir") is False:
                ref = node.get("ref")
                if isinstance(ref, str):
                    unknown_refs.add(ref)
        self._reject_unknown_managed(unknown_refs)
        changed, seen = 0, set()
        for node in nodes:
            if not isinstance(node, dict):
                raise SizeRelayError("invalid_node")
            ref = node.get("ref")
            if not isinstance(ref, str):
                raise SizeRelayError("invalid_node_ref")
            e = self.entries.get(ref)
            if e is None:
                continue
            parent, name = ref.rsplit("/", 1)
            if (ref in seen or node.get("isDir") is not False or node.get("name") != name
                or node.get("parentRef") != parent or type(node.get("mtime")) is not int
                or node["mtime"] != e.mtime or not integer(node.get("size"))
                or node["size"] not in {e.strm_size_bytes, e.video_size_bytes}):
                raise SizeRelayError("protected_node_changed")
            seen.add(ref)
            if node["size"] != e.video_size_bytes:
                node["size"] = e.video_size_bytes
                changed += 1
        if seen:
            self.validate_files(seen)
        if not changed:
            return raw, 0
        output = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
        output = gzip.compress(output, mtime=0) if encoding.strip().lower() == "gzip" else output
        if len(output) > MAX_WIRE:
            raise SizeRelayError("request_too_large")
        return output, changed


@dataclass(frozen=True)
class LoadedPolicy:
    policy: SizePolicy
    revision: SizeGeneration | None


class PolicySource:
    """Reload one immutable generation while its publication lock is held."""

    dynamic = True

    def __init__(self, evidence_dir: Path, status_dir: Path, root: Path,
                 identity_file: Path, key_file: Path,
                 *, clock: Callable[[], float] = time.time):
        self.active_path = evidence_dir.absolute() / "active.json"
        self.status_dir = status_dir.absolute()
        self.root = root
        self.identity_file = identity_file
        self.key_file = key_file
        self.clock = clock

    def load(self) -> LoadedPolicy:
        loaded = load_size_publication(self.active_path, "relay")
        evidence = load_size_publication(self.active_path, "evidence")
        if (loaded.revision != evidence.revision
            or loaded.revision.generation is None or loaded.revision.bundle_sha256 is None):
            raise SizePublicationError("size_publication_generation_required")
        account_context = evidence.manifest.get("account_context")
        if (not isinstance(account_context, dict) or not account_context
            or any(not isinstance(key, str) or not key or not isinstance(value, str)
                   or re.fullmatch(r"[0-9a-f]{64}", value) is None
                   for key, value in account_context.items())):
            raise SizePublicationError("size_publication_invalid")
        return LoadedPolicy(
            SizePolicy(
                loaded.manifest,
                self.root,
                self.identity_file,
                self.key_file,
                clock=self.clock,
                require_entry_times=True,
                managed_drive_ids=frozenset(account_context),
            ),
            loaded.revision,
        )

    def locked(self) -> AbstractContextManager[None]:
        return publication_read_lock(self.active_path)

    def _write_status(self, filename: str, value: dict) -> None:
        raw = json.dumps(value, ensure_ascii=False, sort_keys=True,
                         separators=(",", ":"), allow_nan=False).encode()
        temporary = f".{filename}-" + hashlib.sha256(os.urandom(32)).hexdigest()
        with RootReader(self.status_dir) as reader:
            fd = os.open(
                temporary,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o644,
                dir_fd=reader.fd,
            )
            try:
                os.fchmod(fd, 0o644)
                with os.fdopen(fd, "wb", closefd=False) as stream:
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, filename, src_dir_fd=reader.fd, dst_dir_fd=reader.fd)
                os.fsync(reader.fd)
                if not reader.unchanged():
                    raise SizePublicationError("size_status_directory_changed")
            finally:
                os.close(fd)
                try:
                    os.unlink(temporary, dir_fd=reader.fd)
                except FileNotFoundError:
                    pass

    def acknowledge_capability(self, loaded: LoadedPolicy) -> None:
        revision = loaded.revision
        if revision is None or revision.generation is None or revision.bundle_sha256 is None:
            raise SizePublicationError("size_publication_generation_required")
        self._write_status("capability.json", {
            "mode": "directory",
            "generation": revision.generation,
            "bundle_sha256": revision.bundle_sha256,
            "pointer_sha256": revision.pointer_sha256,
            "validated_at": datetime.fromtimestamp(self.clock(), timezone.utc).isoformat(),
            "scope_count": len(loaded.policy.entries),
            "identity_verified": True,
        })

    def acknowledge(self, loaded: LoadedPolicy) -> None:
        revision = loaded.revision
        if revision is None or revision.generation is None or revision.bundle_sha256 is None:
            raise SizePublicationError("size_publication_generation_required")
        self._write_status("loaded.json", {
            "generation": revision.generation,
            "bundle_sha256": revision.bundle_sha256,
            "pointer_sha256": revision.pointer_sha256,
            "validated_at": datetime.fromtimestamp(self.clock(), timezone.utc).isoformat(),
            "scope_count": len(loaded.policy.entries),
            "ready": True,
        })




def end_headers(headers) -> dict:
    nominated = {s.strip().lower() for s in headers.get("connection", "").split(",")}
    return {key: value for key, value in headers.items() if key.lower() not in HOP | nominated}


def create_app(
    policy: PolicySource,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    snapshot_lease_seconds: float = DEFAULT_SNAPSHOT_LEASE_SECONDS,
) -> FastAPI:
    if not isinstance(snapshot_lease_seconds, (int, float)) or not 0 < snapshot_lease_seconds <= 3600:
        raise ValueError("invalid_snapshot_lease")
    source = policy
    client = httpx.AsyncClient(base_url="https://drivemby.com", trust_env=False,
                              follow_redirects=False, timeout=25, transport=transport)
    request_lock = asyncio.Lock()
    snapshot: dict[str, Any] = {
        "epoch": None,
        "seen": set(),
        "batches": {},
        "policy": None,
        "revision": None,
        "lease": None,
        "deadline": 0.0,
        "token": 0,
        "timer": None,
    }
    committed: dict[str, Any] = {}

    def reset_snapshot() -> None:
        timer = snapshot.get("timer")
        if timer is not None:
            timer.cancel()
        lease = snapshot.get("lease")
        snapshot.update(
            epoch=None,
            seen=set(),
            batches={},
            policy=None,
            revision=None,
            lease=None,
            deadline=0.0,
            token=snapshot["token"] + 1,
            timer=None,
        )
        if lease is not None:
            lease.__exit__(None, None, None)

    async def expire_snapshot(token: int) -> None:
        async with request_lock:
            if snapshot["token"] == token and snapshot["epoch"] is not None:
                reset_snapshot()

    def arm_snapshot_timer() -> None:
        token = snapshot["token"]
        loop = asyncio.get_running_loop()

        def trigger() -> None:
            asyncio.create_task(expire_snapshot(token))

        snapshot["timer"] = loop.call_later(snapshot_lease_seconds, trigger)

    @asynccontextmanager
    async def lifespan(_):
        try:
            yield
        finally:
            reset_snapshot()
            await client.aclose()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.rewritten_nodes = 0
    app.state.blocked_requests = 0

    @app.get("/healthz")
    async def health():
        async with request_lock:
            lease = source.locked()
            entered = False
            try:
                lease.__enter__()
                entered = True
                loaded = source.load()
                loaded.policy.identity()
                source.acknowledge_capability(loaded)
                loaded.policy.validate_complete_files()
                source.acknowledge(loaded)
            except (ValueError, OSError):
                return JSONResponse(
                    {"ready": False, "reason": "evidence_requires_review"}, status_code=503,
                )
            finally:
                if entered:
                    lease.__exit__(None, None, None)
            revision = loaded.revision
            return JSONResponse({
                "ready": True,
                "scope_count": len(loaded.policy.entries),
                "generation": revision.generation if revision is not None else None,
                "bundle_sha256": revision.bundle_sha256 if revision is not None else None,
                "pointer_sha256": revision.pointer_sha256 if revision is not None else None,
                "rewritten_nodes": app.state.rewritten_nodes,
                "blocked_requests": app.state.blocked_requests,
            })

    @app.post("/agent/v1/{tail:path}")
    async def relay(tail: str, request: Request):
        async with request_lock:
            return await forward(tail, request)

    async def forward(tail: str, request: Request):
        path = "/agent/v1/" + tail
        if not tail or any(p in {"", ".", ".."} for p in tail.split("/")) or request.url.query:
            return JSONResponse({"error": "unsupported_agent_path"}, status_code=400)
        sent = False
        transient_lease: AbstractContextManager[None] | None = None
        loaded: LoadedPolicy | None = None
        try:
            if path.endswith("/snapshot/begin") and snapshot["epoch"] is not None:
                reset_snapshot()
            if path in {"/agent/v1/snapshot/batch", "/agent/v1/snapshot/commit"} \
                    and snapshot["epoch"] is not None:
                if asyncio.get_running_loop().time() >= snapshot["deadline"]:
                    reset_snapshot()
                    raise SizeRelayError("snapshot_lease_expired")
                loaded = source.load()
                if loaded.revision != snapshot["revision"]:
                    reset_snapshot()
                    raise SizeRelayError("snapshot_generation_changed")
                loaded = LoadedPolicy(snapshot["policy"], snapshot["revision"])
            else:
                candidate_lease = source.locked()
                candidate_lease.__enter__()
                transient_lease = candidate_lease
                loaded = source.load()
            active_policy = loaded.policy
            active_policy.identity(request.headers.get("authorization", ""))
            raw = bytearray()
            async for part in request.stream():
                raw.extend(part)
                if len(raw) > MAX_WIRE:
                    raise SizeRelayError("request_too_large")
            body, changed = active_policy.rewrite(
                path, bytes(raw), request.headers.get("content-encoding", ""),
            )
            if changed and any("signature" in h.lower() or "digest" in h.lower()
                               or h.lower() in {"content-md5", "x-content-sha256"} for h in request.headers):
                raise SizeRelayError("unsupported_body_authentication")
            value = body_json(body, request.headers.get("content-encoding", "")) if path in SNAPSHOT | set(UPLOADS) else {}
            if path in SNAPSHOT | set(UPLOADS) and not isinstance(value, dict):
                raise SizeRelayError("invalid_agent_body")
            batch_key = ""
            batch_refs: set[str] = set()
            if path in {"/agent/v1/snapshot/batch", "/agent/v1/snapshot/commit"}:
                epoch = value.get("epoch")
                if not integer(epoch):
                    raise SizeRelayError("invalid_snapshot_epoch")
                if (path.endswith("commit") and committed.get("epoch") == epoch
                    and committed.get("revision") == loaded.revision):
                    return committed["response"]
                if epoch != snapshot["epoch"]:
                    raise SizeRelayError("snapshot_begin_not_observed")
                if path.endswith("batch"):
                    batch_key = sha(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode())
                    if batch_key in snapshot["batches"]:
                        return snapshot["batches"][batch_key]
                    batch_refs = {
                        n["ref"] for n in value["items"] if n["ref"] in active_policy.entries
                    }
                    if snapshot["seen"] & batch_refs:
                        raise SizeRelayError("duplicate_protected_snapshot_node")
                    if len(snapshot["batches"]) >= 512:
                        raise SizeRelayError("snapshot_batch_limit")
                elif snapshot["seen"] != set(active_policy.entries):
                    raise SizeRelayError("snapshot_protected_files_incomplete")
            # Re-read the frozen account and files immediately before forwarding.
            active_policy.identity(request.headers.get("authorization", ""))
            if path in SNAPSHOT:
                active_policy.validate_complete_files()
            elif path == "/agent/v1/snapshot/batch" and batch_refs:
                active_policy.validate_files(batch_refs)
            elif path == "/agent/v1/changes":
                selected_refs = {
                    n["ref"] for n in value.get("upserts", [])
                    if n.get("ref") in active_policy.entries
                }
                if selected_refs:
                    active_policy.validate_files(selected_refs)
            headers = end_headers(request.headers)
            # Begin ACKs must remain parseable by the relay regardless of httpx extras.
            headers["accept-encoding"] = "identity"
            sent = True

            async def exchange() -> tuple[Response, bytearray, str]:
                upstream = await client.send(
                    client.build_request("POST", path, content=body, headers=headers), stream=True,
                )
                try:
                    response_body = bytearray()
                    async for chunk in upstream.aiter_raw():
                        response_body.extend(chunk)
                        if len(response_body) > MAX_JSON:
                            raise SizeRelayError("response_too_large")
                    response_headers = end_headers(upstream.headers)
                    result = Response(
                        bytes(response_body),
                        status_code=upstream.status_code,
                        headers=response_headers,
                    )
                    return result, response_body, upstream.headers.get("content-encoding", "")
                finally:
                    await upstream.aclose()

            if (path in {"/agent/v1/snapshot/batch", "/agent/v1/snapshot/commit"}
                and snapshot["epoch"] is not None):
                try:
                    async with asyncio.timeout_at(snapshot["deadline"]):
                        result, response_body, response_encoding = await exchange()
                except TimeoutError:
                    raise SizeRelayError("snapshot_lease_expired") from None
            else:
                result, response_body, response_encoding = await exchange()
            after = source.load()
            if after.revision != loaded.revision:
                if path in SNAPSHOT | {"/agent/v1/snapshot/batch"}:
                    reset_snapshot()
                raise SizeRelayError("size_publication_changed")
            if 200 <= result.status_code < 300:
                if path.endswith("/snapshot/begin"):
                    reply = body_json(bytes(response_body), response_encoding)
                    epoch = reply.get("epoch") if isinstance(reply, dict) else None
                    if not integer(epoch):
                        raise SizeRelayError("invalid_upstream_epoch")
                    if transient_lease is None:
                        raise SizeRelayError("snapshot_lock_unavailable")
                    snapshot.update(
                        epoch=epoch,
                        seen=set(),
                        batches={},
                        policy=active_policy,
                        revision=loaded.revision,
                        lease=transient_lease,
                        deadline=asyncio.get_running_loop().time() + snapshot_lease_seconds,
                        token=snapshot["token"] + 1,
                    )
                    transient_lease = None
                    arm_snapshot_timer()
                    committed.clear()
                elif path.endswith("/snapshot/batch"):
                    snapshot["seen"].update(batch_refs)
                    snapshot["batches"][batch_key] = result
                elif path.endswith("/snapshot/commit"):
                    committed.update(
                        epoch=value["epoch"], response=result, revision=loaded.revision,
                    )
                    reset_snapshot()
            app.state.rewritten_nodes += changed
            return result
        except (ValueError, OSError) as exc:
            app.state.blocked_requests += 1
            if sent and path in SNAPSHOT | set(UPLOADS):
                reset_snapshot()
            code = str(exc) if isinstance(exc, SizeRelayError) else "evidence_unavailable"
            if isinstance(exc, SizePublicationError):
                code = str(exc)
            return JSONResponse({"error": code}, status_code=502 if sent else 409)
        except (httpx.HTTPError, httpx.StreamError):
            if path in SNAPSHOT | set(UPLOADS):
                reset_snapshot()
            return JSONResponse({"error": "official_upstream_unavailable"}, status_code=502)
        finally:
            if transient_lease is not None:
                transient_lease.__exit__(None, None, None)

    return app


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence-dir", type=Path, required=True)
    parser.add_argument("--status-dir", type=Path, required=True)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--agent-identity", required=True, type=Path)
    parser.add_argument("--signing-key", required=True, type=Path)
    parser.add_argument("--port", type=int, default=8099)
    parser.add_argument("--snapshot-lease-seconds", type=float,
                        default=DEFAULT_SNAPSHOT_LEASE_SECONDS)
    args = parser.parse_args()
    policy = PolicySource(args.evidence_dir, args.status_dir, args.root,
                          args.agent_identity, args.signing_key)
    import uvicorn
    # Only the Agent in this network namespace can reach the relay. No URL logging.
    uvicorn.run(
        create_app(policy, snapshot_lease_seconds=args.snapshot_lease_seconds),
        host="127.0.0.1",
        port=args.port,
        access_log=False,
        log_level="warning",
    )


if __name__ == "__main__":
    main()
