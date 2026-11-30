import asyncio
import copy
import hashlib
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode

import httpx
import pytest

from app.contracts.strm import redirect_signature
from app.services import video_size_head_exception as subject
from app.services.video_size_head_exception import (
    HEAD_USER_AGENT,
    VideoSizeHeadExceptionError,
    supplement_missing_sizes,
)


KEY = b"video-size-evidence-signing-key-32-bytes"
ACCOUNT_DIGEST = "a" * 64
AGENT_DIGEST = "b" * 64


class UnreadableBody(httpx.AsyncByteStream):
    def __init__(self):
        self.iterated = False
        self.closed = False

    async def __aiter__(self):
        self.iterated = True
        raise AssertionError("HEAD response body must not be read")
        yield b"unreachable"

    async def aclose(self):
        self.closed = True


def strm_bytes(
    path: str = "/Media/Show/S01E185.mkv",
    pickcode: str = "private-pickcode",
    drive_id: str = "drive-a",
) -> bytes:
    signature = redirect_signature(path, pickcode, drive_id, KEY)
    query = urlencode(
        {"path": path, "pickcode": pickcode, "driveId": drive_id, "sig": signature}
    )
    # The source authority is deliberately untrusted. The service must replace it.
    return f"https://untrusted.example/redirect?{query}".encode()


def fixture_context(tmp_path: Path, *, reason: str = "source_file_missing"):
    root = tmp_path / "media"
    root.mkdir()
    ref = "Show/Season 01/S01E185.strm"
    target = root / ref
    target.parent.mkdir(parents=True)
    raw = strm_bytes()
    target.write_bytes(raw)
    strm_digest = hashlib.sha256(raw).hexdigest()
    identity_digest = hashlib.sha256(b"drive-a\0private-pickcode").hexdigest()
    report = {
        "schema": 1,
        "root": str(root.absolute()),
        "root_id": "root-1",
        "binding_version": 7,
        "job_id": "original-job",
        "account_context": {"drive-a": ACCOUNT_DIGEST},
        "agent_binding_digest": AGENT_DIGEST,
        "scope": "selected",
        "scope_complete": False,
        "complete": False,
        "entries": [],
        "entry_times": {},
        "issues": [{"ref": ref, "reason": reason}],
    }
    allowlist = {
        "schema": 1,
        "root_id": "root-1",
        "binding_version": 7,
        "account_context": {"drive-a": ACCOUNT_DIGEST},
        "agent_binding_digest": AGENT_DIGEST,
        "entries": [
            {
                "ref": ref,
                "strm_sha256": strm_digest,
                "cloud_identity_digest": identity_digest,
            }
        ],
    }
    allowlist_path = tmp_path / "head-allowlist.json"
    allowlist_path.write_text(json.dumps(allowlist), encoding="utf-8")
    allowlist_path.chmod(0o600)
    return root, ref, target, raw, report, allowlist, allowlist_path


def run_supplement(root, report, allowlist_path, transport, **kwargs):
    return asyncio.run(
        supplement_missing_sizes(
            root,
            KEY,
            {"drive-a"},
            report,
            allowlist_path,
            transport=transport,
            **kwargs,
        )
    )


