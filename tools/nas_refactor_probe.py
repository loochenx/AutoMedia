"""Read-only, fixed-workload API/CPU/RSS measurement on the NAS.

For a cold application run, start the private snapshot container immediately
before invoking --cache-state cold. This tool never restarts services or flushes
system caches. A cold-start round warms the application as requests proceed;
first-request latency is recorded separately from the steady-workload p95.
"""
from __future__ import annotations

import argparse
import getpass
import sys
import json
import math
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Callable

SERVICES = ("automedia", "automedia-drivemby-agent", "pansou-app")
PATHS = (
    "/api/v1/dashboard", "/api/v1/library?limit=20", "/api/v1/jobs/summary",
    "/api/v1/subscriptions", "/api/v1/assets/overview",
    "/api/v1/resources/stats",
)
INNER = r'''
import hashlib, http.cookiejar, json, os, sqlite3, statistics, sys, time, urllib.request, urllib.error
from contextlib import closing
from pathlib import Path
settings=json.loads(sys.stdin.readline())
client=urllib.request.build_opener(urllib.request.ProxyHandler({}),urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
def emit(value):
 print(json.dumps(value),flush=True)
def request(path, body=None):
 req=urllib.request.Request("http://127.0.0.1:1158"+path,data=json.dumps(body).encode() if body else None,headers={"Content-Type":"application/json"})
 try:
  with client.open(req,timeout=10) as response:
   if response.status != 200: raise RuntimeError("unexpected_http_status")
   return json.load(response)
 except urllib.error.HTTPError as exc:
  raise RuntimeError("http_"+str(exc.code)) from None
 except (urllib.error.URLError, TimeoutError):
  raise RuntimeError("request_unavailable") from None
try:
 credentials=settings.pop("login",None)
 if credentials is None and not os.environ.get("AUTOMEDIA_PROBE_COPY"):
  database=Path(os.environ.get("AUTOMEDIA_DATA_DIR","/data"))/"automedia.sqlite"
  with closing(sqlite3.connect(database.resolve().as_uri()+"?mode=ro",uri=True)) as db:
   if db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='console_account'").fetchone() and db.execute("SELECT 1 FROM console_account WHERE revision<>'' LIMIT 1").fetchone():
    raise RuntimeError("managed_account_requires_prompt_login")
 request("/api/v1/auth/login",credentials or {"username": os.environ.get("AUTOMEDIA_ADMIN_USERNAME", "automedia").strip(), "password": os.environ["AUTOMEDIA_ADMIN_PASSWORD"]})
 del credentials
 for _ in range(settings["warmup"]):
  for path in settings["paths"]: request(path)
 emit({"event":"ready","pid":os.getpid()})
 for number in range(settings["rounds"]):
  if sys.stdin.readline().strip() != "run": raise RuntimeError("probe_protocol_error")
  samples={path:[] for path in settings["paths"]}
  for _ in range(settings["requests"]):
   for path in settings["paths"]:
    start=time.perf_counter();request(path);samples[path].append((time.perf_counter()-start)*1000)
    if settings["sleep_ms"]: time.sleep(settings["sleep_ms"]/1000)
  emit({"event":"round","number":number+1,"paths":{path:{"count":len(values),"first_ms":values[0],"p50_ms":statistics.median(values),"p95_ms":sorted(values)[max(0,__import__("math").ceil(len(values)*.95)-1)]} for path,values in samples.items()},"rawLatencyMs":samples,"protocolErrors":0})
 if sys.stdin.readline().strip() != "facts": raise RuntimeError("probe_protocol_error")
 from app.config import AppPaths
 from app.db import Database
 conn=Database.connect()
 try:
  counts={table:conn.execute("SELECT count(*) FROM "+table).fetchone()[0] for table in ("subscription","player_subscription_id","pipeline_task","asset_delivery_receipt","media_asset")}
 finally: conn.close()
 emit({"event":"facts","counts":counts,"signingKeySha256":hashlib.sha256(AppPaths.STRM_KEY.read_bytes()).hexdigest()})
except Exception as exc:
 # Never return exception text, response bodies, credentials or tracebacks.
 code=str(exc) if isinstance(exc,RuntimeError) and (str(exc).startswith("http_") or str(exc) in {"request_unavailable","probe_protocol_error","unexpected_http_status","managed_account_requires_prompt_login"}) else type(exc).__name__
 emit({"event":"error","code":code})
 sys.exit(1)
'''


def proc_stat(value: str) -> dict[str, int]:
    """Read fields safely when comm contains whitespace or closing parentheses."""
    fields = value.rsplit(") ", 1)[1].split()
    return {
        "startTicks": int(fields[19]),
        # Waited-for children disappear from docker top; retain their lifetime
        # CPU here so short-lived child processes do not lose consumed work.
        "cpuTicks": sum(int(fields[index]) for index in (11, 12, 13, 14)),
    }


