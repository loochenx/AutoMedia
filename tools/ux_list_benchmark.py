"""Compare fixed-size synthetic read journeys on this machine (no NAS/provider).

Run from the candidate: python tools/ux_list_benchmark.py. No data-directory or
network option. Imports the pinned old routers from a local git archive and
uses temporary fixtures only. Output: JSON; perf thresholds are machine-specific.
"""
from __future__ import annotations

import asyncio
from contextlib import closing
import io
import json
import logging
import math
import os
from pathlib import Path
import socket
import statistics
import subprocess
import sys
import tarfile
import tempfile
import time
from types import SimpleNamespace

BASELINE = "edc0cea39fb46b435b7f1388ba6669ec89c7d233"
ROOT = Path(__file__).resolve().parents[1]
REPEATS = 30
STAMP = "2026-01-01T00:00:00+00:00"


def offline(event, args):
    if event == "socket.getaddrinfo" or (
        event == "socket.connect" and args[0].family in (socket.AF_INET, socket.AF_INET6)
    ):
        raise AssertionError("benchmark attempted outbound network access")


def seed(conn, engine, n):
    from current_pipeline import movie_subscription

    sub = dict(movie_subscription("bench"), kind="tv", season=1)
    engine.subscription_repo.add(sub)
    with conn:
        conn.executemany(
            """INSERT INTO pipeline_task(id,subscription_id,tmdb_id,media_kind,title,season,episode,state,
                   retryable,created_at,updated_at) VALUES(?,'bench',901,'tv','Fixture',1,?,?,?,?,?)""",
            [(f"episode-{i}", i+1, "failed" if i % 11 == 0 else "completed", int(i % 11 == 0), STAMP, STAMP)
             for i in range(n)],
        )
        conn.executemany(
            """INSERT INTO job_run(id,module,kind,title,source,dedupe_key,state,created_at,updated_at)
                VALUES(?,'system','strm_rebuild',?,'manual',?,?,?,?)""",
            [(f"job-{i}", f"Fixture {i}", f"job-{i}", "failed" if i % 7 == 0 else "succeeded", STAMP, STAMP)
             for i in range(n)],
        )
        conn.executemany(
            """INSERT INTO cloud_file(id,drive_id,fid,original_path,path,size,pickcode,ownership,state,observed_at)
               VALUES(?,'drive',?,?,?,20,?,'system','available',?)""",
            [(f"file-{i}", str(i), f"/fixture/{i}", f"/fixture/{i}", f"pick-{i}", STAMP) for i in range(n)],
        )


async def measure(source, candidate, directory, n):
    os.environ["AUTOMEDIA_DATA_DIR"] = str(directory)
    sys.path[:0] = [str(source), str(source / "tests")]
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from current_pipeline import engine_for
    from app.db import Database
    from app.job_center.read_model import JobReadModel
    from app.job_center.store import JobStore
    from app.routes import jobs, management, resource_management

    logging.getLogger("httpx").setLevel(logging.WARNING)

    directory.mkdir()
    conn, engine = engine_for(directory)
    with closing(conn):
        seed(conn, engine, n)

    services = SimpleNamespace(api_pipeline=engine)
    app = FastAPI()
    app.include_router(management.create_router(None, lambda: {}))
    app.include_router(jobs.create_router(services))
    app.include_router(resource_management.create_router(services), prefix="/api/v1")

    todo = ("/api/v1/reviews/inbox?limit=40" if candidate else
            "/api/v1/jobs?states=waiting_user,failed&limit=100&disposition=human")
    storage = ("/api/v1/storage/resources?view=files&limit=50" if candidate else "/api/v1/cloud-files")
    cases = {
        "concurrentSummaryVersion": ["/api/v1/jobs/summary", "/api/v1/system/version"],
        "attentionFirstPage": [todo], "storageFirstPage": [storage],
        "sameHistoryFirstPage": ["/api/v1/jobs?states=succeeded&limit=40&disposition=history"],
    }
    results = {}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://fixture.invalid") as client:
        def bind(conn):
            engine.conn = conn
            services.db_conn = SimpleNamespace(connection=lambda: conn)
            services.job_read_model = JobReadModel(conn, JobStore(conn))
            conn.execute("PRAGMA query_only=ON")

        async def sample(name, urls):
            start = time.perf_counter_ns()
            responses = await asyncio.gather(*(client.get(url) for url in urls))
            elapsed = (time.perf_counter_ns() - start) / 1e6
            for response in responses:
                response.raise_for_status()
            if name != "concurrentSummaryVersion":
                obj = responses[0].json()
                items = obj["items"] if isinstance(obj, dict) else obj
                expected = min(n if name == "storageFirstPage" else 10, 50 if candidate else 100)
                assert len(items) >= expected, (name, len(items))
            return elapsed

        for name, urls in cases.items():
            for mode in ("freshConnection", "warmConnection"):
                measurements = []
                with closing(Database.connect()) as warm:
                    if mode == "warmConnection":
                        bind(warm)
                        await sample(name, urls)
                    for _ in range(REPEATS):
                        if mode == "freshConnection":
                            with closing(Database.connect()) as fresh:
                                bind(fresh)
                                measurements.append(await sample(name, urls))
                        else:
                            measurements.append(await sample(name, urls))
                results[name + "/" + mode] = {
                    "medianMs": round(statistics.median(measurements), 2),
                    "p95Ms": round(sorted(measurements)[math.ceil(.95 * REPEATS)-1], 2),
                    "requests": len(urls), "samples": REPEATS,
                }
    return results


def main():
    sys.addaudithook(offline)
    if (len(sys.argv) == 5 and sys.argv[1] == "--worker" and
            sys.argv[3] in {"candidate", "v6.0.1"} and sys.argv[4] in {"200", "2000"}):
        # Never point this script at existing application data: dir is newly
        # allocated even when the private worker is invoked directly.
        with tempfile.TemporaryDirectory(prefix="automedia-ux-read-") as tmp:
            print(json.dumps(asyncio.run(measure(Path(sys.argv[2]), sys.argv[3] == "candidate",
                                                Path(tmp).resolve() / "new-fixture", int(sys.argv[4])))))
        return
    if len(sys.argv) != 1:
        raise SystemExit("usage: python tools/ux_list_benchmark.py")
    with tempfile.TemporaryDirectory(prefix="automedia-ux-sources-") as tmp:
        old = Path(tmp) / "old"
        old.mkdir()
        buf = subprocess.check_output(["git", "archive", BASELINE, "app", "tests/current_pipeline.py"], cwd=ROOT)
        with tarfile.open(fileobj=io.BytesIO(buf)) as archive:
            archive.extractall(old, filter="data")
        result = {}
        for n in (200, 2000):
            for label, source in [("v6.0.1", old), ("candidate", ROOT)]:
                out = subprocess.check_output([sys.executable, __file__, "--worker", str(source), label, str(n)])
                result[f"{label}/{n}"] = json.loads(out)
        print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