def test_exact_missing_entry_uses_loopback_and_same_user_agent_without_reading_body(
    tmp_path, monkeypatch
):
    root, ref, target, raw, report, allowlist, path = fixture_context(tmp_path)
    report["selected_refs"] = [ref]
    allowlist["entries"].append({**allowlist["entries"][0], "ref": "Other/Unselected.strm"})
    path.write_text(json.dumps(allowlist))
    original = copy.deepcopy(report)
    requests = []
    bodies = []
    fixed = datetime(2026, 10, 17, 12, 34, 56, tzinfo=timezone.utc)
    monkeypatch.setattr(subject, "_utcnow", lambda: fixed)

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        body = UnreadableBody()
        bodies.append(body)
        if request.url.host == "127.0.0.1":
            assert request.url.port == 11580
            assert request.url.path == "/redirect"
            assert "private-pickcode" in str(request.url)
            return httpx.Response(
                307,
                headers={"Location": "https://cdn.example.test/object?token=private"},
                stream=body,
            )
        assert request.url.host == "cdn.example.test"
        return httpx.Response(
            200,
            headers={
                "Content-Length": "123456789",
                "Content-Encoding": "identity",
                "Content-Type": "application/octet-stream",
            },
            stream=body,
        )

    result = run_supplement(root, report, path, httpx.MockTransport(handler))

    assert report == original
    assert len(requests) == 2
    assert all(request.method == "HEAD" for request in requests)
    assert all(request.headers["user-agent"] == HEAD_USER_AGENT for request in requests)
    assert all(request.headers["accept-encoding"] == "identity" for request in requests)
    assert all(not body.iterated and body.closed for body in bodies)
    assert result["entries"] == [
        {
            "ref": ref,
            "strm_sha256": hashlib.sha256(raw).hexdigest(),
            "cloud_identity_digest": hashlib.sha256(
                b"drive-a\0private-pickcode"
            ).hexdigest(),
            "strm_size_bytes": len(raw),
            "video_size_bytes": 123456789,
            "mtime": target.stat().st_mtime_ns // 1_000_000_000,
        }
    ]
    assert result["entry_times"] == {
        ref: {
            "observed_at": "2026-10-17T12:34:56+00:00",
            "expires_at": "2026-11-16T12:34:56+00:00",
        }
    }
    assert result["audits"] == [
        {
            "ref": ref,
            "result": "supplemented",
            "reason": "head_verified",
            "observed_at": "2026-10-17T12:34:56+00:00",
        }
    ]
    serialized = json.dumps(result, ensure_ascii=False)
    assert "private-pickcode" not in serialized
    assert "token=private" not in serialized
    assert "/Media/" not in serialized
    assert "sig=" not in serialized


def test_missing_allowlist_disables_exception_without_network(tmp_path):
    root, _ref, _target, _raw, report, _allowlist, _path = fixture_context(tmp_path)

    with pytest.raises(VideoSizeHeadExceptionError) as captured:
        run_supplement(
            root,
            report,
            tmp_path / "absent.json",
            httpx.MockTransport(lambda _request: pytest.fail("must not request")),
        )

    assert captured.value.code == "head_exception_disabled"


