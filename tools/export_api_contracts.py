#!/usr/bin/env python3
"""Export real route contracts without importing main or creating AppServices."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def contract_schema() -> dict:
    from fastapi import FastAPI
    from app.routes.management_api import include_management_routes
    from app.version import VERSION

    class OfflineServices:
        def __getattr__(self, name: str):
            raise RuntimeError(f"Contract export attempted runtime access: {name}")

    application = FastAPI(title="AutoMedia API contracts", version=VERSION)
    services: Any = OfflineServices()

    def offline_status() -> dict:
        raise RuntimeError("Contract export attempted to read process status")

    include_management_routes(application, services, services, offline_status)
    return application.openapi()


def rendered_schema() -> str:
    return json.dumps(contract_schema(), ensure_ascii=False, sort_keys=True, indent=2) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--output", type=Path, default=ROOT / "contracts/api.openapi.json")
    args = parser.parse_args()
    rendered = rendered_schema()
    if args.check:
        if not args.output.is_file() or args.output.read_text() != rendered:
            print("API contract schema is stale; run tools/export_api_contracts.py", file=sys.stderr)
            return 1
        return 0
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
