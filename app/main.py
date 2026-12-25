import asyncio
import collections
import json
import logging
import os
from contextlib import AsyncExitStack, nullcontext, asynccontextmanager, suppress
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Optional

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.update_channel import draining
from app.routes.diagnostics import create_router as diagnostics_router
from app.routes.management_api import include_management_routes
from app.routes.moviepilot import is_player_route
from app.config import AppPaths, env_setting
from app.log_buffer import log_buffer_handler
from app.profiling import lag_probe, memory_probe, summary_reporter
from app.runtime import ServiceProxy
from app.security import SAFE_METHODS, SecurityManager, apply_security_headers, redact_sensitive
from app.services import playback_proxy
from app.services.http_clients import service_clients
from app.services.agent_playback_runtime import AgentPlaybackSupervisor, AuxiliaryServer
from app.services.library_inventory import InventoryUnavailable
from app.services.pan115 import Pan115FileGoneError, make_drive_client
from app.services.pan115_guard import (
    Pan115CircuitOpenError,
    Pan115GuardRegistry,
    safe_error_text,
)
from app.services.strm import SigningKeyUnavailable, verify_signature
from app.version import VERSION


# ``formatException`` 是实例方法，但它不看任何实例状态。留一个常驻的省得每条
# 日志新建一个 Formatter。
_TRACEBACK_FORMATTER = logging.Formatter()


class SensitiveDataFilter(logging.Filter):
    """日志出门之前统一脱敏，**连异常回溯一起**。

    回溯的最后一行是 ``str(exc)``，而外部库最爱把整条 URL 塞进去：httpx 的
    ``HTTPStatusError`` 带 ``api_key=``，115 的报错带分享码和 pickcode，而
    ``logger.exception`` 在 115、STRM、Telegram 补集这些路径上有三十来处。

    只换 ``record.getMessage()`` 拦不住它：``Formatter`` 是把回溯**单独格式化后
    拼在消息后面**的，压根不经过消息那一路。``JsonLogFormatter`` 当初就是因此
    自己又过了一遍 ``redact_sensitive``——但那只保住了落盘的那一份，stdout 拿到的
    仍是原文，而 Docker 的 json-file 驱动把 stdout 一样写进磁盘。

    在 filter 里做能一次盖住所有 handler：filter 跑在 formatter 之前，把脱敏后的
    结果写进 ``record.exc_text``，之后每个 ``Formatter`` 见到它就不再自己算一遍。
    """

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = redact_sensitive(record.getMessage())
        record.args = ()
        if record.exc_info and not record.exc_text:
            record.exc_text = _TRACEBACK_FORMATTER.formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = redact_sensitive(record.exc_text)
        if record.stack_info:
            record.stack_info = redact_sensitive(record.stack_info)
        return True


logging.basicConfig(level=logging.INFO)
log_buffer_handler.setFormatter(logging.Formatter("%(message)s"))
log_buffer_handler.addFilter(SensitiveDataFilter())
root_logger = logging.getLogger()
for handler in root_logger.handlers:
    handler.addFilter(SensitiveDataFilter())
root_logger.addHandler(log_buffer_handler)
# Dependency request logs include full query strings. Keep operational errors,
# but never persist routine URLs that may contain API keys.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpx2").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
# MTProto 的长连接本来就会被对端定期掐掉再重连，Telethon 每次都记一条 WARNING
# 「Server closed the connection」。这一个 logger 占了落盘 WARNING 的 97%
# （4768/4927），运行日志翻十屏都是它，真出事的那几条根本看不见。压到 ERROR：
# 掉线本身不是故障，真连不上会以同步作业的失败码和堆栈的形式浮上来，
# ``telethon.network.mtprotosender`` 也留在 WARNING 上没动。
logging.getLogger("telethon.network.connection.connection").setLevel(logging.ERROR)
logger = logging.getLogger("main")


class SPAStaticFiles(StaticFiles):
    active_files: StaticFiles | None = None
    previous_files: StaticFiles | None = None

    def lookup_path(self, path: str):
        if self.active_files and self.active_files.directory and Path(self.active_files.directory).is_dir():
            found = self.active_files.lookup_path(path)
            if found[1] is not None or not path.startswith("assets/"):
                return found
            if self.previous_files:
                previous = self.previous_files.lookup_path(path)
                if previous[1] is not None:
                    return previous
        return super().lookup_path(path)

    async def get_response(self, path: str, scope):
        try:
            response = await super().get_response(path, scope)
        except StarletteHTTPException as exc:
            if exc.status_code == 404 and "." not in Path(path).name:
                return await super().get_response("index.html", scope)
            raise
        if response.status_code == 404 and "." not in Path(path).name:
            return await super().get_response("index.html", scope)
        return response

