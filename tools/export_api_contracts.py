#!/usr/bin/env python3
"""Export real route contracts without importing main or creating AppServices."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def contract_schema() -> dict:
    from fastapi import FastAPI
    from app.routes import (
        assets,
        dashboard,
        discovery,
        integrations,
        jobs,
        library,
        message,
        moviepilot,
        notifications,
        operations,
        resources,
        settings,
        subscriptions,
        system,
        system_updates,
        tasks,
        telegram,
        temp_import,
    )
    from app.version import VERSION

    class OfflineServices:
        def __getattr__(self, name: str):
            raise RuntimeError(f"Contract export attempted runtime access: {name}")

    application = FastAPI(title="AutoMedia API contracts", version=VERSION)
    services = OfflineServices()
    for module, prefix in (
        (jobs, ""),
        (assets, ""),
        (resources, ""),
        (notifications, ""),
        (integrations, ""),
        (settings, ""),
        (telegram, ""),
        (dashboard, "/api/v1"),
        (discovery, "/api/v1"),
        (library, "/api/v1"),
        (subscriptions, "/api/v1"),
        (message, "/api/v1"),
        (tasks, "/api/v1"),
        (system, "/api/v1"),
        (operations, "/api/v1"),
        (temp_import, "/api/v1"),
        (system_updates, "/api/v1"),
    ):
        application.include_router(module.create_router(services), prefix=prefix)
    application.include_router(moviepilot.create_router(services, services), prefix="")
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
