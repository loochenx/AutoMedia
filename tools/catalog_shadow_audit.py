#!/usr/bin/env python3
"""Read-only counts from already-published catalog history. Never scan media or connect to a provider."""

import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.filesystem_catalog.shadow_history import audit_published_history  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--root-id")
    args = parser.parse_args()
    with closing(sqlite3.connect(args.database.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        if args.root_id:
            root_id = args.root_id
        else:
            roots = conn.execute(
                "SELECT id FROM asset_root WHERE health='healthy' AND published_scan_id IS NOT NULL LIMIT 2"
            ).fetchall()
            if len(roots) != 1:
                print(json.dumps({"status": "fallback", "reason": "select_one_published_root"}))
                return
            root_id = roots[0][0]
        print(json.dumps(audit_published_history(conn, root_id), sort_keys=True))


if __name__ == "__main__":
    main()