def proc_status(value: str) -> tuple[int, int | None]:
    fields = {line.split(":", 1)[0]: line.split(":", 1)[1].strip() for line in value.splitlines() if ":" in line}
    rss = int(fields.get("VmRSS", "0 kB").split()[0]) * 1024
    namespace_pid = int(fields["NSpid"].split()[-1]) if fields.get("NSpid") else None
    return rss, namespace_pid


def sample_services(services: list[str], *, excluded: tuple[int, int] | None = None) -> dict:
    result = {}
    for name in services:
        rows = subprocess.check_output(["docker", "top", name, "-eo", "pid"], text=True).splitlines()[1:]
        processes = {}
        for row in rows:
            pid = int(row.strip())
            try:
                stat = proc_stat(Path(f"/proc/{pid}/stat").read_text())
                rss, namespace_pid = proc_status(Path(f"/proc/{pid}/status").read_text())
            except FileNotFoundError:
                continue  # A reaped child is retained in its parent's CPU ticks.
            if excluded == (pid, stat["startTicks"]):
                continue
            processes[pid] = {**stat, "rssBytes": rss, "namespacePid": namespace_pid}
        result[name] = {
            "cpuTicks": sum(p["cpuTicks"] for p in processes.values()),
            "rssBytes": sum(p["rssBytes"] for p in processes.values()),
            "processes": processes,
        }
    return result


def workload_delta(before: dict, after: dict, clock_ticks: int) -> dict:
    services = {}
    for name, previous in before.items():
        current = after[name]
        old_processes, new_processes = previous["processes"], current["processes"]
        reused = any(pid in new_processes and value["startTicks"] != new_processes[pid]["startTicks"]
                     for pid, value in old_processes.items())
        delta = current["cpuTicks"] - previous["cpuTicks"]
        services[name] = {
            "cpuSeconds": delta / clock_ticks,
            "rssBeforeBytes": previous["rssBytes"], "rssAfterBytes": current["rssBytes"],
            "processesBefore": len(old_processes), "processesAfter": len(new_processes),
            "counterValid": delta >= 0 and not reused,
        }
    return {
        "services": services,
        "cpuSeconds": sum(row["cpuSeconds"] for row in services.values()),
        "rssBeforeBytes": sum(row["rssBeforeBytes"] for row in services.values()),
        "rssAfterBytes": sum(row["rssAfterBytes"] for row in services.values()),
        "counterValid": all(row["counterValid"] for row in services.values()),
    }


def read_event(process: subprocess.Popen, expected: str) -> dict:
    if process.stdout is None:
        raise RuntimeError("probe_stdout_missing")
    line = process.stdout.readline()
    try:
        value = json.loads(line)
    except (ValueError, TypeError):
        raise RuntimeError("probe_output_invalid") from None
    if value.get("event") == "error":
        raise RuntimeError("probe_inner_" + str(value.get("code", "failed")))
    if value.get("event") != expected:
        raise RuntimeError("probe_protocol_error")
    return value


def validate_latencies(event: dict, paths: tuple[str, ...], count: int) -> dict[str, list[float]]:
    """Preserve every measurement; reject summaries that do not match the wire data."""
    raw = event.get("rawLatencyMs")
    summaries = event.get("paths")
    if not isinstance(raw, dict) or not isinstance(summaries, dict):
        raise RuntimeError("probe_latency_raw_missing")
    if set(raw) != set(paths) or set(summaries) != set(paths):
        raise RuntimeError("probe_latency_paths_invalid")
    result = {}
    for path in paths:
        values, summary = raw[path], summaries[path]
        if (not isinstance(values, list) or len(values) != count or not isinstance(summary, dict)
                or type(summary.get("count")) is not int or summary["count"] != count):
            raise RuntimeError("probe_latency_count_invalid")
        for value in values:
            try:
                valid = type(value) in (int, float) and math.isfinite(value) and value >= 0
            except OverflowError:
                valid = False
            if not valid:
                raise RuntimeError("probe_latency_sample_invalid")
        expected = sorted(values)[math.ceil(count * .95) - 1]
        supplied = summary.get("p95_ms")
        if type(supplied) not in (int, float) or supplied != expected:
            raise RuntimeError("probe_latency_p95_mismatch")
        # Retain input order, zeroes and high samples; never trim or round.
        result[path] = list(values)
    return result


def validate_names(main_container: str, services: list[str]) -> None:
    if not services or len(set(services)) != len(services) or main_container not in services:
        raise ValueError("services_must_be_unique_and_include_main")
    for name in [main_container, *services]:
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", name):
            raise ValueError("container_name_invalid")


