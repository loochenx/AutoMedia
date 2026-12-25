"""Opt-in production bundle + real console API; synthetic data and loopback only."""
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
from urllib.request import urlopen

import pytest


@pytest.mark.skipif(os.environ.get("AUTOMEDIA_ACCOUNT_BROWSER") != "1", reason="requires built frontend and local Chromium")
def test_console_browser_local(tmp_path):
    root = Path(__file__).resolve().parents[1]
    assert (root / "WebFrontend/dist/index.html").is_file()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        origin = f"http://127.0.0.1:{sock.getsockname()[1]}"
        env = {**os.environ, "AUTOMEDIA_DATA_DIR": str(tmp_path / "data"),
               "AUTOMEDIA_UPDATE_CHANNEL": str(tmp_path / "updates"), "AUTOMEDIA_DISABLE_WORKER": "true",
               "AUTOMEDIA_ADMIN_USERNAME": "fixture", "AUTOMEDIA_ADMIN_PASSWORD": "fixture-console-initial",
               "AUTOMEDIA_COOKIE_SECURE": "false"}
        child = subprocess.Popen([sys.executable, "-c", """import sys,uvicorn
from app.main import app,security,services
services.initialize()
security.validate_configuration()
uvicorn.run(app,fd=int(sys.argv[1]),lifespan='off',log_level='warning',access_log=False)""",
                                  str(sock.fileno())], pass_fds=(sock.fileno(),), cwd=root, env=env)
        try:
            for _ in range(150):
                assert child.poll() is None
                try:
                    if urlopen(origin+"/healthz", timeout=.3).status == 200:
                        break
                except OSError:
                    time.sleep(.1)
            else:
                pytest.fail("isolated server did not start")
            subprocess.run(["node", "e2e/support/account-real-browser.mjs", origin, str(tmp_path / "profile")],
                           cwd=root / "WebFrontend", env=env, check=True, timeout=100)
        finally:
            child.terminate()
            child.wait(timeout=10)