@pytest.mark.parametrize(
    "reason",
    ["source_file_conflict", "source_path_mismatch", "source_identity_changed", "source_size_invalid"],
)
def test_only_exact_source_file_missing_is_eligible(tmp_path, reason):
    root, _ref, _target, _raw, report, _allowlist, path = fixture_context(
        tmp_path, reason=reason
    )

    with pytest.raises(VideoSizeHeadExceptionError) as captured:
        run_supplement(
            root,
            report,
            path,
            httpx.MockTransport(lambda _request: pytest.fail("must not request")),
        )

    assert captured.value.code == "head_exception_reason_not_allowed"


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("local_status", "head_redirect_status_invalid"),
        ("insecure_location", "head_cdn_location_invalid"),
        ("credential_location", "head_cdn_location_invalid"),
        ("non_default_port", "head_cdn_location_invalid"),
        ("second_redirect", "head_cdn_status_invalid"),
        ("encoded", "head_cdn_encoding_invalid"),
        ("text_error", "head_cdn_content_type_invalid"),
        ("json_error", "head_cdn_content_type_invalid"),
        ("problem_json", "head_cdn_content_type_invalid"),
        ("missing_length", "head_cdn_length_invalid"),
        ("zero_length", "head_cdn_length_invalid"),
        ("too_small", "head_cdn_length_invalid"),
    ],
)
def test_head_protocol_failures_stay_missing_and_are_redacted(tmp_path, case, expected):
    root, ref, _target, _raw, report, _allowlist, path = fixture_context(tmp_path)
    calls = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.url.host == "127.0.0.1":
            if case == "local_status":
                return httpx.Response(502)
            locations = {
                "insecure_location": "http://cdn.example.test/object?token=private",
                "credential_location": "https://user:secret@cdn.example.test/object",
                "non_default_port": "https://cdn.example.test:8443/object",
            }
            location = locations.get(case, "https://cdn.example.test/object?token=private")
            return httpx.Response(307, headers={"Location": location})
        if case == "second_redirect":
            return httpx.Response(307, headers={"Location": "https://elsewhere.test/x"})
        if case == "encoded":
            return httpx.Response(
                200, headers={"Content-Length": "100000", "Content-Encoding": "gzip"}
            )
        if case == "text_error":
            return httpx.Response(
                200,
                headers={
                    "Content-Length": "100000",
                    "Content-Type": "text/html; charset=utf-8",
                },
                stream=UnreadableBody(),
            )
        if case == "problem_json":
            return httpx.Response(
                200,
                headers={
                    "Content-Length": "100000",
                    "Content-Type": "application/problem+json",
                },
                stream=UnreadableBody(),
            )
        if case == "json_error":
            return httpx.Response(
                200,
                headers={
                    "Content-Length": "100000",
                    "Content-Type": "application/json",
                },
                stream=UnreadableBody(),
            )
        if case == "missing_length":
            return httpx.Response(200)
        if case == "zero_length":
            return httpx.Response(200, headers={"Content-Length": "0"})
        if case == "too_small":
            return httpx.Response(
                200,
                headers={
                    "Content-Length": str(subject.MAX_STRM_BYTES),
                    "Content-Type": "application/octet-stream",
                },
                stream=UnreadableBody(),
            )
        raise AssertionError(case)

    result = run_supplement(root, report, path, httpx.MockTransport(handler))

    assert result == {
        "entries": [],
        "entry_times": {},
        "audits": [{"ref": ref, "result": "missing", "reason": expected}],
    }
    serialized = json.dumps(result)
    assert "token=private" not in serialized
    assert "user:secret" not in serialized
    assert len(calls) in {1, 2}


def test_recovery_rejects_too_small_supplement_entry(tmp_path):
    root, ref, target, raw, report, allowlist, _path = fixture_context(tmp_path)
    report["selected_refs"] = [ref]
    observed = datetime(2026, 10, 17, 12, 34, 56, tzinfo=timezone.utc)
    supplement = {
        "entries": [
            {
                "ref": ref,
                "strm_sha256": allowlist["entries"][0]["strm_sha256"],
                "cloud_identity_digest": allowlist["entries"][0][
                    "cloud_identity_digest"
                ],
                "strm_size_bytes": len(raw),
                "video_size_bytes": subject.MAX_STRM_BYTES,
                "mtime": target.stat().st_mtime_ns // 1_000_000_000,
            }
        ],
        "entry_times": {
            ref: {
                "observed_at": observed.isoformat(),
                "expires_at": (observed + timedelta(days=30)).isoformat(),
            }
        },
        "audits": [
            {
                "ref": ref,
                "result": "supplemented",
                "reason": "head_verified",
                "observed_at": observed.isoformat(),
            }
        ],
    }

    with pytest.raises(VideoSizeHeadExceptionError) as captured:
        subject.merge_head_supplement(report, supplement, now=observed)

    assert captured.value.code == "head_supplement_invalid"


def test_network_exception_is_stable_missing_audit(tmp_path):
    root, ref, _target, _raw, report, _allowlist, path = fixture_context(tmp_path)

    async def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("secret URL failed", request=request)

    result = run_supplement(root, report, path, httpx.MockTransport(handler))
    assert result["entries"] == []
    assert result["audits"] == [
        {"ref": ref, "result": "missing", "reason": "head_request_failed"}
    ]
    assert "secret" not in json.dumps(result)


