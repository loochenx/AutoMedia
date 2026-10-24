#!/usr/bin/env python3
"""Preview historical video sizes for signed STRM files; never contact a provider."""

import argparse
from collections import Counter, defaultdict
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import sqlite3
import sys
from typing import Any
from urllib.parse import parse_qs, urlsplit

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.contracts.strm import verify_redirect_signature
from app.services.filesystem_catalog.reader import CatalogReadError, RootReader, load_signing_key


def positive_size(value: Any) -> int | None:
    if type(value) is int:
        return value if 0 < value <= (1 << 63) - 1 else None
    if isinstance(value, str) and value.isascii() and value.isdigit():
        size = int(value)
        return size if 0 < size <= (1 << 63) - 1 else None
    return None


def pointer(raw: bytes, key: bytes) -> tuple[str, str, str]:
    text = raw.decode("utf-8-sig").strip()
    parts = urlsplit(text)
    if (len(text.splitlines()) != 1 or parts.scheme not in {"http", "https"}
        or not parts.hostname or parts.username or parts.password or parts.fragment
        or parts.path != "/redirect"):
        raise ValueError("invalid_pointer")
    query = parse_qs(parts.query)
    keys = ("path", "pickcode", "driveId", "sig")
    if any(len(query.get(name, [])) != 1 for name in keys):
        raise ValueError("ambiguous_pointer")
    path, pickcode, drive, signature = (query[name][0] for name in keys)
    if (not path.startswith("/") or ".." in PurePosixPath(path).parts or not drive
        or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", pickcode)
        or not verify_redirect_signature(path, pickcode, drive, signature, key)):
        raise ValueError("unverified_pointer")
    return drive, pickcode, path


def load_facts(conn: sqlite3.Connection) -> tuple[dict, dict, dict]:
    """Keep account-bound transfers separate from imports with no frozen account."""
    bound: dict[tuple[str, str], list[dict]] = defaultdict(list)
    hints: dict[tuple[str, str], list[dict]] = defaultdict(list)
    counts: Counter = Counter()
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}

    def decode(raw: str, expected: type) -> Any:
        if len(raw) > 2 * 1024 * 1024:
            counts["oversized_records"] += 1
            return expected()
        try:
            result = json.loads(raw)
        except (ValueError, TypeError):
            counts["invalid_records"] += 1
            return expected()
        if not isinstance(result, expected):
            counts["invalid_records"] += 1
            return expected()
        return result

    if "transfer_job" in tables:
        rows = conn.execute(
            "SELECT id,drive_id,discovered_files_json,provider_file_refs_json,last_checked_at "
            "FROM transfer_job ORDER BY id LIMIT 100001"
        ).fetchall()
        if len(rows) > 100000:
            raise ValueError("history_limit_exceeded")
        for row in rows:
            counts["transfer_jobs"] += 1
            for field in ("discovered_files_json", "provider_file_refs_json"):
                for item in decode(row[field] or "[]", list):
                    if not isinstance(item, dict):
                        counts["invalid_records"] += 1
                        continue
                    size = positive_size(item.get("size"))
                    drive, pc, fid = row["drive_id"], item.get("pickcode"), item.get("id")
                    if not size or not drive or not isinstance(pc, str) or not pc or not fid:
                        continue
                    if item.get("isDirectory") or item.get("is_directory"):
                        continue
                    bound[(str(drive), pc)].append({
                        "size": size, "file_id": str(fid), "table": "transfer_job",
                        "record_id": row["id"], "field": field,
                        "record_checked_at": row["last_checked_at"],
                    })
                    counts["bound_fact_rows"] += 1
    if "temp_import_file" in tables:
        rows = conn.execute(
            "SELECT run_id,file_id,source_json,result_json FROM temp_import_file "
            "WHERE status='moved' ORDER BY run_id,file_id LIMIT 100001"
        ).fetchall()
        if len(rows) > 100000:
            raise ValueError("history_limit_exceeded")
        for row in rows:
            counts["unbound_import_rows"] += 1
            source, result = decode(row["source_json"], dict), decode(row["result_json"], dict)
            size = positive_size(source.get("size"))
            pc, path = result.get("actualPickcode"), result.get("actualPath")
            # A copy or new object must not inherit an old object's size by filename.
            if not size or not pc or pc != source.get("pickcode") or not isinstance(path, str):
                continue
            hints[(pc, path)].append({"size": size, "file_id": row["file_id"],
                                      "table": "temp_import_file", "record_id": row["run_id"],
                                      "account_binding": "missing"})
    return dict(bound), dict(hints), dict(counts)