services = ServiceProxy()
security = SecurityManager()
started_at = datetime.now().astimezone()
_redirect_server: Optional[uvicorn.Server] = None
_file_log_handler: Optional[RotatingFileHandler] = None
_redirect_hits: dict[str, collections.deque[float]] = {}
# Behind a reverse proxy every viewer shares the proxy's address (uvicorn only
# trusts X-Forwarded-For from 127.0.0.1, and a spoofable header must not be the
# rate-limit key).  The signature below is what keeps strangers out; this
# counter only damps abuse, so it has to leave room for a seek-heavy 4K stream.
_REDIRECT_LIMIT = 300
_REDIRECT_WINDOW_SECONDS = 60.0
# /redirect is public and unauthenticated, so the counter map is keyed by an
# attacker-controlled dimension. Idle clients are dropped and the map is
# bounded so it can never grow with the number of source addresses seen.
_REDIRECT_CLIENT_LIMIT = 4096


def _evict_idle_redirect_clients(now: float) -> None:
    for key in [
        key for key, hits in _redirect_hits.items()
        if not hits or now - hits[-1] >= _REDIRECT_WINDOW_SECONDS
    ]:
        _redirect_hits.pop(key, None)
    # Drop the least recently seen clients rather than refusing a new one:
    # playback must not fail because of someone else's request volume.
    while len(_redirect_hits) >= _REDIRECT_CLIENT_LIMIT:
        oldest = min(_redirect_hits, key=lambda item: _redirect_hits[item][-1])
        _redirect_hits.pop(oldest, None)


def _allow_redirect(request: Request) -> bool:
    now = asyncio.get_running_loop().time()
    key = request.client.host if request.client else "unknown"
    if key not in _redirect_hits and len(_redirect_hits) >= _REDIRECT_CLIENT_LIMIT:
        _evict_idle_redirect_clients(now)
    hits = _redirect_hits.setdefault(key, collections.deque())
    while hits and now - hits[0] >= _REDIRECT_WINDOW_SECONDS:
        hits.popleft()
    if len(hits) >= _REDIRECT_LIMIT:
        return False
    hits.append(now)
    return True


def _playback_drive(drive_id: str) -> Optional[dict]:
    """Pick the drive a playback URL names, falling back to the default one."""
    drives = services.db_cloud_repo.fetch_all()
    if not drives:
        return None
    return (
        next((item for item in drives if drive_id and item["id"] == drive_id), None)
        or next((item for item in drives if item["is_default"]), drives[0])
    )


async def resolve_redirect(
    request: Request, path: str, pickcode: str = "",
    drive_id: Optional[str] = None, signature: str = "",
):
    # Checked before anything else: an unsigned request must not reach the
    # drive lookup, let alone spend a 115 request.
    try:
        valid = verify_signature(path, pickcode, drive_id or "", signature)
    except SigningKeyUnavailable as exc:
        return await signing_key_unavailable(request, exc)
    if not valid:
        raise HTTPException(403, "播放链接签名无效")
    with services.db_conn.request_scope() if services.initialized else nullcontext():
        drive = _playback_drive(drive_id or "")
    if drive is None:
        raise HTTPException(502, "未配置云盘")
    # 115 binds the direct link to the User-Agent that asked for it. A caller
    # that sends none can never satisfy that check, so it gets the bytes
    # relayed through us under an agent we control on both ends instead.
    user_agent = (request.headers.get("user-agent") or "").strip()
    relayed = not user_agent
    try:
        # 115 is reachable directly from the NAS. The shared outbound proxy is
        # for services that need it; routing playback through it can make every
        # STRM fail when that proxy cannot connect to 115.
        url = await make_drive_client(drive, drive["configs"], None).direct_link(
            pickcode, path, playback_proxy.PROXY_USER_AGENT if relayed else user_agent
        )
    except Pan115CircuitOpenError as exc:
        response = JSONResponse({"detail": "115 风控保护已开启"}, status_code=503)
        response.headers["Retry-After"] = str(exc.retry_after)
        return response
    except Pan115FileGoneError:
        # 115 说这个文件没了。502 会让播放器把它当成临时故障，隔一会儿再来撞
        # 一次同一个 pickcode；404 才是让它停下来、去刷新媒体库的那个答案。
        logger.info("播放直链指向的文件已不在 115 上")
        raise HTTPException(404, "该文件在 115 上已不存在，请刷新媒体库") from None
    except Exception as exc:
        # 不打 ``exc`` 本身：httpx 的异常文本里是整条 URL，query 带着 pickcode。
        logger.error("播放直链解析失败：%s", safe_error_text(exc))
        raise HTTPException(502, "播放直链暂时取不到，请稍后重试") from exc
    if not relayed:
        return RedirectResponse(url)
    if request.method == "HEAD":
        return await playback_proxy.probe(url, request.headers)
    return await playback_proxy.stream(url, request.headers)


