"""Opt-in browser integration. Build WebFrontend/dist and install Playwright Chromium first.

AUTOMEDIA_INVENTORY_BROWSER=1 python -m pytest -s tests/test_inventory_pending_browser.py
The real routes and a disposable catalog are used, with no background workers or provider access.
"""
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
from urllib.request import urlopen

import pytest

from app.episode_store import EpisodeCache
from app.services.episode_identity.inventory_backfill import backfill_inventory_page
from test_episode_inventory_projection import _file, _scan, bound as bound, delivery as delivery, enable


@pytest.mark.skipif(os.environ.get("AUTOMEDIA_INVENTORY_BROWSER") != "1", reason="requires built frontend + Chromium")
def test_visible_pages_poll_real_pending_generation(bound, monkeypatch, tmp_path):
    root = Path(__file__).resolve().parents[1]
    assert (root / "WebFrontend/dist/index.html").is_file(), "build frontend before running this test"
    conn, engine, _, _, _ = enable(bound, monkeypatch)
    library = engine.snapshots.local_reader()
    EpisodeCache(conn).replace_tmdb_episodes(987654, [
        {"season": 2, "episode": n, "air_date": "2000-01-01"} for n in range(1, 7)])
    _file(engine, 987654, 2, 1)
    # Existing directly indexed primary episode outside the old alias's season.
    _file(engine, 229192, 1, 53)
    first = _scan(conn, library)
    backfill_inventory_page(conn, library.root_id, first, checkpoint=lambda: None)
    second = _scan(conn, library)
    engine.config.save()
    # Reserve the listening socket until the child owns it; no exposed WAN listener.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        env = {**os.environ, "AUTOMEDIA_DATA_DIR": str(tmp_path), "AUTOMEDIA_UPDATE_CHANNEL": str(tmp_path/"updates"),
               "AUTOMEDIA_DISABLE_WORKER": "true", "AUTOMEDIA_COOKIE_SECURE": "false"}
        # Use the shipped auth, API, static bundle and repositories, but deliberately
        # don't start the runtime lifespan: no scheduler, provider or transfer worker.
        script = """import sys,uvicorn
from app.main import app,security,services
security.validate_configuration()
services.initialize()
uvicorn.run(app,fd=int(sys.argv[1]),lifespan='off',log_level='warning')
"""
        server = subprocess.Popen([sys.executable, "-c", script, str(sock.fileno())], pass_fds=(sock.fileno(),),
                                  cwd=root, env=env)
        try:
            for _ in range(100):
                if server.poll() is not None:
                    pytest.fail("offline server failed to start")
                try:
                    with urlopen(url+"/healthz", timeout=.3) as response:
                        if response.status == 200:
                            break
                except OSError:
                    time.sleep(.05)
            marker = tmp_path / "ui-saw-pending"
            tester = subprocess.Popen(["node", "e2e/support/inventory-real-browser.mjs", url, library.root_id, str(marker)],
                                      cwd=root/"WebFrontend", env=env)
            try:
                deadline = time.monotonic() + 45
                while not marker.exists() and tester.poll() is None and time.monotonic() < deadline:
                    time.sleep(.1)
                assert marker.exists(), "subscription, media and wash pages did not display the pending generation"
                assert backfill_inventory_page(conn, library.root_id, second, checkpoint=lambda: None).recorded == 0
                assert tester.wait(timeout=40) == 0
            finally:
                if tester.poll() is None:
                    tester.terminate(); tester.wait(timeout=5)
        finally:
            server.terminate(); server.wait(timeout=8)
    assert conn.execute("SELECT count(*) FROM asset_delivery_receipt").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM delivery_transfer_submit_guard").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM wash_batch").fetchone()[0] == 0