def preview(root: Path, database: Path, key: bytes) -> dict:
    with sqlite3.connect(database.resolve(strict=True).as_uri() + "?mode=ro", uri=True) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only = ON")
        conn.execute("BEGIN")
        bound, hints, history = load_facts(conn)
    counts: Counter = Counter()
    assets, issues, objects = [], [], set()
    with RootReader(root) as reader:
        for ref in reader.files(issues):
            if not ref.lower().endswith(".strm"):
                continue
            record: dict[str, Any] = {"path": ref, "live_verification_required": True}
            try:
                data = reader.read(ref, 65536)
                record.update(strm_size_bytes=data.size, strm_sha256=hashlib.sha256(data.data).hexdigest())
                drive, pc, cloud_path = pointer(data.data, key)
                identity = hashlib.sha256((drive + "\x00" + pc).encode()).hexdigest()
                objects.add(identity)
                record["cloud_identity_digest"] = identity
                facts = bound.get((drive, pc), [])
                status = "bound_cached"
                if not facts:
                    facts = hints.get((pc, cloud_path), [])
                    status = "unbound_hint" if facts else "no_record"
                sizes = sorted({item["size"] for item in facts})
                ids = {item["file_id"] for item in facts}
                if len(sizes) > 1 or len(ids) > 1:
                    status = "cached_conflict"
                record.update(status=status, cached_size_bytes=sizes[0] if len(sizes) == 1 else None,
                              size_candidates=sizes, provenance=facts)
                counts["signature_verified"] += 1
            except (ValueError, UnicodeError, OSError) as exc:
                record.update(status="invalid", reason=exc.reason if isinstance(exc, CatalogReadError)
                              else "invalid_or_unreadable_pointer")
            counts[record["status"]] += 1
            assets.append(record)
        complete = reader.unchanged() and reader.directories_unchanged() and not issues
    summary = {
        "mode": "size_preview", "read_only": True, "can_apply": False,
        "cloud_reads": 0, "cloud_writes": 0, "complete": complete,
        "strm_count": len(assets), "unique_cloud_objects": len(objects),
        "counts": dict(counts), "history": history, "issue_count": len(issues),
    }
    return {"summary": summary, "assets": assets, "issues": issues}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--database", required=True, type=Path)
    parser.add_argument("--signing-key-file", required=True, type=Path)
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--output", type=Path, help="Create a private report outside media; never overwrite")
    output.add_argument("--stdout-details", action="store_true", help="Full private JSON; redirect securely")
    args = parser.parse_args()
    os.umask(0o077)
    if args.output:
        target = args.output.resolve()
        if (target.is_relative_to(args.root.resolve())
            or target in {args.database.resolve(), args.signing_key_file.resolve()}
            or args.output.is_symlink() or target.exists()):
            parser.error("report_requires_new_path_outside_media_and_inputs")
    try:
        report = preview(args.root, args.database, load_signing_key(args.signing_key_file))
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "w") as stream:
                json.dump(report, stream, ensure_ascii=False, indent=2)
                stream.write("\n")
        print(json.dumps(report if args.stdout_details else report["summary"], ensure_ascii=False))
        return 0 if report["summary"]["complete"] else 2
    except (ValueError, OSError, sqlite3.Error) as exc:
        print(json.dumps({"mode": "size_preview", "can_apply": False,
                          "error": exc.reason if isinstance(exc, CatalogReadError) else type(exc).__name__}))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
