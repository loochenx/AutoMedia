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
import random
import uuid
import hashlib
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
    "/api/v1/jobs?limit=200",
)
RESOURCE_COUNT = 13000
FILE_COUNT = 800
SQL_DIAGNOSTICS = os.environ.get("MEDIAAUTO_PERFORMANCE_SQL_TRACE") == "1"
PROFILE = os.environ.get("MEDIAAUTO_PERFORMANCE_PROFILE", "steady")
MESSAGE_COUNT = 400
REQUESTS_PER_PATH = 400 if PROFILE == "isolated" else 200
FIXTURE_TIME = datetime(2026, 10, 29, tzinfo=timezone.utc)
ROOT_WALL = []
ROOT_CPU = []
SUMMARY_WALL = []
SUMMARY_CPU = []
SQL_COUNTS: Counter[str] = Counter()
SQL_LOCK = threading.Lock()
SCAN_STARTED = threading.Event()
SCAN_GATE = threading.Event()


def guard() -> None:
    if PROFILE not in {"steady", "closed", "isolated"}:
        raise RuntimeError("unknown_performance_profile")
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


def deterministic_fixture_ids() -> None:
    # Only after guard(): deterministic random UUIDs keep real B-tree insertion
    # layouts equivalent across the two disposable databases.
    generator = random.Random(229192115)
    identifier_lock = threading.Lock()
    def identifier():
        with identifier_lock:
            return uuid.UUID(int=generator.getrandbits(128), version=4)
    uuid.uuid4 = identifier


def fixture_identity_digest() -> str:
    from app.db import Database
    conn = Database.connect()
    try:
        fields = {
            'media_asset':'id,root_id,path,current_version_id,last_seen_scan_id',
            'asset_version':'id,asset_id',
            'resource_item':'id,share_hash,share_url',
            'resource_origin':'id,resource_id,source_key',
            'pipeline_task':'id,subscription_id,season,episode',
        }
        facts = {table:[tuple(row) for row in conn.execute(f'SELECT {columns} FROM {table} ORDER BY id')]
                 for table,columns in fields.items()}
        return hashlib.sha256(json.dumps(facts,sort_keys=True).encode()).hexdigest()
    finally:
        conn.close()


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
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name='resource_parse_state'").fetchone():
            with conn:
                conn.execute("UPDATE resource_parse_state SET complete=1")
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
            conn.executemany("""INSERT INTO subscription
                (id,title,tmdb_id,kind,enabled,created_at) VALUES (?,?,?,'movie',0,?)""",
                ((f'sub-{i}',f'合成订阅{i}',900000+i,stamp) for i in range(16)))
            # Historical completed tasks exercise page projection without
            # inventing a modern delivery receipt or admitting runnable work.
            conn.executemany("""INSERT INTO pipeline_task
                (id,subscription_id,tmdb_id,media_kind,title,season,episode,state,created_at,updated_at,completed_at)
                VALUES (?,?,?,'movie',?,0,0,'completed',?,?,?)""",
                ((f'task-{i}',f'sub-{i%16}',900000+i%16,f'合成电影{i%16}',stamp,stamp,stamp) for i in range(200)))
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


