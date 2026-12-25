"""Boot release probes with a loopback Agent fixture inside --network none.

Mounted from a frozen release batch, never used as a production entrypoint.
The real readiness check stays enabled and must reach this fixture.
"""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from contextlib import closing
from pathlib import Path
from importlib.util import find_spec
import re
import secrets
import socket
import sqlite3
import runpy
import threading


class AgentFixture(BaseHTTPRequestHandler):
    def do_GET(self):
        self._reply()

    def do_HEAD(self):
        self._reply()

    def _reply(self):
        accepted = self.path in ("/", "/ui/api/session")
        body = b'{"authenticated":false}' if accepted else b'{"detail":"not found"}'
        self.send_response(200 if accepted else 404)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def log_message(self, *_):
        pass


def install_copy_fixture(data: Path, batch: Path, role: str, username: str, password: str) -> None:
    # Only the verified private candidate/hold mount may be written. The frozen backup
    # is also mounted by the controller; samefile plus link checks explicitly exclude it.
    expected = batch / role
    db = data / "automedia.sqlite"
    baseline = batch / "data" / "automedia.sqlite"
    allowed = (role in {"candidate-data", "recovery-data"} or bool(re.fullmatch(
        r"cold-performance-[0-9]{8}-[0-9]{6}-[0-9a-f]{12}/(?:old|candidate)-[12]/data", role)))
    if (not allowed or expected.resolve() != expected
            or not data.samefile(expected) or not db.is_file() or db.samefile(baseline)
            or not re.fullmatch(r"probe-[0-9a-f]{16}", username) or len(password) < 32):
        raise RuntimeError("必须使用发布批次的独立验收副本和临时测试账号")
    for name in ("automedia.sqlite", "automedia.sqlite-wal", "automedia.sqlite-shm", "automedia.sqlite-journal"):
        entry = data / name
        if entry.is_symlink() or (entry.exists() and (not entry.is_file() or entry.stat().st_nlink != 1)):
            raise RuntimeError("不允许修改共享的验收数据库文件")
    with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=rw", uri=True)) as conn, conn:
        if not conn.execute("SELECT 1 FROM schema_migration WHERE version='v141_console_account'").fetchone():
            return  # Older target images authenticate using the fresh probe environment.
        if find_spec("app.console_account") is None and re.fullmatch(
                r"cold-performance-[0-9]{8}-[0-9]{6}-[0-9a-f]{12}/old-[12]/data", role):
            # Old, read-only performance baseline; it only knows its ephemeral
            # bootstrap environment. Never relax the normal/hold upgrade gate.
            return
        from app.console_account import make_verifier
        conn.execute("""INSERT INTO console_account VALUES(1,?,?,?) ON CONFLICT(id) DO UPDATE SET
            username=excluded.username,password_verifier=excluded.password_verifier,revision=excluded.revision""",
                     (username, make_verifier(password), secrets.token_hex(32)))


def main():
    if os.environ.get("AUTOMEDIA_DISABLE_WORKER") != "true":
        raise RuntimeError("Offline playback fixture requires disabled workers")
    if {name for _, name in socket.if_nameindex()} != {"lo"} or os.environ.get("AUTOMEDIA_DATA_DIR") != "/data":
        raise RuntimeError("发布副本验收需要隔离网络和专用数据挂载")
    install_copy_fixture(Path("/data"), Path("/release"), os.environ.get("AUTOMEDIA_PROBE_COPY", ""),
                         os.environ["AUTOMEDIA_ADMIN_USERNAME"], os.environ["AUTOMEDIA_ADMIN_PASSWORD"])
    os.environ["AUTOMEDIA_AGENT_PLAYBACK_ENABLED"] = "true"
    os.environ["AUTOMEDIA_AGENT_UPSTREAM_URL"] = "http://127.0.0.1:18097"
    server = ThreadingHTTPServer(("127.0.0.1", 18097), AgentFixture)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        runpy.run_module("app.main", run_name="__main__")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


if __name__ == "__main__":
    main()
