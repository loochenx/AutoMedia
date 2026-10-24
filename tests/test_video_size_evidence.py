import hashlib
import json
import os
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode

import pytest

from app.contracts.strm import redirect_signature
from app.services.video_size_evidence import VideoSizeEvidence, VideoSizeEvidenceError


KEY = b"active-video-size-signing-key-32-bytes"
NOW = datetime(2026, 10, 16, 8, 0, tzinfo=timezone.utc)


def signed_strm(path="/Media/movie.mkv", pickcode="private-pc", drive="drive-a"):
    signature = redirect_signature(path, pickcode, drive, KEY)
    query = urlencode({"path": path, "pickcode": pickcode, "driveId": drive, "sig": signature})
    return f"http://nas:11580/redirect?{query}".encode()


def setup_local(tmp_path: Path):
    root = tmp_path / "media"
    ref = "电影/某片/某片.strm"
    target = root / ref
    target.parent.mkdir(parents=True)
    raw = signed_strm()
    target.write_bytes(raw)
    stamp = int(NOW.timestamp()) - 120
    os.utime(target, ns=(stamp * 1_000_000_000, stamp * 1_000_000_000))
    key_path = tmp_path / "strm-sign.key"
    key_path.write_bytes(KEY)
    return root, ref, target, raw, key_path


def manifest(root: Path, ref: str, target: Path, raw: bytes, *, listed=True, expired=False):
    observed = NOW - timedelta(days=31 if expired else 1)
    expires = observed + timedelta(days=30)
    entries = []
    if listed:
        entries.append(
            {
                "ref": ref,
                "strm_sha256": hashlib.sha256(raw).hexdigest(),
                "cloud_identity_digest": hashlib.sha256(b"drive-a\x00private-pc").hexdigest(),
                "strm_size_bytes": len(raw),
                "video_size_bytes": 45_143_006_536,
                "mtime": target.stat().st_mtime_ns // 1_000_000_000,
            }
        )
    return {
        "schema": 1,
        "complete": True,
        "root": str(root.absolute()),
        "root_id": "catalog-root",
        "binding_version": 1,
        "job_id": str(uuid.uuid4()),
        "account_context": {"drive-a": hashlib.sha256(b"account-config").hexdigest()},
        "observed_at": observed.isoformat(),
        "expires_at": expires.isoformat(),
        "entries": entries,
        "issues": [],
        "counts": {"entries": len(entries), "issues": 0},
    }


def write_active(tmp_path: Path, value: dict) -> Path:
    from app.services.video_size_publication import encode, digest
    active = tmp_path / "video-size-evidence" / "active.json"
    (active.parent / "generations").mkdir(parents=True)
    generation = str(uuid.uuid4())
    value = {**value, "entry_times": {entry["ref"]:{"observed_at":value["observed_at"], "expires_at":value["expires_at"]} for entry in value["entries"]}}
    relay = {**value, "enabled":True}
    raw = encode({"schema":1,"generation":generation,"evidence":value,"relay":relay})
    (active.parent/"generations"/(generation+".json")).write_bytes(raw)
    active.write_bytes(encode({"schema":1,"kind":"video-size-generation-pointer","generation":generation,"bundle_sha256":digest(raw)}))
    return active


def lookup(active: Path, key_path: Path):
    return VideoSizeEvidence(active, key_path, clock=lambda: NOW.timestamp())


def test_valid_listed_entry_returns_real_video_size(tmp_path):
    root, ref, target, raw, key_path = setup_local(tmp_path)
    active = write_active(tmp_path, manifest(root, ref, target, raw))

    proof = lookup(active, key_path).lookup(root, ref, raw)

    assert proof.size == 45_143_006_536
    assert proof.source == "active"


def test_absent_active_and_unlisted_ref_keep_physical_strm_size(tmp_path):
    root, ref, target, raw, key_path = setup_local(tmp_path)
    absent = tmp_path / "video-size-evidence" / "active.json"
    assert lookup(absent, key_path).lookup(root, ref, raw).size == len(raw)

    # Published scope cannot silently substitute STRM bytes for a missing video size.
    active = write_active(tmp_path, manifest(root, ref, target, raw, listed=False, expired=True))
    with pytest.raises(VideoSizeEvidenceError, match="active_size_evidence_pending"):
        lookup(active, key_path).lookup(root, ref, raw)


def test_listed_expired_evidence_is_pending_not_physical_fallback(tmp_path):
    root, ref, target, raw, key_path = setup_local(tmp_path)
    active = write_active(tmp_path, manifest(root, ref, target, raw, expired=True))

    with pytest.raises(VideoSizeEvidenceError, match="^active_size_evidence_expired$"):
        lookup(active, key_path).lookup(root, ref, raw)