def cpu_throttle() -> dict[str, int]:
    path = Path('/sys/fs/cgroup/cpu.stat')
    if path.exists():
        values = dict(line.split() for line in path.read_text().splitlines())
        return {key:int(values[key]) for key in ('nr_periods','nr_throttled','throttled_usec')}
    values = dict(line.split() for line in Path('/sys/fs/cgroup/cpu/cpu.stat').read_text().splitlines())
    return {'nr_periods':int(values['nr_periods']),'nr_throttled':int(values['nr_throttled']),
            'throttled_usec':int(values['throttled_time'])//1000}


def rss_bytes() -> int:
    return int(Path("/proc/self/statm").read_text().split()[1]) * os.sysconf("SC_PAGE_SIZE")


def distribution(values: list[float]) -> dict:
    ordered = sorted(values)
    return {
        "count": len(values),
        "p50": statistics.median(values) if values else None,
        "p95": ordered[__import__("math").ceil(len(values) * 0.95) - 1] if values else None,
        "max": ordered[-1] if values else None,
    }


class SyntheticTelegram:
    async def iter_messages(self, _entity, **options):
        assert MESSAGE_COUNT <= options["limit"]
        first = int(options.get("min_id", 0)) + 1
        for number in range(first, first + MESSAGE_COUNT):
            await asyncio.sleep(0.15 if PROFILE == "steady" else 0.025)  # Fixed transport delay, identical inputs.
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
 rows=[]
 async with httpx.AsyncClient(base_url='http://127.0.0.1:1158',trust_env=False,timeout=90) as client:
  response=await client.post('/api/v1/auth/login',json={'username': os.environ.get("MEDIAAUTO_ADMIN_USERNAME", "automedia").strip(), 'password': os.environ['MEDIAAUTO_ADMIN_PASSWORD']})
  response.raise_for_status()
  print(json.dumps({'event':'client-ready'}),flush=True)
  assert (await asyncio.to_thread(sys.stdin.readline)).strip()=='start'
  signal=asyncio.create_task(barrier())
  mark=time.perf_counter()
  bootstrap=await client.get(settings['paths'][0]);bootstrap.raise_for_status()
  ended=time.perf_counter()
  rows.append({'path':settings['paths'][0],'start':mark,'end':ended,'latencyMs':(ended-mark)*1000})
  await ready.wait()
  if settings['profile']=='isolated':
   for path in settings['paths']:
    remaining=settings['requests']-int(path==settings['paths'][0])
    async def phase(worker):
     amount=remaining//4+int(worker<remaining%4)
     for _ in range(amount):
      mark=time.perf_counter()
      response=await client.get(path)
      response.raise_for_status()
      assert isinstance(response.json(),(dict,list))
      ended=time.perf_counter()
      rows.append({'path':path,'start':mark,'end':ended,'latencyMs':(ended-mark)*1000})
    await asyncio.gather(*(phase(worker) for worker in range(4)))
  else:
   epoch=time.perf_counter()+.1
   async def requests(worker):
    paths=settings['paths']
    origin=epoch+worker*.1;index=0
    for _ in range(settings['requests']//4):
     for path in paths[worker:]+paths[:worker]:
      if worker==0 and index==0:
       index+=1;continue
      if path.startswith('/api/v1/library'):await ready.wait()
      if settings['profile']=='steady':await asyncio.sleep(max(0,origin+index*.4-time.perf_counter()))
      index+=1
      mark=time.perf_counter()
      response=await client.get(path)
      response.raise_for_status()
      assert isinstance(response.json(),(dict,list))
      ended=time.perf_counter()
      rows.append({'path':path,'start':mark,'end':ended,'latencyMs':(ended-mark)*1000})
      if settings['profile']=='closed':await asyncio.sleep(.02)
   await asyncio.gather(*(requests(worker) for worker in range(4)))
 await signal
 print(json.dumps({'requests':rows}),flush=True)
asyncio.run(main())
"""


async def measure(services, root_id: str, round_number: int) -> dict:
    assert services.pipeline.worker_task and not services.pipeline.worker_task.done()
    assert all(not task.done() for group in services.jobs.worker_tasks.values() for task in group)
    assert services.scheduler.task and not services.scheduler.task.done()
    budget_seconds=600 if PROFILE=="isolated" else 180
    previous_throttle = cpu_throttle()
    previous_root = len(ROOT_WALL)
    previous_summary = len(SUMMARY_WALL)
    previous_io, previous_cpu = io_counters(), time.process_time()
    previous_sql = SQL_COUNTS.copy()
    before_rss = rss_bytes()
    start = time.perf_counter()
    SCAN_STARTED.clear()
    SCAN_GATE.clear()
    lags: list[float] = []
    rss = [before_rss]
    finished: list[float | None] = [None, None]
    running = True
    client = await asyncio.create_subprocess_exec(sys.executable, '-c', CLIENT,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, limit=8*1024*1024)
    assert client.stdin and client.stdout
    client.stdin.write((json.dumps({'paths':PATHS,'requests':REQUESTS_PER_PATH,'profile':PROFILE})+'\n').encode())
    await client.stdin.drain()
    ready = json.loads(await asyncio.wait_for(client.stdout.readline(),30))
    assert ready['event']=='client-ready'
    jobs = [services.api_jobs.enqueue_telegram_sync('fixture-channel', 'incremental')['jobId'],
            services.api_jobs.asset_catalog.enqueue_scan(root_id)['jobId']]

    def states():
        return [services.jobs.store.get(job_id)['state'] for job_id in jobs]

    async def monitor():
        while running:
            mark = time.perf_counter()
            await asyncio.sleep(.02)
            now = time.perf_counter()
            lags.append(max(0, now-mark-.02)*1000)
            rss.append(rss_bytes())
            current_states = states()
            if any(value in {'failed','cancelled','waiting_user','waiting_retry'} for value in current_states):
                raise RuntimeError('background_workload_failed')
            for index, state in enumerate(current_states):
                if state == 'succeeded' and finished[index] is None:
                    finished[index] = now
                    if index == 1:
                        client.stdin.write(b'scan-ready\n')
                        await client.stdin.drain()

    monitoring = asyncio.create_task(monitor())
    try:
        while not SCAN_STARTED.is_set():
            if time.perf_counter()-start>10:raise RuntimeError('scan_start_timeout')
            await asyncio.sleep(.001)
        client.stdin.write(b'start\n')
        await client.stdin.drain()
        reading = asyncio.create_task(client.stdout.readline())
        done, _ = await asyncio.wait({reading, monitoring}, timeout=budget_seconds, return_when=asyncio.FIRST_COMPLETED)
        if monitoring in done:
            await monitoring
        if reading not in done:
            raise RuntimeError('workload_client_timeout')
        output = reading.result()
        if not output or await client.wait() != 0:
            raise RuntimeError('workload_client_failed:'+(await client.stderr.read()).decode()[-2000:])
        rows = json.loads(output)['requests']
        while states() != ['succeeded', 'succeeded']:
            if any(value in {'failed','cancelled','waiting_user','waiting_retry'} for value in states()):
                raise RuntimeError('background_workload_failed')
            if time.perf_counter()-start > budget_seconds:
                raise RuntimeError('background_workload_timed_out')
            await asyncio.sleep(.05)
    finally:
        SCAN_GATE.set()
        running = False
        with suppress(RuntimeError):
            await monitoring
        if client.returncode is None:
            client.kill()
            await client.wait()
        client.stdin.close()
    final_io = io_counters()
    final_throttle = cpu_throttle()
    latencies = {path:[row['latencyMs'] for row in rows if row['path']==path] for path in PATHS}
    assert all(len(values)==REQUESTS_PER_PATH for values in latencies.values())
    overlap = {name:sum(row['start'] <= finished[index] and row['end'] >= start for row in rows)
               for index,name in enumerate(('telegram','scan'))}
    facts = {table:services.job_conn.execute('SELECT COUNT(*) FROM '+table).fetchone()[0]
             for table in ('resource_item','media_asset','telegram_message','asset_delivery_receipt','subscription','pipeline_task')}
    assert facts == {'resource_item':RESOURCE_COUNT+round_number*MESSAGE_COUNT,
                     'media_asset':FILE_COUNT,'telegram_message':round_number*MESSAGE_COUNT,'asset_delivery_receipt':0,'subscription':16,'pipeline_task':200}
    assert all(overlap.values())
    return {'event':'round','round':round_number,'rootQueries':{'count':len(ROOT_WALL)-previous_root,'wallMs':distribution(ROOT_WALL[previous_root:]),'cpuMs':distribution(ROOT_CPU[previous_root:])},
            'summaryQueries':{'count':len(SUMMARY_WALL)-previous_summary,'wallMs':distribution(SUMMARY_WALL[previous_summary:]),'cpuMs':distribution(SUMMARY_CPU[previous_summary:])},
            'cacheState':'cold_application_then_warming' if round_number==1 else 'warm',
            'paths':{path:distribution(values) for path,values in latencies.items()},'rawLatencyMs':latencies,
            'loopLagMs':distribution(lags),'rawLoopLagMs':lags,'cpuSeconds':time.process_time()-previous_cpu,
            'cpuThrottle':{key:final_throttle[key]-previous_throttle[key] for key in final_throttle},'wallSeconds':time.perf_counter()-start,'rssBeforeBytes':before_rss,'rssAfterBytes':rss_bytes(),
            'peakSampledRssBytes':max(rss),'sqlInstrumentationEnabled':SQL_DIAGNOSTICS,'sqlStatements':dict(SQL_COUNTS-previous_sql) if SQL_DIAGNOSTICS else None,
            'fileIO':{key:final_io[key]-previous_io[key] for key in final_io},'backgroundStates':states(),
            'requestsOverlappingBackground':overlap,'counts':facts,'protocolErrors':0,'clientProcessExcluded':True,'profile':PROFILE,'clientCount':4,'requestsPerPath':REQUESTS_PER_PATH,'messagesPerRound':MESSAGE_COUNT,'arrivalSchedule':'4 concurrent clients per endpoint, no delay' if PROFILE=='isolated' else '400ms per client' if PROFILE=='steady' else '20ms after each response',
            'workerConfiguration':'pipeline=1;system=1;resources=1;sync=2;scheduler=enabled'}


async def run(root_id: str) -> None:
    import uvicorn
    from app.main import app, services
    from app.job_center.read_model import JobReadModel
    original_summary = JobReadModel.summary
    def timed_summary(query, *args, **kwargs):
        started, cpu = time.perf_counter(), time.thread_time()
        try:
            return original_summary(query, *args, **kwargs)
        finally:
            SUMMARY_WALL.append((time.perf_counter()-started)*1000)
            SUMMARY_CPU.append((time.thread_time()-cpu)*1000)
    if SQL_DIAGNOSTICS:
        JobReadModel.summary = timed_summary
    from app.services.filesystem_catalog.query import CatalogQuery
    original_root = CatalogQuery.root
    def timed_root(query, *args, **kwargs):
        started, cpu = time.perf_counter(), time.thread_time()
        try:
            return original_root(query, *args, **kwargs)
        finally:
            if kwargs.get("include_local_changes", True):
                ROOT_WALL.append((time.perf_counter()-started)*1000)
                ROOT_CPU.append((time.thread_time()-cpu)*1000)
    if SQL_DIAGNOSTICS:
        CatalogQuery.root = timed_root

    from app.services.filesystem_catalog.reader import RootReader
    original_files = RootReader.files

    def synchronized_files(reader, *args, **kwargs):
        # Synchronize the first API request with a real scan, without adding
        # artificial I/O or relying on process startup being faster than a scan.
        SCAN_STARTED.set()
        if not SCAN_GATE.wait(timeout=10):
            raise RuntimeError('scan_api_start_barrier_timeout')
        return original_files(reader, *args, **kwargs)

    RootReader.files = synchronized_files

    @app.middleware('http')
    async def start_barrier(request, call_next):
        if request.url.path == '/api/v1/dashboard':
            SCAN_GATE.set()
        return await call_next(request)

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
            json.dumps({"event": "ready", "resources": RESOURCE_COUNT, "files": FILE_COUNT, "fixtureIdentitySha256": fixture_identity_digest()}),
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
    deterministic_fixture_ids()
    logging.disable(logging.CRITICAL)
    if SQL_DIAGNOSTICS:
        instrument_connections()
    asyncio.run(run(seed()))


if __name__ == "__main__":
    with suppress(BrokenPipeError):
        main()