redirect_app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


@redirect_app.get("/healthz")
async def redirect_health():
    return "ok"


# Players probe a remote .strm with HEAD before they open it, and FastAPI's
# @get does not imply HEAD the way Starlette's own routes do.
@redirect_app.api_route("/redirect", methods=["GET", "HEAD"])
async def redirect_only(request: Request, path: str, pickcode: str = "", driveId: Optional[str] = None, sig: str = ""):
    if not _allow_redirect(request):
        return JSONResponse({"detail": "播放请求过于频繁，请稍后重试"}, status_code=429,
                            headers={"Retry-After": "60"})
    return await resolve_redirect(request, path, pickcode, driveId, sig)


async def run_redirect_server() -> None:
    global _redirect_server
    _redirect_server = AuxiliaryServer(
        uvicorn.Config(
            redirect_app, host="0.0.0.0", port=11580, log_level="warning",
            log_config=None, access_log=False, proxy_headers=False, timeout_graceful_shutdown=5,
        )
    )
    try:
        await _redirect_server.serve()
    finally:
        _redirect_server = None


class RedirectSupervisor:
    def __init__(self) -> None:
        self.task: Optional[asyncio.Task] = None
        self.ready = False
        self.last_error: Optional[str] = None

    async def start(self) -> None:
        self.last_error = None
        self.task = asyncio.create_task(
            self._run_guarded(), name="redirect-supervisor"
        )
        # Unit tests replace the runner with a no-op. Production waits for
        # Uvicorn to confirm the socket has been bound.
        if run_redirect_server.__module__ != __name__:
            self.ready = True
            return
        for _ in range(100):
            if self.task.done():
                error = self.task.exception()
                self.last_error = self.last_error or redact_sensitive(
                    str(error or "重定向服务已退出")
                )
                raise RuntimeError("11580 重定向服务启动失败") from error
            if _redirect_server and _redirect_server.started:
                self.ready = True
                return
            await asyncio.sleep(0.05)
        await self.stop()
        self.last_error = "端口启动确认超时"
        raise RuntimeError("11580 重定向服务启动确认超时")

    async def _run_guarded(self) -> None:
        try:
            await run_redirect_server()
        except asyncio.CancelledError:
            raise
        except BaseException as exc:
            self.ready = False
            self.last_error = redact_sensitive(str(exc) or type(exc).__name__)
            logger.error("Redirect service stopped: %s", self.last_error)

    async def stop(self) -> None:
        global _redirect_server
        self.ready = False
        if _redirect_server:
            _redirect_server.should_exit = True
        if self.task and not self.task.done():
            try:
                await asyncio.wait_for(self.task, timeout=7)
            except asyncio.TimeoutError:
                self.task.cancel()
                with suppress(asyncio.CancelledError):
                    await self.task
        self.task = None

    def status(self) -> dict:
        running = bool(self.ready and self.task and not self.task.done())
        error = self.last_error
        if self.task and self.task.done() and not error:
            try:
                exc = self.task.exception()
                error = redact_sensitive(str(exc or "重定向服务意外退出"))
            except asyncio.CancelledError:
                error = None
        return {"ready": running, "lastError": error}


class JsonLogFormatter(logging.Formatter):
    """写入 JSON 日志时对消息和回溯脱敏，包括未安装日志过滤器的调用场景。"""

    # 一条日志不该把整个文件挤满。留尾不留头：异常本身和最靠近它的那几帧在末尾。
    TRACEBACK_LIMIT = 4000

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "timestamp": datetime.now().astimezone().isoformat(),
            "level": record.levelname,
            "category": record.name,
            "message": redact_sensitive(record.getMessage()),
        }
        if record.exc_info:
            trace = redact_sensitive(self.formatException(record.exc_info))
            if len(trace) > self.TRACEBACK_LIMIT:
                trace = "…（前略）\n" + trace[-self.TRACEBACK_LIMIT:]
            payload["traceback"] = trace
        return json.dumps(payload, ensure_ascii=False)


redirect_supervisor = RedirectSupervisor()
agent_playback_supervisor = AgentPlaybackSupervisor(resolve_redirect, _allow_redirect)