@pytest.mark.parametrize("change", ["content", "mtime", "digest"])
def test_listed_file_or_cloud_binding_change_fails_closed(tmp_path, change):
    root, ref, target, raw, key_path = setup_local(tmp_path)
    value = manifest(root, ref, target, raw)
    if change == "content":
        target.write_bytes(raw + b"\n")
    elif change == "mtime":
        stamp = target.stat().st_mtime_ns + 1_000_000_000
        os.utime(target, ns=(stamp, stamp))
    else:
        value["entries"][0]["cloud_identity_digest"] = hashlib.sha256(b"other").hexdigest()
    active = write_active(tmp_path, value)

    with pytest.raises(
        VideoSizeEvidenceError,
        match="^(active_size_file_changed|active_size_binding_changed)$",
    ):
        lookup(active, key_path).lookup(root, ref, raw)


def test_root_binding_mismatch_fails_closed(tmp_path):
    root, ref, target, raw, key_path = setup_local(tmp_path)
    value = manifest(root, ref, target, raw)
    value["root"] = str(tmp_path / "other-media")
    active = write_active(tmp_path, value)

    with pytest.raises(VideoSizeEvidenceError, match="^active_size_root_changed$"):
        lookup(active, key_path).lookup(root, ref, raw)


def test_active_symlink_and_duplicate_json_keys_are_rejected(tmp_path):
    root, ref, target, raw, key_path = setup_local(tmp_path)
    value = manifest(root, ref, target, raw)
    evidence_dir = tmp_path / "video-size-evidence"
    evidence_dir.mkdir()
    real = evidence_dir / "real.json"
    real.write_text(json.dumps(value))
    active = evidence_dir / "active.json"
    active.symlink_to(real)
    with pytest.raises(VideoSizeEvidenceError, match="^active_size_evidence_invalid$"):
        lookup(active, key_path).lookup(root, ref, raw)

    active.unlink()
    active.write_text('{"schema":1,"schema":1}', encoding="utf-8")
    with pytest.raises(VideoSizeEvidenceError, match="^active_size_evidence_invalid$"):
        lookup(active, key_path).lookup(root, ref, raw)


def test_error_codes_do_not_include_url_signature_or_pickcode(tmp_path):
    root, ref, target, raw, key_path = setup_local(tmp_path)
    value = manifest(root, ref, target, raw)
    value["entries"][0]["strm_sha256"] = "0" * 64
    active = write_active(tmp_path, value)

    with pytest.raises(VideoSizeEvidenceError) as caught:
        lookup(active, key_path).lookup(root, ref, raw)
    text = str(caught.value)
    assert "private-pc" not in text and "sig=" not in text and "/Media/" not in text


def publish_generation(active, value, previous=None):
    from app.services.video_size_publication import SizePublicationStore
    value['entry_times'] = {e['ref']: {k: value[k] for k in ('observed_at', 'expires_at')}
                            for e in value['entries']}
    relay = {'schema': 1, 'enabled': True, 'agent_id': 'fixture-agent', 'drive_account_id': 'fixture-source',
             'agent_token_sha256': '1' * 64,
             **{k: value[k] for k in ('observed_at', 'expires_at', 'entries', 'entry_times')}}
    store = SizePublicationStore(active)
    revision = store.prepare(value, relay)
    store.activate(revision, previous, validate=lambda: None)
    return revision


def test_pointer_reload_returns_revision_and_pending_for_new_file(tmp_path):
    root, ref, target, raw, key = setup_local(tmp_path)
    active = tmp_path / 'video-size-evidence/active.json'
    first = publish_generation(active, manifest(root, ref, target, raw))
    reader = lookup(active, key)
    assert reader.lookup(root, ref, raw).revision == first
    second = publish_generation(active, manifest(root, ref, target, raw), first.pointer_sha256)
    proof = reader.lookup(root, ref, raw)
    assert proof.revision == second and proof.size == 45143006536
    with pytest.raises(VideoSizeEvidenceError, match='active_size_evidence_pending'):
        reader.lookup(root, '电影/new.strm', raw)
    active.write_text('{bad-pointer')
    with pytest.raises(VideoSizeEvidenceError, match='active_size_evidence_invalid'):
        reader.lookup(root, ref, raw)


def test_per_file_validity_does_not_expire_a_newer_file_or_renew_an_old_one(tmp_path):
    from app.services.video_size_publication import SizePublicationStore
    root, ref, target, raw, key = setup_local(tmp_path)
    value = manifest(root, ref, target, raw, expired=True)
    other = target.with_name('new.strm')
    other.write_bytes(raw)
    fresh = manifest(root, '电影/某片/new.strm', other, raw)
    value['entries'].extend(fresh['entries'])
    value['entry_times'] = {
        ref: {k: value[k] for k in ('observed_at', 'expires_at')},
        '电影/某片/new.strm': {k: fresh[k] for k in ('observed_at', 'expires_at')},
    }
    relay = {'schema': 1, 'enabled': True,
             **{k: value[k] for k in ('observed_at', 'expires_at', 'entries', 'entry_times')}}
    active = tmp_path / 'video-size-evidence/active.json'
    store = SizePublicationStore(active)
    revision = store.prepare(value, relay)
    store.activate(revision, None, validate=lambda: None)
    reader = lookup(active, key)
    with pytest.raises(VideoSizeEvidenceError, match='active_size_evidence_expired'):
        reader.lookup(root, ref, raw)
    assert reader.lookup(root, '电影/某片/new.strm', raw).size == 45143006536