def test_file_change_during_head_discards_evidence(tmp_path):
    root, _ref, target, raw, report, _allowlist, path = fixture_context(tmp_path)

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "127.0.0.1":
            return httpx.Response(
                307, headers={"Location": "https://cdn.example.test/object"}
            )
        target.write_bytes(raw + b"\nchanged")
        return httpx.Response(200, headers={"Content-Length": "123456"})

    with pytest.raises(VideoSizeHeadExceptionError) as captured:
        run_supplement(root, report, path, httpx.MockTransport(handler))

    assert captured.value.code == "head_strm_changed"


def test_report_and_allowlist_context_must_match(tmp_path):
    root, _ref, _target, _raw, report, allowlist, path = fixture_context(tmp_path)
    allowlist["binding_version"] = 8
    path.write_text(json.dumps(allowlist), encoding="utf-8")
    path.chmod(0o600)

    with pytest.raises(VideoSizeHeadExceptionError) as captured:
        run_supplement(
            root,
            report,
            path,
            httpx.MockTransport(lambda _request: pytest.fail("must not request")),
        )

    assert captured.value.code == "head_report_context_mismatch"


def test_signature_hash_and_cloud_identity_are_all_required(tmp_path):
    root, ref, target, _raw, report, allowlist, path = fixture_context(tmp_path)
    raw = strm_bytes(pickcode="different-pickcode")
    target.write_bytes(raw)
    allowlist["entries"][0]["strm_sha256"] = hashlib.sha256(raw).hexdigest()
    # Keep the old cloud identity digest: a matching file hash alone is insufficient.
    path.write_text(json.dumps(allowlist), encoding="utf-8")
    path.chmod(0o600)

    with pytest.raises(VideoSizeHeadExceptionError) as captured:
        run_supplement(
            root,
            report,
            path,
            httpx.MockTransport(lambda _request: pytest.fail("must not request")),
        )

    assert captured.value.code == "head_cloud_identity_mismatch"
    assert report["issues"] == [{"ref": ref, "reason": "source_file_missing"}]


def test_allowlist_is_bounded_and_cannot_be_a_symlink(tmp_path):
    root, ref, _target, _raw, report, allowlist, path = fixture_context(tmp_path)
    base = allowlist["entries"][0]
    allowlist["entries"] = [
        {**base, "ref": f"Show/{index}.strm"} for index in range(subject.MAX_EXCEPTIONS + 1)
    ]
    path.write_text(json.dumps(allowlist), encoding="utf-8")
    path.chmod(0o600)

    with pytest.raises(VideoSizeHeadExceptionError) as captured:
        run_supplement(root, report, path, httpx.MockTransport(lambda _request: None))
    assert captured.value.code == "head_allowlist_invalid"

    path.unlink()
    real = tmp_path / "real.json"
    allowlist["entries"] = [base]
    real.write_text(json.dumps(allowlist), encoding="utf-8")
    real.chmod(0o600)
    os.symlink(real.name, path)
    with pytest.raises(VideoSizeHeadExceptionError) as captured:
        run_supplement(root, report, path, httpx.MockTransport(lambda _request: None))
    assert captured.value.code == "head_allowlist_not_private"


def test_redirect_origin_is_fixed_to_loopback_port(tmp_path):
    root, _ref, _target, _raw, report, _allowlist, path = fixture_context(tmp_path)

    with pytest.raises(VideoSizeHeadExceptionError) as captured:
        run_supplement(
            root,
            report,
            path,
            httpx.MockTransport(lambda _request: pytest.fail("must not request")),
            redirect_base="http://localhost:11580",
        )

    assert captured.value.code == "head_redirect_base_invalid"


def test_private_or_loopback_cdn_literal_is_rejected(tmp_path):
    root, ref, _target, _raw, report, _allowlist, path = fixture_context(tmp_path)

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(307, headers={"Location": "https://127.0.0.1/object"})

    result = run_supplement(root, report, path, httpx.MockTransport(handler))
    assert result["audits"] == [
        {"ref": ref, "result": "missing", "reason": "head_cdn_location_invalid"}
    ]
