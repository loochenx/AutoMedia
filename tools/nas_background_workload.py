"""Fixed synthetic workload inside a disposable, network-disabled container.

This entry point never attaches production data or provider credentials. Keep
the normal Runtime workers running; only the Telegram transport is synthetic.
The caller samples the four unchanged companion containers separately.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from contextlib import suppress
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import sqlite3
import statistics
import sys
import threading
import time
from types import SimpleNamespace

PATHS = (
    "/api/v1/dashboard",
    "/api/v1/library?limit=20",
    "/api/v1/jobs/summary",
    "/api/v1/subscriptions",
    "/api/v1/assets/overview",
    "/api/v1/resources/stats",
)
RESOURCE_COUNT = 13000
FILE_COUNT = 800
MESSAGE_COUNT = 96
REQUESTS_PER_PATH = 12
FIXTURE_TIME = datetime(2026, 10, 29, tzinfo=timezone.utc)
SQL_COUNTS: Counter[str] = Counter()
SQL_LOCK = threading.Lock()


def guard() -> None:
    if (
        os.environ.get("MEDIAAUTO_SYNTHETIC_PERFORMANCE") != "network-none-private-data"
        or os.environ.get("MEDIAAUTO_DATA_DIR") != "/data"
        or not Path("/data/.performance-fixture").is_file()
        or Path("/data/mediaauto.sqlite").exists()
        or Path("/data/secrets.json").exists()
    ):
        raise RuntimeError("empty_marked_private_data_required")
    # Docker's network=none still supplies loopback. Refuse an external route.
    routes = Path("/proc/net/route").read_text().splitlines()[1:]
    if any(line.split()[0] != "lo" for line in routes):
        raise RuntimeError("network_none_required")


def instrument_connections() -> None:
    original = sqlite3.connect

    def trace(sql: str) -> None:
        kind = sql.lstrip().split(None, 1)[0].upper() if sql.strip() else "EMPTY"
        with SQL_LOCK:
            SQL_COUNTS[kind] += 1

    def connect(*args, **kwargs):
        value = original(*args, **kwargs)
        value.set_trace_callback(trace)
        return value

    sqlite3.connect = connect


def seed() -> str:
    from app.application.asset_inventory import register_root, scan_root
    from app.config import AppConfig, AppPaths
    from app.db import Database
    from app.services.strm import build_strm_url, initialize_signing_key

    initialize_signing_key()
    AppPaths.STRM_KEY.write_bytes(b"synthetic-performance-signing-key-32")
    Database.initialize()
    media = Path("/media")
    config = AppConfig(localMediaRoot=str(media))
    config.save()
    key = AppPaths.STRM_KEY.read_bytes()
    for index in range(FILE_COUNT):
        folder = media / f"电影/合成电影{index:04d} {{tmdb-{900000 + index}}}"
        folder.mkdir(parents=True)
        (folder / "movie.nfo").write_text(f"<movie><tmdbid>{900000 + index}</tmdbid></movie>")
        (folder / "电影.strm").write_text(
            build_strm_url(
                "http://192.0.2.2:8097",
                f"/Media/合成电影{index:04d}.mkv",
                f"synthetic{index}",
                "synthetic-drive",
                key=key,
            )
        )
    conn = Database.connect()
    try:
        stamp = FIXTURE_TIME.isoformat()
        with conn:
            conn.executemany(
                """INSERT INTO resource_item
                (id,share_hash,share_url,title,normalized_title,first_seen_at,last_seen_at,updated_at)
                VALUES (?,?,?,?,?,?,?,?)""",
                (
                    (
                        f"item-{i}",
                        f"hash-{i}",
                        f"https://115.com/s/synthetic{i}",
                        f"合成电影{i}",
                        f"合成电影{i}",
                        stamp,
                        stamp,
                        stamp,
                    )
                    for i in range(RESOURCE_COUNT)
                ),
            )
            conn.executemany(
                """INSERT INTO resource_origin
                (id,resource_id,provider,source_key,title,published_at,first_seen_at,last_seen_at)
                VALUES (?,?,?,?,?,?,?,?)""",
                (
                    (
                        f"origin-{i}",
                        f"item-{i % RESOURCE_COUNT}",
                        "pansou",
                        f"source-{i}",
                        f"合成电影{i % RESOURCE_COUNT}",
                        stamp,
                        stamp,
                        stamp,
                    )
                    for i in range(16500)
                ),
            )
            conn.execute(
                """INSERT INTO telegram_channel
                (id,channel_id,title,username,kind,trust_score,enabled,access_state,created_at,updated_at)
                VALUES ('fixture-channel','123456','合成频道','synthetic_channel','public',80,0,'available',?,?)""",
                (stamp, stamp),
            )
            # Timed jobs below still use the real worker lanes. Disable unrelated
            # due schedules rather than disabling any execution owner.
            conn.execute("UPDATE automation_schedule SET enabled=0")
        root = register_root(conn, media, initialize_marker=True, mount_confirmed=True)
        config.inventory = {
            "source": "filesystem",
            "rootId": root["id"],
            "bindingVersion": root["binding_version"],
        }
        config.save()
        assert scan_root(conn, root["id"], signing_key=key)["status"] == "published"
        with conn:
            conn.execute("UPDATE asset_scan_schedule SET enabled=0")
        return root["id"]
    finally:
        conn.close()


def io_counters() -> dict[str, int]:
    return {
        line.split(":")[0]: int(line.split(":")[1])
        for line in Path("/proc/self/io").read_text().splitlines()
    }


def rss_bytes() -> int:
    return int(Path("/proc/self/statm").read_text().split()[1]) * os.sysconf("SC_PAGE_SIZE")


def distribution(values: list[float]) -> dict:
    ordered = sorted(values)
    return {
        "count": len(values),
        "p50": statistics.median(values),
        "p95": ordered[__import__("math").ceil(len(values) * 0.95) - 1],
        "max": ordered[-1],
    }


class SyntheticTelegram:
    async def iter_messages(self, _entity, **options):
        first = int(options.get("min_id", 0)) + 1
        for number in range(first, first + MESSAGE_COUNT):
            await asyncio.sleep(0.025)  # Fixed transport delay, identical inputs.
            yield SimpleNamespace(
                id=number,
                date=FIXTURE_TIME,
                edit_date=None,
                entities=[],
                buttons=[],
                message=f"合成资源{number} https://115.com/s/workload{number}?password=1234",
            )


# A separate process keeps request scheduling independent of the server loop.
# A scan-ready barrier preserves the library's deliberate unavailable semantics
# without adding variable polling work to the timed request stream.
CLIENT = r"""
import asyncio, httpx, json, os, sys, time
async def main():
 settings=json.loads(sys.stdin.readline())
 ready=asyncio.Event()
 async def barrier():
  assert (await asyncio.to_thread(sys.stdin.readline)).strip()=='scan-ready'
  ready.set()
 signal=asyncio.create_task(barrier())
 rows=[]
 async with httpx.AsyncClient(base_url='http://127.0.0.1:1158',trust_env=False,timeout=90) as client:
  response=await client.post('/api/v1/auth/login',json={'password':os.environ['MEDIAAUTO_ADMIN_PASSWORD']})
  response.raise_for_status()
  async def requests(worker):
   paths=settings['paths']
   for _ in range(settings['requests']//2):
    for path in paths[worker:]+paths[:worker]:
     if path.startswith('/api/v1/library'):await ready.wait()
     mark=time.perf_counter()
     response=await client.get(path)
     response.raise_for_status()
     assert isinstance(response.json(),(dict,list))
     ended=time.perf_counter()
     rows.append({'path':path,'start':mark,'end':ended,'latencyMs':(ended-mark)*1000})
     await asyncio.sleep(.02)
  await asyncio.gather(requests(0),requests(1))
 await signal
 print(json.dumps({'requests':rows}),flush=True)
asyncio.run(main())
"""


async def measure(services, root_id: str, round_number: int) -> dict:
    assert services.pipeline.worker_task and not services.pipeline.worker_task.done()
    assert all(not task.done() for group in services.jobs.worker_tasks.values() for task in group)
    assert services.scheduler.task and not services.scheduler.task.done()
    previous_io, previous_cpu = io_counters(), time.process_time()
    previous_sql = SQL_COUNTS.copy()
    before_rss = rss_bytes()
    start = time.perf_counter()
    jobs = [services.api_jobs.enqueue_telegram_sync('fixture-channel', 'incremental')['jobId'],
            services.api_jobs.asset_catalog.enqueue_scan(root_id)['jobId']]
    lags: list[float] = []
    rss = [before_rss]
    finished: list[float | None] = [None, None]
    running = True
    client = await asyncio.create_subprocess_exec(sys.executable, '-c', CLIENT,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    assert client.stdin and client.stdout
    client.stdin.write((json.dumps({'paths':PATHS,'requests':REQUESTS_PER_PATH})+'\n').encode())
    await client.stdin.drain()

    def states():
        return [services.jobs.store.get(job_id)['state'] for job_id in jobs]

    async def monitor():
        while running:
            mark = time.perf_counter()
            await asyncio.sleep(.02)
            now = time.perf_counter()
            lags.append(max(0, now-mark-.02)*1000)
            rss.append(rss_bytes())
            for index, state in enumerate(states()):
                if state == 'succeeded' and finished[index] is None:
                    finished[index] = now
                    if index == 1:
                        client.stdin.write(b'scan-ready\n')
                        await client.stdin.drain()

    monitoring = asyncio.create_task(monitor())
    try:
        output = await asyncio.wait_for(client.stdout.readline(), 180)
        if not output or await client.wait() != 0:
            raise RuntimeError('workload_client_failed')
        rows = json.loads(output)['requests']
        while states() != ['succeeded', 'succeeded']:
            if any(value in {'failed','cancelled','waiting_user','waiting_retry'} for value in states()):
                raise RuntimeError('background_workload_failed')
            if time.perf_counter()-start > 180:
                raise RuntimeError('background_workload_timed_out')
            await asyncio.sleep(.05)
    finally:
        running = False
        await monitoring
        if client.returncode is None:
            client.kill()
            await client.wait()
        client.stdin.close()
    final_io = io_counters()
    latencies = {path:[row['latencyMs'] for row in rows if row['path']==path] for path in PATHS}
    assert all(len(values)==REQUESTS_PER_PATH for values in latencies.values())
    overlap = {name:sum(row['start'] <= finished[index] and row['end'] >= start for row in rows)
               for index,name in enumerate(('telegram','scan'))}
    facts = {table:services.job_conn.execute('SELECT COUNT(*) FROM '+table).fetchone()[0]
             for table in ('resource_item','media_asset','telegram_message','asset_delivery_receipt')}
    assert facts == {'resource_item':RESOURCE_COUNT+round_number*MESSAGE_COUNT,
                     'media_asset':FILE_COUNT,'telegram_message':round_number*MESSAGE_COUNT,'asset_delivery_receipt':0}
    assert all(overlap.values())
    return {'event':'round','round':round_number,
            'cacheState':'cold_application_then_warming' if round_number==1 else 'warm',
            'paths':{path:distribution(values) for path,values in latencies.items()},'rawLatencyMs':latencies,
            'loopLagMs':distribution(lags),'rawLoopLagMs':lags,'cpuSeconds':time.process_time()-previous_cpu,
            'wallSeconds':time.perf_counter()-start,'rssBeforeBytes':before_rss,'rssAfterBytes':rss_bytes(),
            'peakSampledRssBytes':max(rss),'sqlStatements':dict(SQL_COUNTS-previous_sql),
            'fileIO':{key:final_io[key]-previous_io[key] for key in final_io},'backgroundStates':states(),
            'requestsOverlappingBackground':overlap,'counts':facts,'protocolErrors':0,'clientProcessExcluded':True,
            'workerConfiguration':'pipeline=1;system=1;resources=1;sync=2;scheduler=enabled'}


async def run(root_id: str) -> None:
    import uvicorn
    from app.main import app, services

    instance = services.initialize()
    instance.telegram_source._authorized_client = lambda: asyncio.sleep(
        0, result=SyntheticTelegram()
    )
    instance.telegram_source._channel_entity = lambda *_: asyncio.sleep(
        0, result=SimpleNamespace(id=123456, title="合成频道", username="synthetic_channel")
    )
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=1158, log_level="error", access_log=False)
    )
    task = asyncio.create_task(server.serve())
    try:
        while not server.started:
            if task.done():
                await task
                raise RuntimeError("server_not_started")
            await asyncio.sleep(0.02)
        print(
            json.dumps({"event": "ready", "resources": RESOURCE_COUNT, "files": FILE_COUNT}),
            flush=True,
        )
        for number in (1, 2):
            if (await asyncio.to_thread(input)).strip() != "run":
                raise RuntimeError("workload_protocol_error")
            print(json.dumps(await measure(instance, root_id, number)), flush=True)
    finally:
        server.should_exit = True
        await task


def main() -> None:
    guard()
    logging.disable(logging.CRITICAL)
    instrument_connections()
    asyncio.run(run(seed()))


if __name__ == "__main__":
    with suppress(BrokenPipeError):
        main()