def measure(args: argparse.Namespace) -> dict:
    services = args.services.split(",") if args.services else [args.main_container, *SERVICES[1:]]
    validate_names(args.main_container, services)
    infos = json.loads(subprocess.check_output(["docker", "inspect", *services]))
    metadata = [{
        "name": value["Name"].lstrip("/"), "image": value["Image"],
        "pid": value["State"]["Pid"], "startedAt": value["State"].get("StartedAt"),
        "restartCount": value["RestartCount"],
        "project": (value["Config"].get("Labels") or {}).get("com.docker.compose.project"),
        "mounts": [{"source": mount["Source"], "destination": mount["Destination"]} for mount in value["Mounts"]],
    } for value in infos]
    clock_ticks = int(os.sysconf("SC_CLK_TCK"))
    settings = {"paths": PATHS, "rounds": args.rounds, "requests": args.requests_per_path,
                "sleep_ms": args.sleep_ms, "warmup": 0 if args.cache_state == "cold" else args.warmup_requests}
    credentials = {}
    if getattr(args, "prompt_login", False):
        if not sys.stdin.isatty():
            raise ValueError("prompt_login_requires_terminal")
        credentials = {"login": {"username": input("AutoMedia 用户名：").strip(),
                                 "password": getpass.getpass("AutoMedia 当前密码：")}}
    process = subprocess.Popen(["docker", "exec", "-i", args.main_container, "python", "-u", "-c", INNER],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    if process.stdin is None:
        raise RuntimeError("probe_stdin_missing")

    def send(value: str) -> None:
        process.stdin.write(value + "\n")
        process.stdin.flush()

    try:
        send(json.dumps({**settings, **credentials}))
        credentials.clear()
        ready = read_event(process, "ready")
        initial = sample_services(services)
        matches = [(pid, value["startTicks"]) for pid, value in initial[args.main_container]["processes"].items()
                   if value["namespacePid"] == ready["pid"]]
        if len(matches) != 1:
            raise RuntimeError("probe_process_unidentified")
        excluded = matches[0]
        rounds = []
        for number in range(args.rounds):
            before = sample_services(services, excluded=excluded)
            start = time.monotonic()
            send("run")
            event = read_event(process, "round")
            elapsed = time.monotonic() - start
            after = sample_services(services, excluded=excluded)
            delta = workload_delta(before, after, clock_ticks)
            raw = validate_latencies(event, PATHS, args.requests_per_path)
            rounds.append({
                "number": number + 1,
                "cacheState": "cold_start_then_warming" if number == 0 and args.cache_state == "cold" else "warm",
                "wallSeconds": elapsed, "paths": event["paths"], "rawLatencyMs": raw,
                "protocolErrors": event["protocolErrors"], **delta,
            })
        send("facts")
        facts = read_event(process, "facts")
        process.stdin.close()
        if process.wait(timeout=20) != 0:
            raise RuntimeError("probe_inner_failed")
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
    final_infos = json.loads(subprocess.check_output(["docker", "inspect", *services]))
    restarts = any((value["State"]["Pid"], value["RestartCount"]) != (original["State"]["Pid"], original["RestartCount"])
                   for value, original in zip(final_infos, infos, strict=True))
    return {
        "services": metadata, "mainContainer": args.main_container,
        "workload": {"roundCount": args.rounds, "requestsPerPathPerRound": args.requests_per_path,
                     "paths": PATHS, "sleepMs": args.sleep_ms, "initialCacheState": args.cache_state,
                     "warmupRequestsPerPath": settings["warmup"], "systemCacheAction": "unchanged",
                     "freshStartupRequiredForCold": args.cache_state == "cold",
                     "cpuClockTicksPerSecond": clock_ticks, "probeProcessExcluded": True},
        "rounds": rounds,
        "cpuSeconds": sum(row["cpuSeconds"] for row in rounds),
        "wallSeconds": sum(row["wallSeconds"] for row in rounds),
        "rssBeforeBytes": rounds[0]["rssBeforeBytes"], "rssAfterBytes": rounds[-1]["rssAfterBytes"],
        "counterValid": not restarts and all(row["counterValid"] for row in rounds),
        "restartedDuringProbe": restarts,
        "counts": facts["counts"], "signingKeySha256": facts["signingKeySha256"],
    }


def bounded_int(low: int, high: int) -> Callable[[str], int]:
    def parse(value: str) -> int:
        result = int(value)
        if not low <= result <= high:
            raise argparse.ArgumentTypeError(f"must_be_between_{low}_and_{high}")
        return result
    return parse


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--main-container", default=SERVICES[0])
    parser.add_argument("--prompt-login", action="store_true", help="仅手动实测时，在终端安全输入当前管理账号；不写文件或报告")
    parser.add_argument("--services", help="Comma-separated containers; must include main-container")
    parser.add_argument("--cache-state", choices=("cold", "warm"), default="warm")
    parser.add_argument("--warmup-requests", type=bounded_int(1, 100), default=1)
    parser.add_argument("--rounds", type=bounded_int(1, 10), default=2)
    parser.add_argument("--requests-per-path", type=bounded_int(1, 1000), default=50)
    parser.add_argument("--sleep-ms", type=bounded_int(0, 1000), default=10)
    args = parser.parse_args()
    try:
        print(json.dumps(measure(args), indent=2))
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        # Raw Docker errors can contain runtime paths and environment values.
        code = str(exc) if isinstance(exc, (ValueError, RuntimeError)) else type(exc).__name__
        parser.exit(1, f"probe_failed: {code}\n")


if __name__ == "__main__":
    main()