def _configure_file_logging() -> None:
    global _file_log_handler
    if _file_log_handler is not None:
        return
    AppPaths.ensure()
    _file_log_handler = RotatingFileHandler(
        AppPaths.LOGS / "automedia.jsonl",
        maxBytes=10 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    _file_log_handler.setFormatter(JsonLogFormatter())
    _file_log_handler.addFilter(SensitiveDataFilter())
    root_logger.addHandler(_file_log_handler)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    async with AsyncExitStack() as cleanup:
        await cleanup.enter_async_context(service_clients())
        cleanup.push_async_callback(Pan115GuardRegistry.close_all)
        cleanup.push_async_callback(services.close)
        cleanup.push_async_callback(redirect_supervisor.stop)
        cleanup.push_async_callback(lag_probe.stop)
        cleanup.push_async_callback(memory_probe.stop)
        cleanup.push_async_callback(summary_reporter.stop)
        cleanup.push_async_callback(agent_playback_supervisor.stop)
        services.initialize()
        security.validate_configuration()
        from app.application.player_access import PlayerAccess
        PlayerAccess(services.db_conn.connection(), security).sync_credentials()
        _configure_file_logging()
        await services.bootstrap()
        await redirect_supervisor.start()
        # 迟滞探针要在所有后台循环起来之后才开始量，否则会把 bootstrap 期间
        # 一次性的迁移和建表算成日常阻塞。
        lag_probe.start()
        memory_probe.start()
        summary_reporter.start()
        await agent_playback_supervisor.start()
        yield


app = FastAPI(title="AutoMedia", version=VERSION, docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)


@redirect_app.exception_handler(SigningKeyUnavailable)
@app.exception_handler(SigningKeyUnavailable)
async def signing_key_unavailable(_request: Request, exc: SigningKeyUnavailable):
    return JSONResponse({"detail": str(exc), "code": "strm_signing_key_unavailable"}, status_code=503)


@app.exception_handler(InventoryUnavailable)
async def inventory_unavailable(request: Request, exc: InventoryUnavailable):
    return JSONResponse({"detail": str(exc), "code": exc.code}, status_code=503)


@app.exception_handler(RequestValidationError)
async def api_validation_error(request: Request, exc: RequestValidationError):
    if request.url.path in {"/api/v1/auth/login", "/api/v1/auth/account"}:
        # Default errors can echo the invalid request (including plaintext password fields).
        return JSONResponse({"detail": "登录信息格式不正确"}, status_code=422)
    return await request_validation_exception_handler(request, exc)


@app.exception_handler(StarletteHTTPException)
async def api_http_error(request: Request, exc: StarletteHTTPException):
    if is_player_route(request.method, request.url.path):
        return JSONResponse(
            {"success": False, "message": redact_sensitive(exc.detail), "data": {}},
            status_code=exc.status_code, headers=exc.headers,
        )
    return await http_exception_handler(request, exc)


@app.middleware("http")
async def security_middleware(request: Request, call_next):
    public = request.url.path in {"/healthz", "/redirect", "/api/v1/auth/login", "/api/v1/auth/session"}
    if (request.url.path.startswith("/api/v1/") and not public
            and not is_player_route(request.method, request.url.path)):
        try:
            session = await run_in_threadpool(security.authenticate_request, request)
        except HTTPException as unavailable:
            response = JSONResponse({"detail": unavailable.detail}, status_code=unavailable.status_code)
            apply_security_headers(response)
            return response
        if session is None:
            response = JSONResponse({"detail": "请先登录"}, status_code=401)
            apply_security_headers(response)
            return response
        request.state.session = session
        if request.method not in SAFE_METHODS and not security.check_csrf(request, session):
            response = JSONResponse({"detail": "CSRF 校验失败"}, status_code=403)
            apply_security_headers(response)
            return response
    if (request.method not in SAFE_METHODS and draining() and request.url.path != "/api/v1/auth/login"
            and not request.url.path.startswith("/api/v1/system/updates/requests/")):
        response = JSONResponse({"detail": "正在更新，请稍后重试"}, status_code=503, headers={"Retry-After": "5"})
        apply_security_headers(response)
        return response
    with services.db_conn.request_scope() if services.initialized else nullcontext():
        response = await call_next(request)
        if request.url.path.startswith("/api/v1/auth/"):
            response.headers["Cache-Control"] = "no-store"
        apply_security_headers(response)
        return response


@app.get("/healthz")
async def health():
    return "ok"


def _component_status() -> dict:
    disabled = env_setting("DISABLE_WORKER").lower() in {
        "1", "true", "yes"
    }
    database_error = None
    database_ready = False
    if services.initialized:
        try:
            services.db_conn.execute("SELECT 1").fetchone()
            database_ready = True
        except Exception as exc:
            database_error = redact_sensitive(str(exc))

    def task_status(task: Optional[asyncio.Task]) -> dict:
        if disabled:
            return {"ready": True, "disabled": True, "lastError": None}
        running = bool(task and not task.done())
        error = None
        if task and task.done():
            try:
                error = redact_sensitive(str(task.exception() or "任务意外退出"))
            except asyncio.CancelledError:
                error = "任务已停止"
        return {"ready": running, "disabled": False, "lastError": error}

    def workers_status() -> dict:
        if disabled:
            return {"ready": True, "disabled": True, "lanes": {}}
        if not services.initialized:
            return {"ready": False, "disabled": False, "lanes": {}}
        lanes = {}
        for lane, tasks in services.jobs.worker_tasks.items():
            lanes[lane] = {
                "ready": bool(tasks) and all(not task.done() for task in tasks),
                "slots": len(tasks),
                "runningSlots": sum(not task.done() for task in tasks),
                "lastError": next(
                    (
                        redact_sensitive(str(task.exception() or "任务意外退出"))
                        for task in tasks if task.done() and not task.cancelled()
                    ),
                    None,
                ),
            }
        return {
            "ready": bool(lanes) and all(item["ready"] for item in lanes.values()),
            "disabled": False,
            "lanes": lanes,
        }

    telegram_error = (
        services.telegram_source.restore_error if services.initialized else None
    )
    return {
        "database": {"ready": database_ready, "lastError": database_error},
        "pipeline": task_status(
            services.pipeline.worker_task if services.initialized else None
        ),
        "jobWorker": workers_status(),
        "scheduler": task_status(
            services.scheduler.task if services.initialized else None
        ),
        "redirect": redirect_supervisor.status(),
        "agentPlayback": agent_playback_supervisor.status(),
        "telegram": {
            "ready": telegram_error is None,
            "optional": True,
            "configured": bool(services.initialized and services.telegram_source.client),
            "lastError": telegram_error,
        },
    }


@app.get("/readyz")
async def readiness(local: bool = False):
    components = _component_status()
    playback = components["agentPlayback"]
    if local and playback["enabled"]:
        playback["ready"] = playback["listenerReady"] and playback["monitorReady"]
    ready = all(
        component["ready"] for component in components.values()
        if not component.get("optional")
    )
    return JSONResponse(
        {"ready": ready, "components": components, "codeBackend": os.getenv("AUTOMEDIA_PROCESS_BACKEND"),
         "codeProcess": os.getenv("AUTOMEDIA_PROCESS_RELEASE")},
        status_code=200 if ready else 503,
    )


@app.api_route("/redirect", methods=["GET", "HEAD"])
async def redirect(request: Request, path: str, pickcode: str = "", driveId: Optional[str] = None, sig: str = ""):
    if not _allow_redirect(request):
        return JSONResponse({"detail": "播放请求过于频繁，请稍后重试"}, status_code=429,
                            headers={"Retry-After": "60"})
    return await resolve_redirect(request, path, pickcode, driveId, sig)


def _system_status() -> dict:
    seconds = int((datetime.now().astimezone() - started_at).total_seconds())
    components = _component_status()
    return {
        "status": (
            "ok" if all(
                item["ready"] for item in components.values()
                if not item.get("optional")
            )
            else "degraded"
        ),
        "uptimeSeconds": seconds,
        "components": components,
    }


include_management_routes(app, services, security, _system_status)
app.include_router(diagnostics_router(services))

@app.api_route("/api/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"], include_in_schema=False)
async def unknown_api(path: str):
    raise HTTPException(404, "接口不存在")


frontend_root = Path(__file__).resolve().parent.parent / "WebFrontend"
frontend = (
    frontend_root / "dist"
    if (frontend_root / "dist").exists()
    else frontend_root
)
if frontend.exists():
    static = SPAStaticFiles(directory=str(frontend), html=True)
    if code_root := os.getenv("AUTOMEDIA_CODE_ROOT"):
        # Resolve the atomic links for each request. Keep old hashed assets
        # available for pages opened just before the switch.
        static.active_files = StaticFiles(directory=Path(code_root) / "current/WebFrontend/dist", check_dir=False)
        static.previous_files = StaticFiles(directory=Path(code_root) / "previous/WebFrontend/dist", check_dir=False)
        static.all_directories = [Path("/app/WebFrontend/dist")]
    app.mount("/", static, name="frontend")


if __name__ == "__main__":
    # Preserve the redaction filters installed above; Uvicorn's default logging
    # configuration would replace these handlers after module import.
    uvicorn.run(app, host="0.0.0.0", port=1158, log_level="info", log_config=None)
