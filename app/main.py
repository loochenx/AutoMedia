import asyncio
import collections
import logging
from contextlib import asynccontextmanager, suppress
from datetime import datetime
from pathlib import Path
from typing import Optional

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app.routes.integrations import create_router as integrations_router
from app.routes.jobs import create_router as jobs_router
from app.routes.product import create_router as product_router
from app.routes.resources import create_router as resources_router
from app.routes.settings import create_router as settings_router
from app.routes.telegram import create_router as telegram_router
from app.runtime import AppServices
from app.security import SAFE_METHODS, SecurityManager, apply_security_headers, redact_sensitive
from app.services.pan115 import make_drive_client
from app.services.pan115_guard import Pan115CircuitOpenError, Pan115GuardRegistry
from app.services.pan115_qr import Pan115QRLogin


class LogBufferHandler(logging.Handler):
    def __init__(self, maxlen: int = 300):
        super().__init__()
        self.buffer = collections.deque(maxlen=maxlen)

    def emit(self, record: logging.LogRecord) -> None:
        self.buffer.append({
            "timestamp": datetime.now().astimezone().isoformat(),
            "level": record.levelname,
            "category": record.name,
            "message": redact_sensitive(self.format(record)),
        })


class SensitiveDataFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = redact_sensitive(record.getMessage())
        record.args = ()
        return True


logging.basicConfig(level=logging.INFO)
log_buffer_handler = LogBufferHandler()
log_buffer_handler.setFormatter(logging.Formatter("%(message)s"))
log_buffer_handler.addFilter(SensitiveDataFilter())
root_logger = logging.getLogger()
for handler in root_logger.handlers:
    handler.addFilter(SensitiveDataFilter())
root_logger.addHandler(log_buffer_handler)
# Dependency request logs include full query strings. Keep operational errors,
# but never persist routine URLs that may contain API keys.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger("main")

services = AppServices()
security = SecurityManager()
started_at = datetime.now().astimezone()
_redirect_task: Optional[asyncio.Task] = None


async def resolve_redirect(path: str, pickcode: str = "", drive_id: Optional[str] = None):
    drives = services.db_cloud_repo.fetch_all()
    if not drives:
        raise HTTPException(502, "未配置云盘")
    drive = next((item for item in drives if drive_id and item["id"] == drive_id), None)
    drive = drive or next((item for item in drives if item["is_default"]), drives[0])
    try:
        url = await make_drive_client(drive, drive["configs"], services.http_proxy).direct_link(pickcode, path)
        return RedirectResponse(url)
    except Pan115CircuitOpenError as exc:
        response = JSONResponse({"detail": "115 风控保护已开启"}, status_code=503)
        response.headers["Retry-After"] = str(exc.retry_after)
        return response
    except Exception as exc:
        logger.error("Redirect resolution failed: %s", exc)
        raise HTTPException(502, "播放直链解析失败") from exc


redirect_app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


@redirect_app.get("/healthz")
def redirect_health():
    return "ok"


@redirect_app.get("/redirect")
async def redirect_only(path: str, pickcode: str = "", driveId: Optional[str] = None):
    return await resolve_redirect(path, pickcode, driveId)


async def run_redirect_server() -> None:
    server = uvicorn.Server(uvicorn.Config(redirect_app, host="0.0.0.0", port=11580, log_level="warning"))
    await server.serve()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global _redirect_task
    security.validate_configuration()
    await services.bootstrap()
    _redirect_task = asyncio.create_task(run_redirect_server(), name="redirect-server")
    try:
        yield
    finally:
        await services.jobs.stop()
        await services.pipeline.stop()
        await services.telegram_source.close()
        await Pan115GuardRegistry.close_all()
        if _redirect_task:
            _redirect_task.cancel()
            with suppress(asyncio.CancelledError):
                await _redirect_task
            _redirect_task = None


app = FastAPI(title="MediaVault", version="3.3.0", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)


@app.middleware("http")
async def security_middleware(request: Request, call_next):
    public = request.url.path in {"/healthz", "/redirect", "/api/v1/auth/login", "/api/v1/auth/session"}
    if request.url.path.startswith("/api/v1/") and not public:
        session = security.authenticate_request(request)
        if session is None:
            response = JSONResponse({"detail": "请先登录"}, status_code=401)
            apply_security_headers(response)
            return response
        request.state.session = session
        if request.method not in SAFE_METHODS and not security.check_csrf(request, session):
            response = JSONResponse({"detail": "CSRF 校验失败"}, status_code=403)
            apply_security_headers(response)
            return response
    response = await call_next(request)
    apply_security_headers(response)
    return response


class LoginPayload(BaseModel):
    password: str


@app.post("/api/v1/auth/login")
async def login(payload: LoginPayload, request: Request):
    client = security.client_key(request)
    security.rate_limiter.check(client)
    if not security.verify_password(payload.password):
        security.rate_limiter.record_failure(client)
        raise HTTPException(401, "密码错误")
    security.rate_limiter.reset(client)
    token, csrf = security.create_session()
    response = JSONResponse({"authenticated": True, "csrfToken": csrf})
    security.set_session_cookie(response, token)
    return response


@app.get("/api/v1/auth/session")
async def auth_session(request: Request):
    session = security.authenticate_request(request)
    return {"authenticated": bool(session), "csrfToken": session["csrf"] if session else None}


@app.post("/api/v1/auth/logout")
async def logout():
    response = JSONResponse({"authenticated": False})
    security.clear_session_cookie(response)
    return response


@app.get("/healthz")
def health():
    return "ok"


@app.get("/redirect")
async def redirect(path: str, pickcode: str = "", driveId: Optional[str] = None):
    return await resolve_redirect(path, pickcode, driveId)


@app.get("/api/v1/system/status")
def system_status():
    seconds = int((datetime.now().astimezone() - started_at).total_seconds())
    return {
        "status": "ok",
        "uptimeSeconds": seconds,
        "workerRunning": bool(
            services.pipeline.worker_task
            and not services.pipeline.worker_task.done()
        ),
        "jobWorkerRunning": bool(
            services.jobs.worker_task
            and not services.jobs.worker_task.done()
        ),
    }


@app.get("/api/v1/system/version")
def version():
    return {"version": "3.3.0", "architecture": "FastAPI + SQLite WAL"}


@app.get("/api/v1/logs")
def logs():
    return list(log_buffer_handler.buffer)


app.include_router(product_router(services))
app.include_router(resources_router(services))
app.include_router(jobs_router(services))
app.include_router(integrations_router(services))
app.include_router(settings_router(services))
app.include_router(telegram_router(services))

frontend = Path(__file__).resolve().parent.parent / "WebFrontend"
if frontend.exists():
    app.mount("/", StaticFiles(directory=str(frontend), html=True), name="frontend")


if __name__ == "__main__":
    # Preserve the redaction filters installed above; Uvicorn's default logging
    # configuration would replace these handlers after module import.
    uvicorn.run(app, host="0.0.0.0", port=1158, log_level="info", log_config=None)
